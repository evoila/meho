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
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.operations.approval_outcome import AWAITING_APPROVAL, _uuid_or_none
from meho_backplane.operations.approval_queue import (
    ApprovalResultState,
    approval_result_state,
)
from meho_backplane.work_ref import WorkRefError, normalize_work_ref

__all__ = [
    "CHAIN_BLOCK_REASON_TEXT",
    "MAY_HAVE_RUN",
    "ChainBlock",
    "ChainBlockReason",
    "chain_block_headline",
    "chain_block_message",
    "pending_chain_blocks",
]


class ChainBlockReason(StrEnum):
    """Why an earlier step of a change ticket stops the steps after it.

    * :attr:`REJECTED` -- an approver refused it; it never ran.
    * :attr:`EXPIRED` -- its deadline passed with no decision.
    * :attr:`EXPIRED_AFTER_APPROVAL` -- it was approved, nobody started
      the run in time, and the sweep ended it
      (:func:`~meho_backplane.operations.approval_stored_values.expire_unclaimed_approved_requests`).
      Someone did decide it, so it must not read as "no decision".
    * :attr:`WITHDRAWN` -- the sender took it back (#4987); it never ran.
    * :attr:`WAITS_FOR_APPROVAL` -- it was approved, its run started, and a
      step of that run asked for its own approval, so it is parked rather
      than failed. Nothing went wrong, and the new request can be named.
      The run did begin, so whatever it did before parking may already
      have taken effect.
    * :attr:`FAILED` -- it was approved and its run ended with an error.
    * :attr:`UNCERTAIN` -- it was approved and MEHO does not know whether
      the change happened (#5025). Nobody may assume it did.
    * :attr:`NOT_ENDED` -- it was approved and a resumer claimed the run,
      but no result is stored, so the run may still be going or may have
      ended without storing one.
    * :attr:`NOT_RUN_YET` -- it was approved and nothing has claimed the
      run. A reveal-style step runs when the person who asked gets the
      value, which has not happened.
    """

    REJECTED = "rejected"
    EXPIRED = "expired"
    EXPIRED_AFTER_APPROVAL = "expired_after_approval"
    WITHDRAWN = "withdrawn"
    WAITS_FOR_APPROVAL = "waits_for_approval"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    NOT_ENDED = "not_ended"
    NOT_RUN_YET = "not_run_yet"


#: What each reason reads as, on every surface that names a blocked step.
#: One copy, so the panel, the list row and the modal say the same thing.
CHAIN_BLOCK_REASON_TEXT: Final[dict[ChainBlockReason, str]] = {
    ChainBlockReason.REJECTED: "was rejected, so it never ran",
    ChainBlockReason.EXPIRED: "expired without a decision, so it never ran",
    ChainBlockReason.EXPIRED_AFTER_APPROVAL: (
        "was approved, but nobody started it in time, so it never ran"
    ),
    ChainBlockReason.WITHDRAWN: "was withdrawn by the sender, so it never ran",
    ChainBlockReason.WAITS_FOR_APPROVAL: (
        "was approved and started, and a step of its own run is waiting for its own approval"
    ),
    ChainBlockReason.FAILED: "was approved, but its run did not end OK",
    ChainBlockReason.UNCERTAIN: (
        "was approved, and MEHO does not know whether its change happened"
    ),
    ChainBlockReason.NOT_ENDED: (
        "was approved and its run was started, but no result was stored, so MEHO "
        "does not know whether its change happened"
    ),
    ChainBlockReason.NOT_RUN_YET: "was approved, but it has not run yet",
}

#: The reasons where the earlier step's run started, so it may already have
#: changed something: it ended with an error, its outcome is not known, it
#: stored no result, or it ran far enough for one of its own steps to ask
#: for its own approval. "Did not run" would be a false statement for these,
#: and an approver who reads it can repeat a write that already took effect.
#:
#: The reasons left out are the ones where nothing ran at all: the request
#: was refused, withdrawn, or expired, or it was approved and no resumer has
#: claimed it (including the approved request the unclaimed sweep ended,
#: which it only picks up while ``resumed_at`` is empty).
MAY_HAVE_RUN: Final[frozenset[ChainBlockReason]] = frozenset(
    {
        ChainBlockReason.WAITS_FOR_APPROVAL,
        ChainBlockReason.FAILED,
        ChainBlockReason.UNCERTAIN,
        ChainBlockReason.NOT_ENDED,
    }
)


@dataclass(frozen=True)
class ChainBlock:
    """One earlier step of a change ticket that did not run OK.

    ``waits_for`` is the request that step's own run asked for, when the
    reason is :attr:`ChainBlockReason.WAITS_FOR_APPROVAL` and the run
    said which one; ``None`` otherwise.
    """

    request_id: uuid.UUID
    op_id: str
    reason: ChainBlockReason
    waits_for: uuid.UUID | None = None


def chain_block_message(block: ChainBlock) -> str:
    """The sentence a surface prints for *block*."""
    sentence = (
        f"An earlier step of this change ticket, {block.op_id}, "
        f"{CHAIN_BLOCK_REASON_TEXT[block.reason]}."
    )
    if block.reason is not ChainBlockReason.WAITS_FOR_APPROVAL:
        return sentence
    where = (
        f" Its request is {block.waits_for}."
        if block.waits_for is not None
        else " Find that request in the list of all requests."
    )
    return sentence + where


