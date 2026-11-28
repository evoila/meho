# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A risk level or approval edit in the review drawer, with ``CUSTOM_POLICY`` on.

With the switch on, a console edit that sets ``safety_level`` or
``requires_approval`` asks for ``policy.op_edit``
(:mod:`meho_backplane.connectors.policy.op_edit`) with the person's web
session, like the REST route does with a token. The policy gate then
decides with the console check of a change of rights
(:mod:`meho_backplane.operations.rights_change_console`):

* an Admin with a fresh sign-in: the edit runs at once, and its audit row
  names ``default:policy_change.admin_in_web_console``;
* a sign-in that is too old: the edit waits for an Admin's click, and the
  row shows a panel with the request id;
* the edit's own checks refuse it: the "Edit rejected" panel, as today.

With the switch off, or for an edit of only ``custom_description`` or
``is_enabled``, nothing here runs: the drawer calls ``apply_op_edit`` as
today.

:func:`row_policy_context` gives the row template what it needs to show,
with the switch on, why a call waits and what each approval button stores.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.connectors_ingest import ask_policy_edit
from meho_backplane.api.v1.policy_op_edit import op_edit_params
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.op_edit import POLICY_OP_EDIT_OP_ID
from meho_backplane.operations.ingest.api_schemas import EditOpBody
from meho_backplane.policy.switches import custom_policy_on
from meho_backplane.settings import get_settings
from meho_backplane.ui.templating import get_templates

__all__ = ["row_policy_context", "run_console_policy_edit"]


async def run_console_policy_edit(
    request: Request,
    *,
    connector_id: str,
    op_id: str,
    body: EditOpBody,
    operator: Operator,
) -> list[dict[str, Any]] | HTMLResponse:
    """Ask for the edit with ``policy.op_edit``; return its warnings, or a panel.

    The warnings come back when the edit ran at once. A panel comes back
    when the edit waits for approval or the call is refused. A refusal by
    the edit's own checks raises the same ``HTTPException`` as
    ``apply_op_edit``, so the drawer shows it the same way.
    """
    params = op_edit_params(connector_id, op_id, body, operator)
    result, _card = await ask_policy_edit(operator, POLICY_OP_EDIT_OP_ID, params)
    status = result.get("status")
    if status == "ok":
        answer = result.get("result")
        warnings = answer.get("warnings") if isinstance(answer, dict) else None
        return list(warnings) if isinstance(warnings, list) else []
    if status == "awaiting_approval":
        extras = result.get("extras") or {}
        return get_templates().TemplateResponse(
            request,
            "connectors/_review_op_waits.html",
            {"op_id": op_id, "approval_request_id": extras.get("approval_request_id")},
            status_code=202,
        )
    return get_templates().TemplateResponse(
        request,
        "connectors/_registry_error.html",
        {
            "title": "Edit rejected",
            "message": str(result.get("error") or "MEHO did not run the edit."),
            "candidates": [],
        },
        status_code=403,
    )


def row_policy_context(operator: Operator) -> dict[str, Any]:
    """What the op row template reads about the viewer and the switch.

    ``custom_policy`` is ``False`` with the switch off: the row is as before.
    """
    return {
        "custom_policy": custom_policy_on(get_settings()),
        "is_platform_admin": operator.platform_admin,
    }
