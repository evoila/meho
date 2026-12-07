# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Earlier steps of a change ticket that did not run OK.

The step numbers next door (``test_approval_chain_order.py``) count the
requests of a ticket that still **wait**. That is the right answer for
"which waiting one comes first" and no answer at all for "may I approve
this one": a step that was refused, withdrawn, or ran and failed leaves
the numbering, and the request after it reads as step 1 of the rest with
nothing said about its missing prerequisite.

These tests pin the second question. The rule is the one the in-order
group run stops on: a finished step is fine only when it was approved
**and** its run ended ``executed``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.operations.approval_chain_blocks import (
    MAY_HAVE_RUN,
    ChainBlockReason,
    chain_block_headline,
    chain_block_message,
    pending_chain_blocks,
)
from meho_backplane.settings import get_settings

_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000a481")
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000b481")
_BASE = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_TICKET = "gh:evoila/meho#1"

_NEVER_RAN = "Earlier step did not run"
_CHECK = "Check earlier step"

_OK = {"status": "ok"}
_ERROR = {"status": "error", "error": "connect failed"}
_UNCERTAIN = {"status": "error", "extras": {"execution_outcome": "uncertain"}}
_PARKED = {"status": "awaiting_approval"}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every env var :class:`Settings` requires."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


def _row(
    *,
    minute: int,
    work_ref: str | None = _TICKET,
    status: str = ApprovalRequestStatus.PENDING.value,
    tenant_id: uuid.UUID = _TENANT,
    resume_result: dict[str, Any] | None = None,
    resumed_at: datetime | None = None,
    reviewed_by: str | None = None,
) -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        run_id=None,
        principal_sub="agent-sub",
        op_id=f"step.{minute}",
        connector_id="vault-1.x",
        target_id=None,
        params_hash="0" * 64,
        params={},
        proposed_effect={"op_id": f"step.{minute}", "connector_id": "vault-1.x"},
        status=status,
        work_ref=work_ref,
        created_at=_BASE + timedelta(minutes=minute),
        resume_result=resume_result,
        resumed_at=resumed_at,
        reviewed_by=reviewed_by,
    )


async def _add(session: AsyncSession, *rows: ApprovalRequest) -> list[uuid.UUID]:
    session.add_all(rows)
    await session.commit()
    return [row.id for row in rows]


def _reasons(blocks: tuple[Any, ...]) -> list[ChainBlockReason]:
    return [block.reason for block in blocks]


# ---------------------------------------------------------------------------
# What stops the steps after it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_step_blocks_the_one_after_it(session: AsyncSession) -> None:
    """The incident shape: the prerequisite was refused, the dependant was not.

    The step numbers cannot carry this. A rejected request is not pending,
    so it leaves them, and the request after it is numbered step 1 -- the
    one number that means "nothing earlier to worry about".
    """
    (rejected,) = await _add(session, _row(minute=1, status=ApprovalRequestStatus.REJECTED.value))
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [ChainBlockReason.REJECTED]
    assert blocked[after][0].request_id == rejected
    assert blocked[after][0].op_id == "step.1"


@pytest.mark.asyncio
async def test_one_pending_after_one_refused_is_reported(session: AsyncSession) -> None:
    """Two pending requests are not needed, and that is the point.

    The step numbers are only drawn for a ticket with two or more pending
    requests. A ticket with one refused step and one waiting step has one
    pending request, so it gets no numbers at all -- and it is exactly the
    case where the waiting step must not run.
    """
    await _add(session, _row(minute=1, status=ApprovalRequestStatus.REJECTED.value))
    (only_pending,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[only_pending]) == [ChainBlockReason.REJECTED]


