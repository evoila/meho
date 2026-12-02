# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one who asked sends an approved call once more on MCP.

An operation whose answer has a field that only the caller gets (for
example the handoff of ``secret.handoff.export``) waits for a second
person's approval, and the approval runs nothing. The one who asked, a
person or an agent, then sends the same call once more with the approval:

``call_operation(connector_id, op_id, approval_request_id)``

* This works for every caller, without a switch. ``target`` and ``params``
  may be sent again; what runs is the stored request, never new params.
* The rest is
  :func:`~meho_backplane.operations.approved_reveal.run_approved_call_for_requester`:
  same login and tenant, the same operation, once, within the time after
  the approval. Each try writes one ``approval.requester_run`` audit row.

A refused call answers ``status="denied"`` with ``extras.error_code``.
Nothing ran.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from meho_backplane.auth.operator import Operator
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    ResultAccessForbiddenError,
)
from meho_backplane.operations.approved_reveal import (
    RevealFetchRefusedError,
    refused_approved_call,
    run_approved_call_for_requester,
)
from meho_backplane.untrusted_text import with_data_notice

__all__ = ["APPROVED_CALL_PROPERTY_TEXT", "run_approved_call_over_mcp"]

#: The inputs a call sent again with its approval may carry.
_INPUTS: Final[frozenset[str]] = frozenset(
    {"connector_id", "op_id", "target", "params", "approval_request_id"}
)

#: What ``approval_request_id`` does for such a call.
APPROVED_CALL_PROPERTY_TEXT: Final[str] = (
    "After a second person approved your call of an operation whose answer "
    "only you get: send the same call once more with its "
    "`extras.approval_request_id`. MEHO runs the approved call once and only "
    "you get the answer. A second call is refused."
)


async def run_approved_call_over_mcp(
    operator: Operator, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Run the caller's approved call named by ``approval_request_id`` once."""
    extra = sorted(set(arguments) - _INPUTS)
    if extra:
        raise McpInvalidParamsError(
            f"with `approval_request_id` send the same call only; remove: {', '.join(extra)}",
            data={"reason": "approved_call_extra_inputs", "inputs": extra},
        )
    try:
        request_id = uuid.UUID(str(arguments["approval_request_id"]))
    except ValueError as exc:
        raise McpInvalidParamsError(
            "`approval_request_id` must be a UUID",
            data={"reason": "approval_request_id_not_uuid"},
        ) from exc
    op_id = str(arguments.get("op_id", ""))
    try:
        result = await run_approved_call_for_requester(
            operator,
            request_id,
            connector_id=str(arguments.get("connector_id", "")),
            op_id=op_id,
        )
    except ApprovalNotFoundError:
        return refused_approved_call(op_id, request_id, "approval_request_not_found")
    except ResultAccessForbiddenError:
        return refused_approved_call(op_id, request_id, "not_request_owner")
    except RevealFetchRefusedError as exc:
        return refused_approved_call(op_id, request_id, exc.code, exc.message)
    return with_data_notice(result.model_dump(mode="json"))