def chain_block_headline(blocks: Sequence[ChainBlock]) -> str:
    """The short badge a row shows for *blocks*.

    Two headlines, because one would have to lie about one of the cases.
    When every earlier step certainly never ran, the row says so. When any
    of them may already have changed something (:data:`MAY_HAVE_RUN`), the
    row says to check it instead -- telling an approver it "did not run"
    is what sends them to make the change a second time.
    """
    if any(block.reason in MAY_HAVE_RUN for block in blocks):
        return "Check earlier step"
    return "Earlier step did not run"


def _ticket_key(work_ref: str) -> str:
    """The grouping key for a stored ticket id: its cleaned form.

    A value the rule refuses keeps its own text, so it still groups with
    itself and never silently joins another ticket.
    """
    try:
        return normalize_work_ref(work_ref)
    except WorkRefError:
        return work_ref


def _waits_for_step(row: ApprovalRequest) -> uuid.UUID | None:
    """The request *row*'s own run asked to have approved, when it said so."""
    extras = (row.resume_result or {}).get("extras")
    raw = extras.get("approval_request_id") if isinstance(extras, dict) else None
    return _uuid_or_none(raw)


def block_reason(row: ApprovalRequest) -> ChainBlockReason | None:
    """Why *row* stops the steps after it, or ``None`` when it does not.

    A request that still waits stops nothing: it is an earlier step the
    approver can still approve, which the step numbers already say. A
    finished request is fine only when it was approved and its run ended
    ``executed`` -- the same test the in-order run uses to skip a step
    instead of stopping on it.

    The two cases a plain look at ``status`` and the run state would get
    wrong, both read the same way the in-order run reads them:

    * an ``expired`` row that carries a reviewer was approved first and
      then ended because nobody started the run, so it did have a
      decision;
    * a stored result of ``awaiting_approval`` is a run parked on a
      further approval, not a run that failed.
    """
    if row.status == ApprovalRequestStatus.PENDING.value:
        return None
    if row.status == ApprovalRequestStatus.REJECTED.value:
        return ChainBlockReason.REJECTED
    if row.status == ApprovalRequestStatus.EXPIRED.value:
        return (
            ChainBlockReason.EXPIRED_AFTER_APPROVAL if row.reviewed_by else ChainBlockReason.EXPIRED
        )
    if row.status == ApprovalRequestStatus.WITHDRAWN.value:
        return ChainBlockReason.WITHDRAWN
    if (row.resume_result or {}).get("status") == AWAITING_APPROVAL:
        return ChainBlockReason.WAITS_FOR_APPROVAL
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


async def _tickets_to_read(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_ref: str | None
) -> tuple[str, ...]:
    """The cleaned ticket ids whose rows are worth reading.

    One given ticket, or every ticket of the tenant that still has a
    pending request. Finished requests never leave the queue, so reading
    them all would grow with every decision the tenant has ever made, and
    only a pending request can be reported.
    """
    if work_ref is not None:
        return (_ticket_key(work_ref),)
    pending_refs = await session.execute(
        select(ApprovalRequest.work_ref)
        .where(
            ApprovalRequest.tenant_id == tenant_id,
            ApprovalRequest.status == ApprovalRequestStatus.PENDING.value,
            ApprovalRequest.work_ref.is_not(None),
        )
        .distinct()
    )
    return tuple(
        dict.fromkeys(_ticket_key(ref) for ref in pending_refs.scalars() if ref is not None)
    )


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
    answers. Tenant-isolated by the WHERE clause.

    Rows are grouped by the **cleaned** ticket id
    (:func:`~meho_backplane.work_ref.normalize_work_ref`), not by the
    stored text, so a ticket whose rows were stored in two forms is one
    chain on every surface. Without that, the filtered list would warn
    about a step that the bell panel and the request's own dialog -- which
    look the ticket up by one stored text -- would not, and the approver
    would meet the ordinary confirm after following the warning. The rows
    are selected on the trimmed stored text, which is the difference the
    cleaning rule makes, so either form of a ticket reads the other's rows.
    """
    # Only a pending request can be reported, so only a ticket that has one
    # is worth reading -- and that keeps the read bounded by the open work
    # rather than by every decision the tenant has ever made.
    keys = await _tickets_to_read(session, tenant_id=tenant_id, work_ref=work_ref)
    if not keys:
        return {}
    # Match on the trimmed stored text, so the two forms of one ticket --
    # the cleaned id and the text an older row kept -- are read together
    # whichever of them the pending row carries.
    stmt = (
        select(ApprovalRequest)
        .where(
            ApprovalRequest.tenant_id == tenant_id,
            func.trim(ApprovalRequest.work_ref).in_(keys),
        )
        .order_by(ApprovalRequest.created_at.asc(), ApprovalRequest.id.asc())
    )
    groups: dict[str, list[ApprovalRequest]] = {}
    for row in (await session.execute(stmt)).scalars():
        # The WHERE above already drops rows without a ticket; the column is
        # nullable, so read the key through a check rather than an assertion.
        if row.work_ref is None:
            continue
        groups.setdefault(_ticket_key(row.work_ref), []).append(row)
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
                seen.append(
                    ChainBlock(
                        request_id=row.id,
                        op_id=row.op_id,
                        reason=reason,
                        waits_for=(
                            _waits_for_step(row)
                            if reason is ChainBlockReason.WAITS_FOR_APPROVAL
                            else None
                        ),
                    )
                )
    return blocked