@pytest.mark.asyncio
async def test_a_step_that_ran_ok_blocks_nothing(session: AsyncSession) -> None:
    """The one finished state that is fine: approved, and the run ended OK."""
    await _add(
        session,
        _row(
            minute=1,
            status=ApprovalRequestStatus.APPROVED.value,
            resume_result=_OK,
            resumed_at=_BASE,
        ),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert after not in blocked


@pytest.mark.parametrize(
    ("status", "resume_result", "resumed_at", "reason"),
    [
        (
            ApprovalRequestStatus.REJECTED.value,
            None,
            None,
            ChainBlockReason.REJECTED,
        ),
        (
            ApprovalRequestStatus.EXPIRED.value,
            None,
            None,
            ChainBlockReason.EXPIRED,
        ),
        (
            ApprovalRequestStatus.WITHDRAWN.value,
            None,
            None,
            ChainBlockReason.WITHDRAWN,
        ),
        (
            ApprovalRequestStatus.APPROVED.value,
            _ERROR,
            _BASE,
            ChainBlockReason.FAILED,
        ),
        (
            ApprovalRequestStatus.APPROVED.value,
            _UNCERTAIN,
            _BASE,
            ChainBlockReason.UNCERTAIN,
        ),
        # Claimed by a resumer, nothing stored back yet: the run may still
        # be going, so nobody may assume it finished.
        (
            ApprovalRequestStatus.APPROVED.value,
            None,
            _BASE,
            ChainBlockReason.NOT_ENDED,
        ),
        # Approved and nothing has claimed the run. A reveal-style step
        # runs when the person who asked fetches the value.
        (
            ApprovalRequestStatus.APPROVED.value,
            None,
            None,
            ChainBlockReason.NOT_RUN_YET,
        ),
    ],
)
@pytest.mark.asyncio
async def test_every_finished_state_that_is_not_a_clean_run_blocks(
    session: AsyncSession,
    status: str,
    resume_result: dict[str, Any] | None,
    resumed_at: datetime | None,
    reason: ChainBlockReason,
) -> None:
    """These are the states the in-order run stops on, one for one.

    If the two ever disagree, the group button and the plain list give the
    approver different advice about the same chain.
    """
    await _add(
        session,
        _row(minute=1, status=status, resume_result=resume_result, resumed_at=resumed_at),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [reason]


@pytest.mark.asyncio
async def test_a_step_that_still_waits_blocks_nothing(session: AsyncSession) -> None:
    """A pending earlier step is the case the step numbers already cover.

    Reporting it here too would put the blocked warning on every step of
    every healthy chain, and the word would stop meaning anything.
    """
    await _add(session, _row(minute=1), _row(minute=2))
    (third,) = await _add(session, _row(minute=3))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert third not in blocked


# ---------------------------------------------------------------------------
# Which steps it looks at
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_earlier_steps_block(session: AsyncSession) -> None:
    """A later step that was refused says nothing about an earlier one.

    The earlier step does not need it: it is the prerequisite, not the
    dependant. Warning here would stop an approver from finishing the part
    of the chain that is still good.
    """
    (first,) = await _add(session, _row(minute=1))
    await _add(session, _row(minute=2, status=ApprovalRequestStatus.REJECTED.value))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert first not in blocked


@pytest.mark.asyncio
async def test_every_earlier_bad_step_is_named_oldest_first(session: AsyncSession) -> None:
    """Two things went wrong before this step, so the approver reads both."""
    await _add(
        session,
        _row(minute=1, status=ApprovalRequestStatus.REJECTED.value),
        _row(
            minute=2,
            status=ApprovalRequestStatus.APPROVED.value,
            resume_result=_ERROR,
            resumed_at=_BASE,
        ),
    )
    (third,) = await _add(session, _row(minute=3))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[third]) == [ChainBlockReason.REJECTED, ChainBlockReason.FAILED]
    assert [block.op_id for block in blocked[third]] == ["step.1", "step.2"]


@pytest.mark.asyncio
async def test_a_ticket_with_nothing_waiting_is_not_read(session: AsyncSession) -> None:
    """Only a pending request can be reported, so a finished ticket is skipped.

    Finished requests never leave the queue. Reading them all on every list
    render would grow with every decision the tenant has ever made, so the
    read is bounded to the tickets that still have a waiting step -- and a
    ticket with none contributes nothing either way.
    """
    await _add(
        session,
        _row(minute=1, status=ApprovalRequestStatus.REJECTED.value),
        _row(minute=2, status=ApprovalRequestStatus.REJECTED.value),
    )

    assert await pending_chain_blocks(session, tenant_id=_TENANT) == {}


@pytest.mark.asyncio
async def test_another_ticket_does_not_block(session: AsyncSession) -> None:
    """A change ticket is the whole grouping; an older refusal elsewhere is
    not a prerequisite of this one."""
    await _add(
        session,
        _row(minute=1, work_ref="gh:evoila/meho#2", status=ApprovalRequestStatus.REJECTED.value),
    )
    (mine,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert mine not in blocked


@pytest.mark.asyncio
async def test_a_request_with_no_ticket_is_never_blocked(session: AsyncSession) -> None:
    """With no ticket there is no group, so there is no chain to break."""
    await _add(session, _row(minute=1, status=ApprovalRequestStatus.REJECTED.value))
    (loose,) = await _add(session, _row(minute=2, work_ref=None))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert loose not in blocked


@pytest.mark.asyncio
async def test_another_tenant_does_not_block(session: AsyncSession) -> None:
    """Tenant isolation: the same ticket text in another tenant is another
    chain, and reading across tenants would also show that it is there."""
    await _add(
        session,
        _row(
            minute=1,
            tenant_id=_OTHER_TENANT,
            status=ApprovalRequestStatus.REJECTED.value,
        ),
    )
    (mine,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert mine not in blocked
    assert all(block_id != mine for block_id in blocked)


@pytest.mark.asyncio
async def test_the_ticket_filter_matches_both_stored_forms(session: AsyncSession) -> None:
    """A row stored before the cleaning rule keeps its old text, and the
    filtered list shows both -- so both must be one chain here too.

    The cleaning trims the text, so the two forms of one ticket are the
    trimmed one and the untrimmed one the older row kept.
    """
    untrimmed = f" {_TICKET} "
    await _add(
        session,
        _row(minute=1, work_ref=untrimmed, status=ApprovalRequestStatus.REJECTED.value),
    )
    (after,) = await _add(session, _row(minute=2, work_ref=_TICKET))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT, work_ref=untrimmed)

    assert _reasons(blocked[after]) == [ChainBlockReason.REJECTED]


@pytest.mark.asyncio
async def test_the_ticket_filter_leaves_other_tickets_out(session: AsyncSession) -> None:
    await _add(
        session,
        _row(minute=1, work_ref="gh:evoila/meho#2", status=ApprovalRequestStatus.REJECTED.value),
    )
    (other,) = await _add(session, _row(minute=2, work_ref="gh:evoila/meho#2"))
    await _add(session, _row(minute=3, status=ApprovalRequestStatus.REJECTED.value))
    (mine,) = await _add(session, _row(minute=4))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT, work_ref=_TICKET)

    assert mine in blocked
    assert other not in blocked


# ---------------------------------------------------------------------------
# What the approver reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_message_names_the_step_and_what_happened(session: AsyncSession) -> None:
    """Every surface prints this sentence, so it has to stand on its own."""
    await _add(session, _row(minute=1, status=ApprovalRequestStatus.REJECTED.value))
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)
    message = chain_block_message(blocked[after][0])

    assert "step.1" in message
    assert "was rejected" in message


