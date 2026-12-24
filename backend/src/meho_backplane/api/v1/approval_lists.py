# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console link of one passkey touch for the steps of one change.

* ``POST /api/v1/approvals/lists`` builds the list on the server and makes
  its touch (channel ``cli_link``). The answer has the console link, the
  match code and what the person must see first: every step, the summary
  and the number of steps that delete something.
* ``GET /api/v1/approvals/lists/{list_id}`` says how the list goes: it
  waits for the touch, runs, is done, or stopped at a step.

Both approve nothing. The person opens the link, checks the match code and
touches (:mod:`meho_backplane.ui.routes.approvals.approval_list`). Only the
person who made the list can use it or read it.

The router must be included before
:mod:`meho_backplane.api.v1.approvals`, whose ``/{request_id}`` paths would
take ``lists`` for the id of a request.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi import status as http_status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.api.v1._approval_step_limit import limit_touch_link
from meho_backplane.api.v1.approvals import _require_human_approver
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.rbac import require_approvals_access
from meho_backplane.auth.webauthn_service import PasskeyError, list_passkeys
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.approval_context import CompositeRiskLookupError
from meho_backplane.operations.approval_lists import (
    ApprovalList,
    ApprovalListError,
    build_list,
    current_list_touch,
    list_lines,
    list_run,
    list_touch_page,
    lists_on,
    pending_of_change,
    start_list_touch,
)
from meho_backplane.operations.approval_queue import (
    TOUCH_RISK_LEVELS,
    ApprovalNotFoundError,
    approval_result_state,
    approval_risk_level,
)
from meho_backplane.settings import get_settings
from meho_backplane.work_ref import WORK_REF_FILTER_DESCRIPTION, WorkRefFilter

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/approvals/lists", tags=["approvals"])

_require_human = Depends(_require_human_approver)
_require_approvals_access = Depends(require_approvals_access)

_NO_PASSKEY = (
    "One touch for a list needs a passkey of your MEHO account. Add one in the web console "
    "under Account."
)


class ApprovalListBody(BaseModel):
    """POST body: the steps of the list, as a change ticket or as request ids."""

    model_config = ConfigDict(extra="forbid")

    work_ref: WorkRefFilter | None = Field(
        default=None,
        description=(
            "The change ticket. The list has its waiting requests, oldest first, "
            f"up to APPROVAL_BATCH_MAX_LINES. {WORK_REF_FILTER_DESCRIPTION}"
        ),
    )
    ids: list[uuid.UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description="The requests of the list. All must belong to one change ticket.",
    )
    exclude: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=500,
        description="Waiting requests of the change to leave out. Only with work_ref.",
    )

    @model_validator(mode="after")
    def _one_way(self) -> ApprovalListBody:
        if (self.work_ref is None) == (self.ids is None):
            raise ValueError("send work_ref or ids, not both")
        if self.exclude and self.ids is not None:
            raise ValueError("exclude goes only with work_ref")
        return self


class ApprovalListGroupView(BaseModel):
    """The steps with the same operation, target, risk level and kind of removed object."""

    op_id: str
    connector_id: str
    target: str | None = None
    risk_level: str
    count: int
    removes: str | None = Field(
        default=None, description="What the previews say is removed, for example vm."
    )


class ApprovalListLineView(BaseModel):
    """One step of the list."""

    position: int
    approval_request_id: uuid.UUID
    op_id: str
    connector_id: str
    target: str | None = None
    risk_level: str


class ApprovalListLinkView(BaseModel):
    """Response for ``POST /api/v1/approvals/lists``."""

    list_id: uuid.UUID
    touch_url: str = Field(
        description="The path of the console page of the list, on the same server."
    )
    match_code: str = Field(description="The 6 characters the console page shows for this list.")
    expires_in_seconds: int = Field(
        description="How long the link can be used (APPROVAL_PRESENCE_TOUCH_VALID_SECONDS)."
    )
    list_hash: str = Field(description="SHA-256 over the steps and the summary.")
    work_ref: str
    destructive: int = Field(
        description="How many steps delete something. With any, only a phone can approve the list."
    )
    more_waiting: int = Field(
        description="Waiting steps of the change that did not fit into this list."
    )
    summary: list[ApprovalListGroupView]
    lines: list[ApprovalListLineView]


class ApprovalListStepView(BaseModel):
    """How one step of the list stands now."""

    position: int
    approval_request_id: uuid.UUID
    op_id: str
    status: str
    result_state: str | None = None


class ApprovalListRunView(BaseModel):
    """Response for ``GET /api/v1/approvals/lists/{list_id}``."""

    list_id: uuid.UUID
    state: Literal["waiting", "ended", "running", "done", "stopped"] = Field(
        description=(
            "waiting: no touch yet. ended: the link was not used in time. running, done: "
            "the steps run, or all ran OK. stopped: see stopped_at and detail; the steps "
            "after it were not approved."
        )
    )
    stopped_at: int | None = None
    detail: str | None = None
    lines: list[ApprovalListStepView]


def _bind(audit_op_id: str, op_class: str) -> None:
    structlog.contextvars.bind_contextvars(
        audit_op_id=audit_op_id, audit_op_class=op_class, row_is_audit_query=False
    )


def _conflict(reason: str, message: str, exc: ApprovalListError | None = None) -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail={
            "detail": reason,
            "message": message,
            "left_out": [
                {
                    "approval_request_id": str(out.request.id),
                    "op_id": out.request.op_id,
                    "why": out.why,
                }
                for out in (exc.left_out if exc is not None else ())
            ],
        },
    )


