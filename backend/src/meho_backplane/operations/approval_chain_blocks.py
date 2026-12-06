# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Earlier steps of a change ticket that did not run OK.

Requests sent under one change ticket (``work_ref``) are often steps of
one chain: a later step needs an earlier one to have run. The step
numbers next door (``approval_queue.pending_chain_positions``) count the
requests that still **wait**, so once an earlier step is decided it
leaves the numbering and the step after it becomes step 1 of the rest.
That is the right thing for "which of the waiting ones comes first", and
the wrong thing for "may I approve this one at all": the one case where
a dependant must not run is exactly the case where its prerequisite is
no longer pending because it was refused, withdrawn, or ran and failed.

This module answers the second question. For each pending request it
names the earlier requests of the same change ticket that are finished
and did not end OK, so the surfaces an approver decides on can say so
before the approval dispatches the dependant.

The rule for "did not end OK" is the one the in-order group run already
stops on (``ui/routes/approvals/in_order.py``): a finished step is fine
only when it was approved **and** its run ended ``executed``. Every
other finished state stops the rest of the chain there, so every other
finished state is reported here.

Nothing here stores an order, adds a dependency column, or changes what
approving runs. A change ticket groups the parks one ticket authorised;
it is not proof that the steps depend on each other, which is why the
console speaks and still lets the approver decide (the same posture as
the out-of-order confirm, #3596).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.operations.approval_queue import (
    ApprovalResultState,
    approval_result_state,
)
from meho_backplane.work_ref import work_ref_filter_values

__all__ = [
    "CHAIN_BLOCK_REASON_TEXT",
    "ChainBlock",
    "ChainBlockReason",
    "chain_block_message",
    "pending_chain_blocks",
]


class ChainBlockReason(StrEnum):
    """Why an earlier step of a change ticket stops the steps after it.

    * :attr:`REJECTED` -- an approver refused it; it never ran.
    * :attr:`EXPIRED` -- its deadline passed with no decision.
    * :attr:`WITHDRAWN` -- the sender took it back (#4987); it never ran.
    * :attr:`FAILED` -- it was approved and its run ended with an error.
    * :attr:`UNCERTAIN` -- it was approved and MEHO does not know whether
      the change happened (#5025). Nobody may assume it did.
    * :attr:`NOT_ENDED` -- it was approved and a resumer claimed the run,
      but no result is stored yet, so the run may still be going.
    * :attr:`NOT_RUN_YET` -- it was approved and nothing has claimed the
      run. A reveal-style step runs when the person who asked gets the
      value, which has not happened.
    """

    REJECTED = "rejected"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    NOT_ENDED = "not_ended"
    NOT_RUN_YET = "not_run_yet"


#: What each reason reads as, on every surface that names a blocked step.
#: One copy, so the panel, the list row and the modal say the same thing.
CHAIN_BLOCK_REASON_TEXT: Final[dict[ChainBlockReason, str]] = {
    ChainBlockReason.REJECTED: "was rejected, so it never ran",
    ChainBlockReason.EXPIRED: "expired without a decision, so it never ran",
    ChainBlockReason.WITHDRAWN: "was withdrawn by the sender, so it never ran",
    ChainBlockReason.FAILED: "was approved, but its run did not end OK",
    ChainBlockReason.UNCERTAIN: (
        "was approved, but MEHO does not know whether its change happened"
    ),
    ChainBlockReason.NOT_ENDED: "was approved, but its run has not ended yet",
    ChainBlockReason.NOT_RUN_YET: "was approved, but it has not run yet",
}


@dataclass(frozen=True)
class ChainBlock:
    """One earlier step of a change ticket that did not run OK."""

    request_id: uuid.UUID
    op_id: str
    reason: ChainBlockReason


def chain_block_message(block: ChainBlock) -> str:
    """The sentence a surface prints for *block*."""
    return (
        f"An earlier step of this change ticket, {block.op_id}, "
        f"{CHAIN_BLOCK_REASON_TEXT[block.reason]}."
    )


