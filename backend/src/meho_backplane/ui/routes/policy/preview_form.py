# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The form that asks for a previewed policy change, bound to what the person looked at.

:func:`preview_fields` gives the hidden fields of the form: the file, the
tenant, the stored policy it was planned against (``based_on``), the SHA-256
of the whole plan (``plan_sha256``), and ``preview_mac``: an HMAC over all of
them and the console session. :func:`check_preview` refuses a form that MEHO
did not make for this session, tenant and file. :func:`changed_since`
compares the plan of now with the one of the preview.

The form of the install's outer limits
(:mod:`~meho_backplane.ui.routes.policy.limits_edit`) is bound the same way
(:func:`signed_fields`), with the two levels in place of a file and a
*purpose* of its own. So the fields of one form never pass for the other.

``based_on`` holds only the tenant's own file. The plan also depends on the
install's policy, the standing grants, the risk levels and the operations of
the tenant, so its hash covers the text that the approval compares
(:func:`~meho_backplane.connectors.policy.apply.plan_as_text`). The request
carries the hash too, so ``policy.apply`` refuses a change after the check here.
"""

from __future__ import annotations

import base64
import hmac
from collections.abc import Mapping
from typing import Any, Final, NamedTuple

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.apply import PLAN_NOT_THE_PREVIEW, plan_sha256
from meho_backplane.policy.document import file_sha256
from meho_backplane.policy.service import PolicyPlan
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.csrf import session_mac

__all__ = [
    "NO_PREVIEW",
    "STALE",
    "PreviewError",
    "Seen",
    "changed_since",
    "check_preview",
    "preview_fields",
    "signed_fields",
]

NO_PREVIEW: Final[str] = (
    "Nothing was asked. Look at what the file changes first, then ask to import it."
)
_OTHER_TENANT: Final[str] = (
    "Nothing was asked. The preview was made in another tenant than the one you work in now. "
    "Look at what the file changes in this tenant first."
)
_NOT_THIS_PREVIEW: Final[str] = (
    "Nothing was asked. This is not the file of the preview, or you signed in again after it. "
    "Look at what the file changes again."
)
STALE: Final[str] = f"Nothing was asked. {PLAN_NOT_THE_PREVIEW}"

#: What the HMAC is for, so it is never one of another form.
_PURPOSE: Final[str] = "policy-preview-v1"


class PreviewError(Exception):
    """The import form is not the one of a preview; the text is for the person."""


class Seen(NamedTuple):
    """What the preview was worked out against, and the hash of what it showed."""

    based_on: str
    plan_sha256: str


def _seen(plan: PolicyPlan) -> Seen:
    return Seen(plan.based_on, plan_sha256(vars(plan)))


def _mac(
    session: UISessionContext, operator: Operator, content: bytes, seen: Seen, purpose: str
) -> str:
    parts = (str(operator.tenant_id), file_sha256(content), *seen)
    return session_mac(str(session.session_id), purpose, parts)


def signed_fields(
    session: UISessionContext,
    operator: Operator,
    content: bytes,
    plan: PolicyPlan,
    purpose: str = _PURPOSE,
) -> dict[str, str]:
    """The fields that bind a form to this session, tenant, *content* and *plan*."""
    seen = _seen(plan)
    return {
        "tenant_id": str(operator.tenant_id),
        **seen._asdict(),
        "preview_mac": _mac(session, operator, content, seen, purpose),
    }


def preview_fields(
    session: UISessionContext, operator: Operator, content: bytes, plan: PolicyPlan
) -> dict[str, str]:
    """The hidden fields of the import form for *content*, previewed as *plan*."""
    return {
        "file_b64": base64.b64encode(content).decode("ascii"),
        **signed_fields(session, operator, content, plan),
    }


def check_preview(
    form: Mapping[str, Any],
    session: UISessionContext,
    operator: Operator,
    content: bytes,
    purpose: str = _PURPOSE,
) -> Seen:
    """What the preview of *content* showed, or raise :class:`PreviewError`."""
    values = [form.get(key) for key in ("tenant_id", "based_on", "plan_sha256", "preview_mac")]
    tenant, based_on, plan_sha256, mac = (v if isinstance(v, str) else "" for v in values)
    if not (tenant and based_on and plan_sha256 and mac):
        raise PreviewError(NO_PREVIEW)
    if tenant != str(operator.tenant_id):
        raise PreviewError(_OTHER_TENANT)
    seen = Seen(based_on, plan_sha256)
    # Bytes: compare_digest refuses a text that is not ASCII.
    expected = _mac(session, operator, content, seen, purpose)
    if not hmac.compare_digest(expected.encode(), mac.encode()):
        raise PreviewError(_NOT_THIS_PREVIEW)
    return seen


def changed_since(seen: Seen, plan: PolicyPlan) -> bool:
    """True when *plan*, made now, is not what the preview showed."""
    return _seen(plan) != seen
