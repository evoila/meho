# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The forms for one agent rule and for the stricter approvals of a tenant.

* ``GET /ui/policy/agents/form`` -- the form of a new rule, or of the rule
  ``?rule=<name>``, with the connectors of this tenant to pick from.
* ``POST /ui/policy/agents/preview`` -- what it changes to add, change or
  remove one rule.
* ``POST /ui/policy/approvals/preview`` -- the same for the approver role of
  each risk level, and for one operation that always waits.

A preview writes nothing and asks nothing. MEHO makes the change in the
stored policy, keeps every other part
(:func:`~meho_backplane.policy.tenant_edit.plan_edit`), and shows the plan of
that file like the plan of an uploaded one, with what it loosens first. The
form it returns is the import form of
:func:`~meho_backplane.ui.routes.policy.edit.import_file`: signed for this
session, tenant, file and plan. So there is one way to ask for a change of a
tenant's policy, with a fresh sign-in, and the request waits for approval.

Each route needs a person who is a tenant admin (or a Platform Admin);
everyone else gets 403.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any, Final

from fastapi import Depends, Query, Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy.agent_rules import RULE_CALLERS, RULE_ROLES
from meho_backplane.policy.approvals_part import (
    APPROVER_ROLES,
    DEFAULT_APPROVER,
    ROLES,
    stricter_approvals,
)
from meho_backplane.policy.document import canonical_sha256
from meho_backplane.policy.limits import LIMIT_LEVELS, agent_limit
from meho_backplane.policy.service import builtin_install_document
from meho_backplane.policy.store import _documents
from meho_backplane.policy.stored_edit import reads_back
from meho_backplane.policy.tenant_edit import (
    NO_SUCH_RULE,
    Change,
    PolicyEditError,
    agent_rule,
    knows_operation,
    plan_edit,
    rule_connector_choices,
    stored_tenant_document,
    with_approver_levels,
    with_operation,
    with_rule,
    without_operation,
    without_rule,
)
from meho_backplane.ui.auth.human import ensure_ui_human
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.routes.policy.edit import (
    _bind,
    _plan_result,
    _refused,
    resolve_policy_admin,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["approver_choices", "preview_approvals", "preview_rule", "rule_form"]

#: The most fields a form sends: a rule names at most 200 connectors.
_MAX_FIELDS: Final[int] = 220
_FILL_IN: Final[str] = "Nothing was asked. The form is not complete. Load the page again."
_CHOOSE_CONNECTORS: Final[str] = (
    "Choose at least one connector, or choose that the rule is for every connector."
)
_EVERY_OR_NAMED: Final[str] = (
    "You chose every connector and also named some. Choose one of the two."
)
_CHOOSE_ROLES: Final[str] = "Choose a role from the list for each risk level."
_CHOOSE_APPROVER: Final[str] = "Choose who approves the operation: " + ", ".join(APPROVER_ROLES)
_UNKNOWN_OPERATION: Final[str] = (
    "This tenant has no operation with this id. Copy the id from the Operations page."
)

_require_operator_dep = Depends(require_ui_operator)


async def _admin(request: Request, session_ctx: UISessionContext) -> Operator:
    """The person of the session when a tenant admin, else 403."""
    operator = await resolve_policy_admin(request, session_ctx)
    ensure_ui_human(operator)
    return operator


def _one(form: FormData, key: str) -> str:
    """The one value of *key*, or :class:`PolicyEditError` when it is missing or sent twice."""
    match form.getlist(key):
        case [str(value)]:
            return value.strip()
        case _:
            raise PolicyEditError(_FILL_IN)


def _all(form: FormData, key: str) -> list[str]:
    return [value for value in form.getlist(key) if isinstance(value, str)]


async def _preview(
    request: Request,
    session_ctx: UISessionContext,
    operator: Operator,
    based_on: str,
    change: Change,
    target: str,
) -> HTMLResponse:
    """The plan of the stored policy after *change*, shown in the page element *target*."""
    async with get_sessionmaker()() as session:
        content, plan = await plan_edit(
            session, operator.tenant_id, based_on=based_on, change=change
        )
    return _plan_result(request, session_ctx, operator, content, plan, edit_target=target)


# ---------------------------------------------------------------------------
# One agent rule
# ---------------------------------------------------------------------------


async def rule_form(
    request: Request,
    rule: str = Query(default="", max_length=63),
    session_ctx: UISessionContext = _require_operator_dep,
) -> HTMLResponse:
    """The form of a new rule, or of the stored rule named *rule*."""
    operator = await _admin(request, session_ctx)
    _bind("policy.rule.form", "read")
    try:
        async with get_sessionmaker()() as session:
            stored = await stored_tenant_document(session, operator.tenant_id)
            connectors = await rule_connector_choices(session, operator.tenant_id)
            install, _ = await _documents(session, operator.tenant_id)
        old = next((r for r in stored.get("agents") or [] if r["name"] == rule), None)
        if rule and old is None:
            raise PolicyEditError(NO_SUCH_RULE)
    except PolicyEditError as exc:
        return _refused(request, str(exc))
    named = (old or {}).get("connectors") or []
    context = {
        "rule": old,
        "based_on": canonical_sha256(stored, scope="tenant"),
        "callers": RULE_CALLERS,
        "roles": RULE_ROLES,
        "levels": LIMIT_LEVELS,
        # The form warns about a rule above its limit; the preview refuses it.
        "limits": {
            caller: agent_limit(install.document if install else builtin_install_document(), caller)
            for caller in RULE_CALLERS
        },
        "connectors": connectors,
        # Shown too, so that an edit never drops one without a word.
        "gone_connectors": [name for name in named if name not in connectors],
    }
    return get_templates().TemplateResponse(request, "policy/_rule_form.html", context)


def _rule_values(form: FormData) -> dict[str, Any]:
    """The rule of the form, checked on its own."""
    connectors, every = _all(form, "connectors"), _one(form, "connector_scope")
    if every not in ("every", "named"):
        raise PolicyEditError(_FILL_IN)
    if every == "every" and connectors:
        raise PolicyEditError(_EVERY_OR_NAMED)
    if every == "named" and not connectors:
        raise PolicyEditError(_CHOOSE_CONNECTORS)
    values = {key: _one(form, key) for key in ("name", "caller", "up_to")}
    return agent_rule({**values, "roles": _all(form, "roles"), "connectors": connectors or None})


async def _rule_change(form: FormData, operator: Operator) -> Change:
    action = _one(form, "action")
    if action == "remove":
        return partial(without_rule, name=_one(form, "rule"))
    if action not in ("add", "change"):
        raise PolicyEditError(_FILL_IN)
    async with get_sessionmaker()() as session:
        connectors = await rule_connector_choices(session, operator.tenant_id)
    return partial(
        with_rule,
        rule=_rule_values(form),
        replaces=_one(form, "rule") if action == "change" else None,
        connectors=connectors,
    )


async def preview_rule(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """What it changes to add, change or remove one agent rule. Writes nothing."""
    operator = await _admin(request, session_ctx)
    _bind("policy.rule.preview", "read")
    form = await request.form(max_files=0, max_fields=_MAX_FIELDS)
    try:
        change = await _rule_change(form, operator)
        return await _preview(
            request, session_ctx, operator, _one(form, "based_on"), change, "policy-rule-result"
        )
    except PolicyEditError as exc:
        return _refused(request, str(exc))


# ---------------------------------------------------------------------------
# The stricter approvals
# ---------------------------------------------------------------------------


def approver_choices(
    install_document: Any, tenant_document: dict[str, Any]
) -> list[dict[str, Any]]:
    """For each risk level: who approves without a rule here, the stricter roles, the stored one.

    A stored role that is no longer stricter than the install stays in the
    list, so the form always shows what is stored. The answer is empty when
    MEHO cannot read the whole policy of the install: it then does not know
    who approves, and the page says so and offers no form.
    """
    if not isinstance(install_document, Mapping) or not reads_back("install", install_document):
        return []
    install = stricter_approvals(install_document, None)
    stored = (tenant_document.get("approvals") or {}).get("levels") or {}
    choices = []
    for level in LEVELS:
        lowest = install.levels.get(level, DEFAULT_APPROVER[level])
        above = ROLES[ROLES.index(lowest) + 1 :]
        chosen = stored.get(level, "")
        choices.append(
            {
                "level": level,
                "lowest": lowest,
                "roles": [role for role in APPROVER_ROLES if role in above or role == chosen],
                "chosen": chosen,
            }
        )
    return choices


async def _approvals_change(form: FormData, operator: Operator) -> Change:
    action = _one(form, "action")
    if action == "levels":
        levels: dict[str, str] = {level: _one(form, level) for level in LEVELS}
        if any(role and role not in APPROVER_ROLES for role in levels.values()):
            raise PolicyEditError(_CHOOSE_ROLES)
        return partial(with_approver_levels, levels=levels)
    if action not in ("operation", "remove_operation"):
        raise PolicyEditError(_FILL_IN)
    op_id = _one(form, "op_id")
    if action == "remove_operation":
        return partial(without_operation, op_id=op_id)
    approver = _one(form, "approver")
    if approver not in APPROVER_ROLES:
        raise PolicyEditError(_CHOOSE_APPROVER)
    preview = _all(form, "preview")
    if preview not in ([], ["yes"]):
        raise PolicyEditError(_FILL_IN)
    async with get_sessionmaker()() as session:
        if not await knows_operation(session, operator.tenant_id, op_id):
            raise PolicyEditError(_UNKNOWN_OPERATION)
    entry = {"op_id": op_id, "approver": approver, "preview": preview == ["yes"]}
    return partial(with_operation, entry=entry)


async def preview_approvals(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """What the chosen approver roles, or the rule of one operation, change. Writes nothing."""
    operator = await _admin(request, session_ctx)
    _bind("policy.approvals.preview", "read")
    form = await request.form(max_files=0, max_fields=_MAX_FIELDS)
    try:
        change = await _approvals_change(form, operator)
        return await _preview(
            request,
            session_ctx,
            operator,
            _one(form, "based_on"),
            change,
            "policy-approvals-result",
        )
    except PolicyEditError as exc:
        return _refused(request, str(exc))
