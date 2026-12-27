# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The form of the install's outer limits on the policy page.

* ``POST /ui/policy/limits/preview`` -- what the two chosen levels change,
  with what they loosen first. Writes nothing.
* ``POST /ui/policy/limits/request`` -- asks for the previewed change. The
  request is a ``policy.apply`` for the whole install and waits for a
  Platform Admin in the approvals window. It needs a fresh sign-in, and it
  asks nothing when the form is not the one of a preview by this session
  (:mod:`~meho_backplane.ui.routes.policy.preview_form`) or when the stored
  policy, or what the change does, is no longer the one of the preview.

The limits hold for every tenant, so both forms need a person who is a
Platform Admin; everyone else gets 403. The form sends only the two levels.
MEHO sets them in the stored policy of the install and keeps every other
part (:func:`~meho_backplane.policy.install_limits.plan_limits`). When the
stored policy cannot be read, nothing is asked and the form says so.
"""

from __future__ import annotations

import json
from typing import Final

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.policy.install_limits import InstallPolicyNotReadableError, plan_limits
from meho_backplane.policy.limits import LIMIT_KEYS, LIMIT_LEVELS
from meho_backplane.policy.service import PolicyPlan
from meho_backplane.ui.auth.human import ensure_ui_human
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.routes.approvals.sign_in import console_run_auth
from meho_backplane.ui.routes.policy.edit import (
    _ask,
    _bind,
    _needs_sign_in,
    _refused,
    _result,
    resolve_policy_admin,
)
from meho_backplane.ui.routes.policy.preview_form import PreviewError, check_preview, signed_fields

__all__ = ["LIMITS_NEED_PLATFORM_ADMIN", "ask_limits", "preview_limits"]

#: The 403 text for a tenant admin who is not a Platform Admin.
LIMITS_NEED_PLATFORM_ADMIN: Final[str] = "Only a Platform Admin changes the limits of the install."

_CHOOSE_LEVELS: Final[str] = "Choose safe, caution or dangerous for each kind of agent."
_NOT_THIS_PREVIEW: Final[str] = (
    "Nothing was asked. These are not the limits of a preview in this sign-in and tenant. "
    "Look at what the limits change first, then ask to apply them."
)
#: What the HMAC is for: the fields of a file preview never pass here.
_PURPOSE: Final[str] = "policy-install-limits-v1"

_require_operator_dep = Depends(require_ui_operator)


async def _platform_admin(request: Request, session_ctx: UISessionContext) -> Operator:
    """The person of the session when a Platform Admin, else 403."""
    operator = await resolve_policy_admin(request, session_ctx)
    ensure_ui_human(operator)
    if not operator.platform_admin:
        raise HTTPException(status_code=403, detail=LIMITS_NEED_PLATFORM_ADMIN)
    return operator


def _levels(form: FormData) -> dict[str, str] | None:
    """The level of each kind of agent; ``None`` unless each has one known level, once."""
    levels: dict[str, str] = {}
    for caller in LIMIT_KEYS:
        match form.getlist(caller):
            case [str(level)] if level in LIMIT_LEVELS:
                levels[caller] = level
            case _:
                return None
    return levels


def _signed_text(levels: dict[str, str]) -> bytes:
    return json.dumps(levels, sort_keys=True).encode()


async def _plan(operator: Operator, levels: dict[str, str]) -> tuple[bytes, PolicyPlan]:
    async with get_sessionmaker()() as session:
        return await plan_limits(session, operator.tenant_id, levels)


async def preview_limits(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """What the chosen limits change. Writes nothing."""
    operator = await _platform_admin(request, session_ctx)
    _bind("policy.limits.preview", "read")
    levels = _levels(await request.form(max_files=0, max_fields=8))
    if levels is None:
        return _refused(request, _CHOOSE_LEVELS)
    try:
        _content, plan = await _plan(operator, levels)
    except InstallPolicyNotReadableError as exc:
        return _refused(request, str(exc))
    fields = None
    if plan.diff and not plan.mistakes and not plan.no_change:
        signed = signed_fields(session_ctx, operator, _signed_text(levels), plan, _PURPOSE)
        fields = {**levels, **signed}
    return _result(request, {"plan": plan, "form_fields": fields, "limits": True})


async def ask_limits(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """Ask for the previewed limits; the request waits for a Platform Admin."""
    operator = await _platform_admin(request, session_ctx)
    _bind("policy.limits.request", "write")
    form = await request.form(max_files=0, max_fields=8)
    levels = _levels(form)
    if levels is None:
        return _refused(request, _CHOOSE_LEVELS)
    try:
        seen = check_preview(form, session_ctx, operator, _signed_text(levels), _PURPOSE)
    except PreviewError:
        return _refused(request, _NOT_THIS_PREVIEW)
    if await console_run_auth(operator) is None:
        return _needs_sign_in(request)
    try:
        content, plan = await _plan(operator, levels)
    except InstallPolicyNotReadableError as exc:
        return _refused(request, str(exc))
    return await _ask(request, operator, "install", content, plan, seen)