def block_reason(row: ApprovalRequest) -> ChainBlockReason | None:
    """Why *row* stops the steps after it, or ``None`` when it does not.

    A request that still waits stops nothing: it is an earlier step the
    approver can still approve, which the step numbers already say. A
    finished request is fine only when it was approved and its run ended
    ``executed`` -- the same test the in-order run uses to skip a step
    instead of stopping on it.
    """
    if row.status == ApprovalRequestStatus.PENDING.value:
        return None
    if row.status == ApprovalRequestStatus.REJECTED.value:
        return ChainBlockReason.REJECTED
    if row.status == ApprovalRequestStatus.EXPIRED.value:
        return ChainBlockReason.EXPIRED
    if row.status == ApprovalRequestStatus.WITHDRAWN.value:
        return ChainBlockReason.WITHDRAWN
    state = approval_result_state(row)
    if state == ApprovalResultState.EXECUTED:
        return None
    if state == ApprovalResultState.UNCERTAIN:
        return ChainBlockReason.UNCERTAIN
    if state == ApprovalResultState.FAILED:
        return ChainBlockReason.FAILED
    if state == ApprovalResultState.STARTED:
        return ChainBlockReason.NOT_ENDED
    return ChainBlockReason.NOT_RUN_YET


async def pending_chain_blocks(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_ref: str | None = None,
) -> dict[uuid.UUID, tuple[ChainBlock, ...]]:
    """Name the earlier steps that did not run OK, per pending request.

    Reads the requests of *tenant_id* that belong to a change ticket with
    at least one pending request (only the given ``work_ref`` when one is
    given), groups them by ``work_ref`` and walks each group oldest first
    (``created_at``, then ``id`` -- the order the step numbers use). A
    pending request is in the answer only when at least one **earlier**
    request of its ticket did not run OK; its blocks are in the same
    oldest-first order.

    Finished requests never leave the queue, so the first read names the
    tickets that still have something waiting and the second reads only
    those: the work is bounded by the open chains, not by every decision
    the tenant has ever made.

    Unlike the step numbers, this does not need two pending requests: one
    pending request after one refused one is the whole failure this
    answers. Tenant-isolated by the WHERE clause. With *work_ref*, the
    filter matches the cleaned id and the text as typed
    (:func:`~meho_backplane.work_ref.work_ref_filter_values`), so rows of
    one ticket stored in two forms are one group -- the same rows the
    filtered list shows.
    """
    # Only a pending request can be reported, so only a ticket that has one
    # is worth reading -- and that keeps the read bounded by the open work
    # rather than by every decision the tenant has ever made.
    if work_ref is not None:
        refs: tuple[str, ...] = work_ref_filter_values(work_ref)
    else:
        pending_refs = await session.execute(
            select(ApprovalRequest.work_ref)
            .where(
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.status == ApprovalRequestStatus.PENDING.value,
                ApprovalRequest.work_ref.is_not(None),
            )
            .distinct()
        )
        refs = tuple(ref for ref in pending_refs.scalars() if ref is not None)
    if not refs:
        return {}
    stmt = (
        select(ApprovalRequest)
        .where(
            ApprovalRequest.tenant_id == tenant_id,
            ApprovalRequest.work_ref.in_(refs),
        )
        .order_by(ApprovalRequest.created_at.asc(), ApprovalRequest.id.asc())
    )
    groups: dict[str, list[ApprovalRequest]] = {}
    for row in (await session.execute(stmt)).scalars():
        # The WHERE above already drops rows without a ticket; the column is
        # nullable, so read the key through a check rather than an assertion.
        key = work_ref if work_ref is not None else row.work_ref
        if key is None:
            continue
        groups.setdefault(key, []).append(row)
    blocked: dict[uuid.UUID, tuple[ChainBlock, ...]] = {}
    for rows in groups.values():
        seen: list[ChainBlock] = []
        for row in rows:
            if row.status == ApprovalRequestStatus.PENDING.value:
                if seen:
                    blocked[row.id] = tuple(seen)
                continue
            reason = block_reason(row)
            if reason is not None:
                seen.append(ChainBlock(request_id=row.id, op_id=row.op_id, reason=reason))
    return blocked