def test_every_reason_has_a_sentence() -> None:
    """A reason with no text would print an empty warning on three surfaces."""
    from meho_backplane.operations.approval_chain_blocks import CHAIN_BLOCK_REASON_TEXT

    assert set(CHAIN_BLOCK_REASON_TEXT) == set(ChainBlockReason)
    assert all(text.strip() for text in CHAIN_BLOCK_REASON_TEXT.values())


#: The reasons where no run was ever claimed, so "did not run" is true.
#: Kept here rather than in the module so the two lists are written by
#: different hands and a new reason cannot satisfy both at once.
_NEVER_RAN_REASONS = frozenset(
    {
        ChainBlockReason.REJECTED,
        ChainBlockReason.EXPIRED,
        ChainBlockReason.EXPIRED_AFTER_APPROVAL,
        ChainBlockReason.WITHDRAWN,
        ChainBlockReason.NOT_RUN_YET,
    }
)


def test_every_reason_says_whether_the_step_ran() -> None:
    """A new reason must be put on one side of the badge or the other.

    The badge claims a fact about the earlier step. A reason that is in
    neither list silently takes "Earlier step did not run", which is how a
    parked run -- one that had started -- came to be announced as a step
    that never ran. Adding a reason now fails here until it is classified.
    """
    assert set(ChainBlockReason) == MAY_HAVE_RUN | _NEVER_RAN_REASONS
    assert not (MAY_HAVE_RUN & _NEVER_RAN_REASONS)