async def _has_passkey(operator: Operator) -> bool:
    """Whether the person has a passkey; on its own session, as the lookup starts a transaction."""
    async with get_sessionmaker()() as session:
        return bool(
            await list_passkeys(session, tenant_id=operator.tenant_id, user_sub=operator.sub)
        )


async def _asked_list(
    session: AsyncSession, operator: Operator, body: ApprovalListBody
) -> tuple[ApprovalList, int]:
    """The list the caller asks for, and how many more steps of the change wait."""
    if body.work_ref is None:
        return await build_list(session, operator, set(body.ids or ())), 0
    may, left_out = await pending_of_change(session, operator, body.work_ref)
    leave = set(body.exclude)
    unknown = leave - {row.id for row in may} - {out.request.id for out in left_out}
    if unknown:
        raise ApprovalNotFoundError(min(unknown))
    may = [row for row in may if row.id not in leave]
    left_out = [out for out in left_out if out.request.id not in leave]
    if left_out:
        # A list without these steps could run a later step before an older one.
        raise ApprovalListError(
            "list_refused",
            f"{len(left_out)} step(s) of this change cannot be in a list. Leave them out, or "
            "approve the steps one by one.",
            left_out,
        )
    limit = get_settings().approval_batch_max_lines
    shown = await build_list(session, operator, [row.id for row in may[:limit]])
    return shown, max(0, len(may) - limit)


@router.post("", response_model=ApprovalListLinkView, dependencies=[_require_human])
async def make_approval_list_link(
    body: ApprovalListBody,
    operator: Operator = _require_approvals_access,
) -> ApprovalListLinkView:
    """The console link of one passkey touch for the steps of one change.

    The link approves nothing. The person opens it, checks the steps and the
    match code, and touches the passkey. MEHO then approves and runs the
    steps one after the other, and stops at the first that does not end OK.

    HTTP status codes:

    * 200: the link, the match code and the steps of the list.
    * 403: not a person, or a role that may not decide approvals.
    * 404: a request of ``ids`` or ``exclude`` is not a request of this
      tenant, or an ``exclude`` id does not wait in this change.
    * 409: no list. ``detail.detail`` is ``touch_not_required`` (the setting
      is not ``required``, or no step is ``dangerous`` or ``destructive``:
      approve as before), ``list_no_passkey``, ``list_empty``,
      ``list_too_long``, ``list_not_one_change`` or ``list_refused``.
      ``detail.message`` says why, ``detail.left_out`` names the steps.
    * 429: too many touch links in a short time. See ``Retry-After``.
    * 503: MEHO could not check something, so it made no link.
    """
    _bind("approval.list_link", "write")
    if not lists_on():
        raise _conflict("touch_not_required", "This MEHO does not need a passkey touch.")
    try:
        has_passkey = await _has_passkey(operator)
        async with get_sessionmaker()() as session:
            shown, more = await _asked_list(session, operator, body)
            if not any(approval_risk_level(row) in TOUCH_RISK_LEVELS for row in shown.lines):
                raise _conflict("touch_not_required", "No step of the list needs a passkey touch.")
            if not has_passkey:
                raise _conflict("list_no_passkey", _NO_PASSKEY)
            await limit_touch_link(operator)
            challenge = await start_list_touch(
                session, shown, operator=operator, channel="cli_link", session_kind="cli"
            )
            await session.commit()
    except ApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="approval_request_not_found"
        ) from exc
    except ApprovalListError as exc:
        raise _conflict(exc.reason, exc.message, exc) from exc
    except (CompositeRiskLookupError, PasskeyError) as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return ApprovalListLinkView(
        list_id=challenge.id,
        touch_url=list_touch_page(challenge.id),
        match_code=challenge.match_code,
        expires_in_seconds=get_settings().approval_presence_touch_valid_seconds,
        list_hash=shown.list_hash,
        work_ref=shown.work_ref,
        destructive=shown.destructive,
        more_waiting=more,
        summary=[ApprovalListGroupView(**group.as_dict()) for group in shown.summary],
        lines=[
            ApprovalListLineView(
                position=position,
                approval_request_id=row.id,
                op_id=row.op_id,
                connector_id=row.connector_id,
                target=target,
                risk_level=approval_risk_level(row),
            )
            for position, (row, target) in enumerate(
                zip(shown.lines, shown.targets, strict=True), start=1
            )
        ],
    )


@router.get("/{list_id}", response_model=ApprovalListRunView, dependencies=[_require_human])
async def show_approval_list(
    list_id: Annotated[uuid.UUID, Path()],
    operator: Operator = _require_approvals_access,
) -> ApprovalListRunView:
    """How the list goes, step by step.

    When the person took steps out on the console page, the answer is about
    the new list: ``list_id`` and ``lines`` are those of the new one.

    404 when there is no such list, or another person made it. 409
    ``list_step_missing`` when a step of the list is not stored any more.
    """
    _bind("approval.list_show", "read")
    async with get_sessionmaker()() as session:
        challenge = await current_list_touch(session, list_id, operator=operator)
        if challenge is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND, detail="approval_list_not_found"
            )
        try:
            rows = await list_lines(session, challenge)
        except ApprovalListError as exc:
            raise _conflict(exc.reason, exc.message) from exc
    run = list_run(challenge)
    return ApprovalListRunView.model_validate(
        {
            "list_id": challenge.id,
            "state": run.state,
            "stopped_at": run.stopped_at,
            "detail": run.detail,
            "lines": [
                {
                    "position": position,
                    "approval_request_id": row.id,
                    "op_id": row.op_id,
                    "status": row.status,
                    "result_state": approval_result_state(row),
                }
                for position, row in enumerate(rows, start=1)
            ],
        }
    )
