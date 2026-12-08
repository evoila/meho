# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MCP tools for the approval surfacing channel (G11.2-T5 / #818).

Two **read** ``meho_approvals_*`` tools that mirror the REST routes
(:mod:`meho_backplane.api.v1.approvals`) onto the MCP transport:

* ``meho_approvals_list`` — list approval requests, optionally filtered
  by status. Role: ``operator``.
* ``meho_approvals_get`` — inspect one approval request by id. Returns
  the ``proposed_effect`` so an operator can decide before approving.
  Role: ``operator``.

The decision verbs — approve and reject — have **no MCP path under any
claim set** (#3155, Initiative #3153). Approving or rejecting a parked
operation is a *human* decision (v0.1-spec §7); a model session that
parked an op must not be able to approve it (the self-approval hole
#3143 F4 surfaced). Both stay reachable on the REST / CLI / console
surfaces, which are untouched:
:mod:`meho_backplane.api.v1.approvals`, ``meho approvals
approve|reject``, and the operator console approvals queue. The wire
names are pinned in :mod:`meho_backplane.mcp.human_only` so a
``tools/call`` on them returns a remediation naming those paths.

Both read tools drive
:mod:`meho_backplane.operations.approval_queue` — the single source of
truth that T4 (#817) shipped — so the MCP view matches the REST/CLI
view immediately. RBAC is enforced at two layers: the registry filter
hides tools from non-operators in ``tools/list``, and the MCP
dispatcher re-checks ``required_role`` at call time.

Error mapping
-------------

* :class:`~meho_backplane.operations.approval_queue.ApprovalNotFoundError`
  → :class:`~meho_backplane.mcp.server.McpInvalidParamsError` with code
  ``approval_request_not_found``.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

import structlog

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.mcp.registry import ToolDefinition, ToolSurface, register_mcp_tool
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools._work_ref_argument import work_ref_argument
from meho_backplane.operations._preview import proposed_effect_for_agent
from meho_backplane.operations.approval_outcome import ResumeOutcome, resume_outcome
from meho_backplane.operations.approval_outcome_check import (
    list_outcome_unknown,
    outcome_check,
    outcome_unknown,
)
from meho_backplane.operations.approval_queue import (
    EXPIRED_REASON_MESSAGES,
    ApprovalNotFoundError,
    approval_expired_reason,
    approval_result_state,
    get_request,
    list_pending,
)
from meho_backplane.operations.approved_reveal import SHOW_VALUE_STEP
from meho_backplane.operations.platform_admin_card import card_for_reader
from meho_backplane.operations.reveal_console_only import REVEAL_RULE_TEXT
from meho_backplane.settings import get_settings

#: Canonical op ids — same as the REST routes for transport-independent audit rows.
_OP_IDS: Final[dict[str, str]] = {
    "list": "approval.list",
    "get": "approval.get",
}

#: Allowed ``status`` filter values on ``meho_approvals_list``. Mirrors
#: :class:`~meho_backplane.db.models.ApprovalRequestStatus` plus the
#: ``"all"`` sentinel that means "no filter". Pinning the enum here (and
#: in the inputSchema below) brings ``meho_approvals_list.status`` into
#: parity with ``meho_scheduler_list.status``: both surface the allowed
#: vocabulary as a JSON-Schema ``enum`` rather than prose, so a schema-
#: driven MCP client renders the same dropdown shape for sibling list
#: filters (RDC #789 N4 / G0.18-T5 #1358).
_LIST_STATUS_VALUES: Final[tuple[str, ...]] = (
    "pending",
    "approved",
    "rejected",
    "expired",
    "all",
)

#: Shared ``approval_request_id`` schema fragment with the deprecated
#: ``id`` alias. ``additionalProperties: false`` plus the explicit
#: alias declaration keeps the wire surface honest: a future schema
#: tweak adds a new field by name, never by silent passthrough.
_APPROVAL_REQUEST_ID_PROPERTY: Final[dict[str, Any]] = {
    "type": "string",
    "format": "uuid",
    "description": (
        "Approval request UUID. Canonical name; "
        "matches the `<noun>_id` convention used "
        "by every other MCP tool that names a resource UUID."
    ),
}

#: Deprecated ``id`` alias kept for backward compat with v0.8.0 callers.
_APPROVAL_LEGACY_ID_PROPERTY: Final[dict[str, Any]] = {
    "type": "string",
    "format": "uuid",
    "description": (
        "DEPRECATED alias for `approval_request_id` (v0.8.0 wire "
        "shape). Accepted for backward compatibility; new callers "
        "SHOULD use `approval_request_id`. Mutually exclusive with "
        "`approval_request_id`; passing both rejects with -32602."
    ),
    "deprecated": True,
}

#: Either alias satisfies the "id required" constraint; the handler
#: enforces the XOR. Shared across get / approve / reject.
_APPROVAL_ID_ANYOF: Final[list[dict[str, Any]]] = [
    {"required": ["approval_request_id"]},
    {"required": ["id"]},
]


def _outcome_to_dict(outcome: ResumeOutcome) -> dict[str, Any]:
    """Render the run summary. ``exit_code`` only with ``MCP_APPROVAL_EXIT_CODE`` on."""
    out: dict[str, Any] = {
        "resumed_at": outcome.resumed_at,
        "result_status": outcome.result_status,
        "error_code": outcome.error_code,
        "audit_id": str(outcome.audit_id) if outcome.audit_id else None,
        "guidance": outcome.guidance,
        "execution_outcome": outcome.execution_outcome,
    }
    if get_settings().mcp_approval_exit_code:
        out["exit_code"] = outcome.exit_code
    return out


def _effect_for(row: ApprovalRequest, reader: Operator | None) -> dict[str, Any] | None:
    """The stored card of *row* as *reader* reads it.

    A card behind a switch reads as ``preview_operation`` gives it
    (:func:`proposed_effect_for_agent`). The view of the op gives each
    role's list in its short form, also to a person. The parts of a card
    that only a platform admin reads stay out for every other reader, also
    when *reader* is ``None``
    (:func:`~meho_backplane.operations.platform_admin_card.card_for_reader`).
    """
    effect = proposed_effect_for_agent(
        row.op_id,
        row.proposed_effect,
        params=row.params,
        connector_id=row.connector_id,
        tenant=str(row.tenant_id),
    )
    shown: dict[str, Any] | None = card_for_reader(row.op_id, effect, reader=reader, whole=False)
    return shown


def _row_to_dict(row: ApprovalRequest, *, reader: Operator | None = None) -> dict[str, Any]:
    """Render an :class:`ApprovalRequest` as a JSON-serialisable dict for *reader*.

    Inlined here (rather than importing the REST route's pydantic view)
    to keep the MCP transport independent of the FastAPI surface.

    ``result_state`` and ``resume_outcome`` (#3486, #3543) match the REST
    view: whether an approved request ran, and a short summary of how the
    run ended. The result body stays on the owner-only REST ``/result``.
    ``reveal_secret`` matches the REST view too: ``True`` when the requester
    asked for the hidden values of the answer. The run happens when the
    requester gets the values. The parts of a card that only a platform
    admin reads stay out for every other reader
    (:func:`~meho_backplane.operations.platform_admin_card.card_for_reader`).
    """
    result_state = approval_result_state(row)
    outcome = resume_outcome(row)
    expired_reason = approval_expired_reason(row)
    unknown = outcome_unknown(row)
    check = outcome_check(row)
    return {
        "id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "run_id": str(row.run_id) if row.run_id else None,
        "principal_sub": row.principal_sub,
        "principal_act": row.principal_act,
        "op_id": row.op_id,
        "connector_id": row.connector_id,
        "target_id": str(row.target_id) if row.target_id else None,
        "proposed_effect": _effect_for(row, reader),
        # True when the requester asked for the hidden values of the answer
        # (``reveal_secret: true``). The operation runs when the requester
        # gets the values, not on approve.
        "reveal_secret": bool(row.reveal_secret),
        "status": row.status,
        "result_state": result_state.value if result_state is not None else None,
        "resume_outcome": _outcome_to_dict(outcome) if outcome is not None else None,
        # #5026: why the outcome is unknown and what to check, and what a
        # person recorded after they checked the target.
        "outcome_unknown": (
            {
                "reason": unknown.reason.value,
                "advice": unknown.advice,
                "run_started_at": unknown.run_started_at,
            }
            if unknown is not None
            else None
        ),
        "outcome_check": (
            {
                "verdict": check.verdict.value,
                "note": check.note,
                "checked_by": check.checked_by,
                "checked_by_name": check.checked_by_name,
                "checked_at": check.checked_at,
            }
            if check is not None
            else None
        ),
        # #5030: why an expired request expired, and the advice to ask again.
        "expired_reason": expired_reason.value if expired_reason else None,
        "expired_message": EXPIRED_REASON_MESSAGES[expired_reason] if expired_reason else None,
        "release_id": row.release_id,
        "reviewed_by": row.reviewed_by,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "work_ref": row.work_ref,
    }


def _require_id(arguments: dict[str, Any]) -> uuid.UUID:
    """Resolve the approval-request UUID from the wire arguments.

    Accepts the canonical ``approval_request_id`` (G0.18-T5 #1358) and
    the deprecated ``id`` (v0.8.0 wire shape) as aliases — exactly one
    must be supplied. Passing both rejects with -32602. The
    ``<noun>_id`` rename aligns with every other MCP tool that names a
    resource UUID (``trigger_id`` / ``audit_id`` / ``agent_session_id``);
    ``id`` is retained for one cycle so v0.8.0 callers continue to work.
    """
    canonical = arguments.get("approval_request_id")
    legacy = arguments.get("id")
    if canonical is not None and legacy is not None:
        raise McpInvalidParamsError(
            "pass either `approval_request_id` (canonical) or `id` (deprecated alias), not both",
        )
    raw = canonical if canonical is not None else legacy
    if not isinstance(raw, str) or not raw:
        raise McpInvalidParamsError(
            "approval_request_id is required and must be a non-empty UUID string",
        )
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise McpInvalidParamsError("approval_request_id must be a valid UUID") from exc


# ---------------------------------------------------------------------------
# meho_approvals_list
# ---------------------------------------------------------------------------


async def _list_handler(
    operator: Operator,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    structlog.contextvars.bind_contextvars(
        audit_op_id=_OP_IDS["list"],
        audit_op_class="read",
    )
    status_raw = arguments.get("status", "pending")
    status_filter: str | None
    if status_raw is None or status_raw == "all":
        status_filter = None
    else:
        try:
            status_filter = ApprovalRequestStatus(str(status_raw)).value
        except ValueError as exc:
            raise McpInvalidParamsError(
                f"unknown status {status_raw!r}; valid: pending, approved, rejected, expired, all"
            ) from exc
    limit = int(arguments.get("limit", 50))
    offset = int(arguments.get("offset", 0))
    work_ref_filter = work_ref_argument(arguments.get("work_ref"))

    outcome_unknown_only = arguments.get("outcome_unknown", False)
    if not isinstance(outcome_unknown_only, bool):
        raise McpInvalidParamsError("outcome_unknown must be true or false")

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        if outcome_unknown_only:
            rows = await list_outcome_unknown(
                session,
                tenant_id=operator.tenant_id,
                work_ref=work_ref_filter,
                limit=limit,
                offset=offset,
            )
        else:
            rows = await list_pending(
                session,
                tenant_id=operator.tenant_id,
                status=status_filter,
                work_ref=work_ref_filter,
                limit=limit,
                offset=offset,
            )
    return {
        "items": [_row_to_dict(r, reader=operator) for r in rows],
        "limit": limit,
        "offset": offset,
    }


register_mcp_tool(
    definition=ToolDefinition(
        feature="approvals",
        name="meho_approvals_list",
        surface=ToolSurface.OPERATOR,
        description=(
            "List approval requests for your tenant. "
            "Operator-level. Use status='pending' (default) for the "
            "common case — requests awaiting a decision. Pass status='all' "
            "for every state. Pass outcome_unknown=true for approved "
            "changes whose outcome MEHO does not know, for a person to "
            "check. Pagination via limit / offset."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(_LIST_STATUS_VALUES),
                    "default": "pending",
                    "description": (
                        "Filter by status. 'all' is the sentinel meaning "
                        "'no filter'. Vocabulary mirrors "
                        "`meho_scheduler_list.status` (both surface the "
                        "allowed values as a JSON enum, not prose)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 50,
                    "description": "Page size. Default 50; max 200.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Rows to skip before the first returned row. Default 0.",
                },
                "work_ref": {
                    "type": "string",
                    "description": (
                        "Filter by the whole ticket id (for example "
                        "'gh:evoila/meho#1') — the requests authorised by "
                        "change ticket X. White space at both ends is "
                        "ignored. A value with control or invisible "
                        "characters, or longer than 256 characters, is "
                        "refused. Omit for no work_ref filter."
                    ),
                },
                "outcome_unknown": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "List only approved requests whose outcome MEHO does "
                        "not know and that nobody marked as checked: the "
                        "result says 'uncertain', or the latest run started more "
                        "than APPROVAL_OUTCOME_UNKNOWN_AFTER_MINUTES (default "
                        "15) ago and stored no result. Do not run these "
                        "again; a person checks the target. When true, "
                        "`status` is ignored."
                    ),
                },
            },
            "additionalProperties": False,
        },
        required_role=TenantRole.OPERATOR,
    ),
    handler=_list_handler,
)


# ---------------------------------------------------------------------------
# meho_approvals_get
# ---------------------------------------------------------------------------


async def _get_handler(
    operator: Operator,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    request_id = _require_id(arguments)
    structlog.contextvars.bind_contextvars(
        audit_op_id=_OP_IDS["get"],
        audit_op_class="read",
        audit_approval_request_id=str(request_id),
    )
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        try:
            row = await get_request(
                session,
                tenant_id=operator.tenant_id,
                request_id=request_id,
            )
        except ApprovalNotFoundError as exc:
            raise McpInvalidParamsError("approval_request_not_found") from exc
    return _row_to_dict(row, reader=operator)


register_mcp_tool(
    definition=ToolDefinition(
        feature="approvals",
        name="meho_approvals_get",
        surface=ToolSurface.OPERATOR,
        description=(
            "Inspect a single approval request by id. "
            "Operator-level. Returns the full detail including "
            "proposed_effect (human-readable description of what the op "
            "would do) so an operator can decide before approving. "
            "`reveal_secret: true` means the requester asked for the "
            "hidden values of the answer. Approving runs nothing: the "
            f"operation runs once, when the requester {SHOW_VALUE_STEP}. "
            f"{REVEAL_RULE_TEXT} "
            "Cross-tenant / absent ids return approval_request_not_found. "
            "Pass either `approval_request_id` (canonical name) "
            "or the deprecated `id` alias."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "approval_request_id": _APPROVAL_REQUEST_ID_PROPERTY,
                "id": _APPROVAL_LEGACY_ID_PROPERTY,
            },
            "anyOf": _APPROVAL_ID_ANYOF,
            "additionalProperties": False,
        },
        required_role=TenantRole.OPERATOR,
    ),
    handler=_get_handler,
)