# ---------------------------------------------------------------------------
# Saying the right thing about what already happened
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_expired_step_that_was_approved_first_does_not_read_as_undecided(
    session: AsyncSession,
) -> None:
    """``expired`` does not always mean "nobody decided it".

    The sweep that ends an approved request nobody started in time moves
    it to ``expired`` and leaves its reviewer on the row. Telling the next
    approver it "expired without a decision" says nobody decided a request
    that someone approved.
    """
    await _add(
        session,
        _row(
            minute=1,
            status=ApprovalRequestStatus.EXPIRED.value,
            reviewed_by="someone@example.test",
        ),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [ChainBlockReason.EXPIRED_AFTER_APPROVAL]
    message = chain_block_message(blocked[after][0])
    assert "without a decision" not in message
    assert "nobody started it in time" in message


@pytest.mark.asyncio
async def test_an_expired_step_nobody_decided_still_says_so(session: AsyncSession) -> None:
    """The other half of the split, so the fix did not swap one error for another."""
    await _add(session, _row(minute=1, status=ApprovalRequestStatus.EXPIRED.value))
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [ChainBlockReason.EXPIRED]
    assert "without a decision" in chain_block_message(blocked[after][0])


@pytest.mark.asyncio
async def test_a_step_parked_on_a_further_approval_is_not_a_failed_run(
    session: AsyncSession,
) -> None:
    """A run that asked for its own approval has not failed.

    Its stored result is not ``ok``, so the shared run-state rule calls it
    ``failed``. The in-order run reads that case on its own and names the
    request being waited for; the plain list has to do the same, or the
    approver is told a run broke when it is simply waiting.
    """
    waiting_for = uuid.uuid4()
    await _add(
        session,
        _row(
            minute=1,
            status=ApprovalRequestStatus.APPROVED.value,
            resumed_at=_BASE,
            resume_result={
                "status": "awaiting_approval",
                "extras": {"approval_request_id": str(waiting_for)},
            },
        ),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [ChainBlockReason.WAITS_FOR_APPROVAL]
    assert blocked[after][0].waits_for == waiting_for
    message = chain_block_message(blocked[after][0])
    assert "did not end OK" not in message
    assert str(waiting_for) in message


@pytest.mark.asyncio
async def test_a_parked_step_with_no_named_request_still_says_where_to_look(
    session: AsyncSession,
) -> None:
    """The run did not say which request it made, so the message says so."""
    await _add(
        session,
        _row(
            minute=1,
            status=ApprovalRequestStatus.APPROVED.value,
            resumed_at=_BASE,
            resume_result={"status": "awaiting_approval"},
        ),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert blocked[after][0].waits_for is None
    assert "list of all requests" in chain_block_message(blocked[after][0])


@pytest.mark.parametrize(
    ("status", "resume_result", "resumed_at", "reviewed_by", "headline"),
    [
        # Certainly never ran: no run was ever claimed.
        (ApprovalRequestStatus.REJECTED.value, None, None, None, _NEVER_RAN),
        (ApprovalRequestStatus.WITHDRAWN.value, None, None, None, _NEVER_RAN),
        (ApprovalRequestStatus.EXPIRED.value, None, None, None, _NEVER_RAN),
        (ApprovalRequestStatus.EXPIRED.value, None, None, "sam@example.test", _NEVER_RAN),
        (ApprovalRequestStatus.APPROVED.value, None, None, None, _NEVER_RAN),
        # The run started, so it may already have changed something.
        (ApprovalRequestStatus.APPROVED.value, _ERROR, _BASE, None, _CHECK),
        (ApprovalRequestStatus.APPROVED.value, _UNCERTAIN, _BASE, None, _CHECK),
        (ApprovalRequestStatus.APPROVED.value, None, _BASE, None, _CHECK),
        # Parked on a further approval: it ran far enough for one of its
        # own steps to ask for one, so whatever it did before may stand.
        (ApprovalRequestStatus.APPROVED.value, _PARKED, _BASE, None, _CHECK),
    ],
)
@pytest.mark.asyncio
async def test_the_badge_never_says_a_step_did_not_run_when_it_may_have(
    session: AsyncSession,
    status: str,
    resume_result: dict[str, Any] | None,
    resumed_at: datetime | None,
    reviewed_by: str | None,
    headline: str,
) -> None:
    """A run that failed, is unknown, or stored nothing may have taken effect.

    "Earlier step did not run" on one of those sends the approver to make
    the change a second time, which is the duplicate this whole area is
    about.
    """
    await _add(
        session,
        _row(
            minute=1,
            status=status,
            resume_result=resume_result,
            resumed_at=resumed_at,
            reviewed_by=reviewed_by,
        ),
    )
    (after,) = await _add(session, _row(minute=2))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert chain_block_headline(blocked[after]) == headline


@pytest.mark.asyncio
async def test_one_step_that_may_have_run_decides_the_badge(session: AsyncSession) -> None:
    """Mixed reasons take the careful headline, not the first one."""
    await _add(
        session,
        _row(minute=1, status=ApprovalRequestStatus.REJECTED.value),
        _row(
            minute=2,
            status=ApprovalRequestStatus.APPROVED.value,
            resume_result=_UNCERTAIN,
            resumed_at=_BASE,
        ),
    )
    (third,) = await _add(session, _row(minute=3))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert chain_block_headline(blocked[third]) == "Check earlier step"


# ---------------------------------------------------------------------------
# One ticket, whichever way it was stored
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_stored_forms_are_one_chain_without_a_filter(
    session: AsyncSession,
) -> None:
    """The bell panel and the unfiltered list read every ticket at once.

    They have no filter text to match both forms with, so grouping on the
    stored text would make the two forms two chains -- and the warning the
    filtered list shows would not be there.
    """
    await _add(
        session,
        _row(
            minute=1,
            work_ref=f" {_TICKET} ",
            status=ApprovalRequestStatus.REJECTED.value,
        ),
    )
    (after,) = await _add(session, _row(minute=2, work_ref=_TICKET))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT)

    assert _reasons(blocked[after]) == [ChainBlockReason.REJECTED]


@pytest.mark.asyncio
async def test_the_dialogs_lookup_by_one_stored_form_finds_the_other(
    session: AsyncSession,
) -> None:
    """A request's own dialog looks its ticket up by the text on its row.

    If that read missed the rows stored in the other form, the approver
    could follow the warning from the filtered list into a dialog that
    offers the ordinary confirm.
    """
    await _add(
        session,
        _row(
            minute=1,
            work_ref=f" {_TICKET} ",
            status=ApprovalRequestStatus.REJECTED.value,
        ),
    )
    (after,) = await _add(session, _row(minute=2, work_ref=_TICKET))

    blocked = await pending_chain_blocks(session, tenant_id=_TENANT, work_ref=_TICKET)

    assert _reasons(blocked[after]) == [ChainBlockReason.REJECTED]
