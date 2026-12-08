# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``POST /api/v1/approvals/{id}/reveal``: the route gives no secret value.

An approved request stored with ``reveal_secret`` runs once, when the person
who asked presses "Show value" on its value page in the web console
(:mod:`meho_backplane.operations.approved_reveal`). A fetch over this route
does not come from that page. So it is refused: nothing runs, nothing is
used up, and the answer holds no value. ``meho secret read --approval <id>``
calls this route and gets the same refusal.

HTTP status codes:

* 403 -- the caller did not send the request.
* 404 -- no such request in the caller's tenant.
* 409 -- the fetch of the person who asked is refused and nothing ran.
  ``detail`` is ``reveal_<code>: <message>``: ``reveal_console_only`` with
  the fixed sentence and the console address, or ``reveal_agent_refused``
  for an agent.
* 503 -- the fetch is refused, but MEHO could not save the audit record of
  the refusal. Nothing ran and nothing is used up. ``detail`` is the whole
  answer: ``extras.error_code`` is ``audit_commit_failed``,
  ``extras.execution_outcome`` is ``not_started`` and ``extras.retry`` is
  ``true``.

No answer carries a value, so each keeps the usual headers. The route still
has the code for a fetch that runs (200, with ``Cache-Control: no-store``
when the answer holds the value), but no fetch over this route reaches it.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from fastapi import status as http_status
from pydantic import BaseModel, ConfigDict

from meho_backplane.auth.operator import Operator
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.no_store import answer_scope, set_no_store
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    ResultAccessForbiddenError,
)
from meho_backplane.operations.approved_reveal import (
    SHOW_VALUE_STEP,
    RevealFetchRefusedError,
    fetch_approved_reveal,
)
from meho_backplane.operations.reveal_console_only import REVEAL_RULE_TEXT

__all__ = ["router"]

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


class ApprovalRevealResult(BaseModel):
    """The run result of an approved reveal, for the person who asked."""

    model_config = ConfigDict(frozen=True)

    approval_request_id: uuid.UUID
    status: str
    op_id: str
    result: dict[str, Any] | list[Any] | None
    error: str | None
    audit_id: uuid.UUID | None


#: The text of the route in the API description. It says what the route does
#: today, and it is built from the one sentence. The refusal comes before
#: the check of the approval, so the text says nothing about whether the
#: approval was used or is too old.
_ROUTE_TEXT = (
    "This route gives no secret value. A fetch by the person who asked is refused "
    "with HTTP 409: nothing runs, and the fetch uses up nothing. `detail` starts "
    "with `reveal_console_only` (`reveal_agent_refused` for an agent). "
    f"{REVEAL_RULE_TEXT} The value page of the request in the web console "
    "(`/ui/secret-values/{request_id}`) shows whether the value can still be seen. "
    "The approved operation of the request runs only when the person who asked "
    f"{SHOW_VALUE_STEP}."
)


@router.post(
    "/{request_id}/reveal",
    response_model=ApprovalRevealResult,
    description=_ROUTE_TEXT,
    responses={
        http_status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": (
                "The fetch is refused, and MEHO could not save the audit record of "
                "the refusal. Nothing ran and nothing is used up. `detail` is the "
                "whole answer: `extras.error_code` is `audit_commit_failed`, "
                "`extras.execution_outcome` is `not_started` and `extras.retry` "
                "is `true`."
            )
        }
    },
)
async def reveal_approved_request(
    request_id: Annotated[uuid.UUID, Path()],
    response: Response,
    operator: Operator = Depends(verify_jwt_and_bind),
) -> ApprovalRevealResult:
    """Answer a fetch of an approved secret reveal: it is refused, so no value goes out."""
    structlog.contextvars.bind_contextvars(
        audit_op_id="approval.reveal",
        # The answer holds a secret value, and the run may change something.
        # So the record of this call is never a plain read.
        audit_op_class="credential_read",
        audit_approval_request_id=str(request_id),
    )
    try:
        with answer_scope() as mark:
            result = await fetch_approved_reveal(operator, request_id)
    except ApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="approval_request_not_found"
        ) from exc
    except ResultAccessForbiddenError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN, detail="not_request_owner"
        ) from exc
    except RevealFetchRefusedError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=f"reveal_{exc.code}: {exc.message}"
        ) from exc
    if result.extras.get("execution_outcome") == "not_started":
        # The refusal's audit row could not be saved: nothing ran.
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=result.model_dump(mode="json"),
        )
    # The answer is marked when it holds the value (a read or a new credential).
    if mark.holds_secret:
        set_no_store(response)
    # Log only fields that hold no secret value.
    _log.info(
        "approval_reveal_fetched",
        approval_request_id=str(request_id),
        op_id=result.op_id,
        status=result.status,
        operator_sub=operator.sub,
    )
    return ApprovalRevealResult(
        approval_request_id=request_id,
        status=result.status,
        op_id=result.op_id,
        result=result.result,
        error=result.error,
        audit_id=result.audit_id,
    )
