# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The weekly knowledge upkeep job (:mod:`meho_backplane.lessons.upkeep`).

Runs on a test tenant: merge, retire, refresh, the list for a reviewer,
the report rows, and the loop's start and stop.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, LessonRetrieval, MemoryRevision
from meho_backplane.kb.service import KbService
from meho_backplane.kb.stale_revision import KbStaleRevisionError
from meho_backplane.lessons import upkeep
from meho_backplane.lessons.metrics import RetrievalNumbers
from meho_backplane.lessons.upkeep import (
    SYSTEM_OPERATOR_SUB,
    UPKEEP_PATH,
    UPKEEP_SYSTEM_TENANT_ID,
    UpkeepIncompleteError,
    run_upkeep,
    start_knowledge_upkeep,
    stop_knowledge_upkeep,
)
from meho_backplane.memory.schemas import MemoryScope
from meho_backplane.memory.service import MemoryService
from meho_backplane.settings import Settings, get_settings
from tests._kb_embedding_stub import fake_embedding_service
from tests._lessons_helpers import seed_dispatch, seed_retrieval, seed_tenant

TENANT = uuid.UUID("00000000-0000-0000-0000-0000000057e1")
NOW = datetime.now(UTC)
TARGET = uuid.UUID("00000000-0000-0000-0000-00000000f001")
TARGET_2 = uuid.UUID("00000000-0000-0000-0000-00000000f002")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
async def _tenant() -> None:
    await seed_tenant(TENANT)


async def _status(slug: str) -> dict[str, object]:
    entry = await KbService().get_entry(TENANT, slug)
    assert entry is not None
    return entry.metadata


async def _update(slug: str, body: str, metadata: dict[str, object] | None = None) -> None:
    """Change an existing entry, naming the revision it has now."""
    entry = await KbService().get_entry(TENANT, slug)
    assert entry is not None
    await KbService().create_entry(
        TENANT, slug, body, metadata, expected_revision=entry.revision_id
    )


@pytest.mark.asyncio
async def test_duplicates_merge_into_the_confirmed_copy() -> None:
    service = KbService()
    await service.create_entry(TENANT, "a-old", "Restart the agent first.", {"status": "candidate"})
    await service.create_entry(
        TENANT, "b-confirmed", "Restart the agent first.", {"status": "confirmed"}
    )
    await service.create_entry(TENANT, "c-other", "Something else.")

    reports = await run_upkeep(now=NOW)

    old = await _status("a-old")
    assert old["status"] == "replaced"
    assert old["replaced_by"] == "b-confirmed"
    assert (await _status("b-confirmed"))["status"] == "confirmed"
    assert "status" not in await _status("c-other")
    report = reports[TENANT]
    assert report.merged_count == 1
    assert [(m.slug, m.into) for m in report.merged] == [("a-old", "b-confirmed")]


@pytest.mark.asyncio
async def test_without_a_confirmed_copy_the_oldest_is_kept() -> None:
    service = KbService()
    await service.create_entry(TENANT, "z-first", "same body")
    await service.create_entry(TENANT, "a-second", "same body")
    await run_upkeep(now=NOW)
    assert (await _status("a-second"))["replaced_by"] == "z-first"
    assert "status" not in await _status("z-first")


@pytest.mark.asyncio
async def test_an_unconfirmed_copy_of_another_creator_is_listed_and_not_replaced() -> None:
    service = KbService()
    await service.create_entry(TENANT, "agent-note", "Open port 22.", actor_sub="agent:bot")
    await service.create_entry(
        TENANT, "admin-note", "Open port 22.", {"status": "candidate"}, actor_sub="person-admin"
    )

    reports = await run_upkeep(now=NOW)

    assert (await _status("admin-note"))["status"] == "candidate"
    assert "status" not in await _status("agent-note")
    report = reports[TENANT]
    assert report.merged == []
    assert report.merge_for_review_count == 1
    assert [(m.slug, m.same_as) for m in report.merge_for_review] == [("admin-note", "agent-note")]


@pytest.mark.asyncio
async def test_two_copies_of_one_creator_still_merge() -> None:
    service = KbService()
    await service.create_entry(TENANT, "first", "Open port 22.", actor_sub="agent:bot")
    await service.create_entry(TENANT, "second", "Open port 22.", actor_sub="agent:bot")

    reports = await run_upkeep(now=NOW)

    assert (await _status("second"))["replaced_by"] == "first"
    assert reports[TENANT].merge_for_review == []


@pytest.mark.asyncio
async def test_a_confirmed_kept_entry_still_replaces_a_copy_of_another_creator() -> None:
    service = KbService()
    await service.create_entry(TENANT, "agent-copy", "Open port 22.", actor_sub="agent:bot")
    await service.create_entry(
        TENANT, "reviewed", "Open port 22.", {"status": "confirmed"}, actor_sub="person-admin"
    )

    reports = await run_upkeep(now=NOW)

    assert (await _status("agent-copy"))["replaced_by"] == "reviewed"
    assert reports[TENANT].merge_for_review == []


@pytest.mark.asyncio
async def test_expired_entries_are_retired_and_others_stay() -> None:
    service = KbService()
    past = (NOW - timedelta(days=1)).isoformat()
    future = (NOW + timedelta(days=30)).isoformat()
    await service.create_entry(TENANT, "old", "old", {"status": "candidate", "expires_at": past})
    await service.create_entry(TENANT, "new", "new", {"status": "candidate", "expires_at": future})
    await service.create_entry(TENANT, "kept", "kept", {"status": "confirmed"})

    reports = await run_upkeep(now=NOW)

    assert (await _status("old"))["status"] == "retired"
    assert (await _status("new"))["status"] == "candidate"
    assert (await _status("kept"))["status"] == "confirmed"
    assert reports[TENANT].retired == ["old"]


@pytest.mark.asyncio
async def test_a_retired_entry_has_a_new_revision_and_an_older_write_is_stale() -> None:
    past = (NOW - timedelta(days=1)).isoformat()
    before, _ = await KbService().create_entry(
        TENANT, "old", "old", {"status": "candidate", "expires_at": past}, actor_sub="user-a"
    )

    await run_upkeep(now=NOW)

    after = await KbService().get_entry(TENANT, "old")
    assert after is not None
    assert after.revision_id != before.revision_id
    revision = await KbService().get_revision(TENANT, after.id, after.revision_id)
    assert revision is not None
    assert revision.body == "old"
    with pytest.raises(KbStaleRevisionError) as refused:
        await KbService().create_entry(
            TENANT, "old", "old", {"status": "candidate"}, expected_revision=before.revision_id
        )
    assert refused.value.detail.changed_by == SYSTEM_OPERATOR_SUB
    assert after.metadata["last_updated_by_sub"] == SYSTEM_OPERATOR_SUB
    assert after.metadata["created_by_sub"] == "user-a"


@pytest.mark.asyncio
async def test_a_used_confirmed_entry_gets_confirmed_at_again() -> None:
    entry, _ = await KbService().create_entry(
        TENANT, "lesson", "body", {"status": "confirmed", "confirmed_at": "2026-01-01"}
    )
    session_id = uuid.uuid4()
    used_at = NOW - timedelta(hours=1)
    await seed_retrieval(
        tenant_id=TENANT,
        entry_id=entry.id,
        session_id=session_id,
        at=used_at - timedelta(minutes=5),
    )
    await seed_dispatch(tenant_id=TENANT, session_id=session_id, at=used_at, target_id=TARGET)

    reports = await run_upkeep(now=NOW)

    stored = await _status("lesson")
    assert datetime.fromisoformat(str(stored["confirmed_at"])) == used_at
    assert [r.slug for r in reports[TENANT].refreshed] == ["lesson"]
    again = await run_upkeep(now=NOW)
    assert again[TENANT].refreshed == [], "a second run changes nothing"


@pytest.mark.asyncio
async def test_a_retrieval_without_a_later_success_refreshes_nothing() -> None:
    entry, _ = await KbService().create_entry(TENANT, "lesson", "body", {"status": "confirmed"})
    session_id = uuid.uuid4()
    await seed_dispatch(tenant_id=TENANT, session_id=session_id, at=NOW - timedelta(hours=2))
    await seed_retrieval(
        tenant_id=TENANT, entry_id=entry.id, session_id=session_id, at=NOW - timedelta(hours=1)
    )
    await seed_dispatch(
        tenant_id=TENANT, session_id=session_id, at=NOW - timedelta(minutes=5), status_code=500
    )
    reports = await run_upkeep(now=NOW)
    assert "confirmed_at" not in await _status("lesson")
    assert reports[TENANT].refreshed == []


@pytest.mark.asyncio
async def test_a_used_confirmed_memory_entry_gets_confirmed_at_and_a_revision() -> None:
    operator = Operator(
        sub="admin",
        name=None,
        email=None,
        raw_jwt="not-a-real-jwt",
        tenant_id=TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )
    memory = await MemoryService().remember(
        operator,
        scope=MemoryScope.TENANT,
        slug="m",
        body="memory",
        metadata={"status": "confirmed"},
    )
    session_id = uuid.uuid4()
    used_at = NOW - timedelta(hours=1)
    await seed_retrieval(
        tenant_id=TENANT,
        entry_id=memory.id,
        session_id=session_id,
        at=used_at - timedelta(minutes=1),
        store="memory",
    )
    await seed_dispatch(tenant_id=TENANT, session_id=session_id, at=used_at)

    reports = await run_upkeep(now=NOW)

    assert [(r.store, r.slug) for r in reports[TENANT].refreshed] == [("memory", memory.slug)]
    async with get_sessionmaker()() as session:
        revisions = (
            await session.scalars(
                select(MemoryRevision)
                .where(MemoryRevision.entry_id == memory.id)
                .order_by(MemoryRevision.revision_number)
            )
        ).all()
    assert revisions[-1].written_by_sub == SYSTEM_OPERATOR_SUB
    assert datetime.fromisoformat(str(revisions[-1].doc_metadata["confirmed_at"])) == used_at


@pytest.mark.asyncio
async def test_a_used_candidate_is_listed_for_a_reviewer_and_never_confirmed() -> None:
    entry, _ = await KbService().create_entry(TENANT, "idea", "body", {"status": "candidate"})
    s1, s2, s3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for session_id, target in ((s1, TARGET), (s2, TARGET_2), (s3, TARGET)):
        await seed_retrieval(
            tenant_id=TENANT, entry_id=entry.id, session_id=session_id, at=NOW - timedelta(hours=2)
        )
        await seed_dispatch(
            tenant_id=TENANT, session_id=session_id, at=NOW - timedelta(hours=1), target_id=target
        )
    # Two searches in one session are one story, not two.
    await seed_retrieval(
        tenant_id=TENANT, entry_id=entry.id, session_id=s1, at=NOW - timedelta(minutes=90)
    )

    reports = await run_upkeep(now=NOW)

    (candidate,) = reports[TENANT].for_review
    assert (candidate.slug, candidate.sessions, candidate.targets) == ("idea", 3, 2)
    assert (candidate.search_sessions, candidate.recall_sessions) == (3, 0)
    stored = await _status("idea")
    assert stored["status"] == "candidate"
    assert "confirmed_at" not in stored


@pytest.mark.asyncio
async def test_a_candidate_counts_sessions_after_a_search_and_after_it_was_shown() -> None:
    entry, _ = await KbService().create_entry(TENANT, "idea", "body", {"status": "candidate"})
    searched, shown, both, unused = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for session_id, channels in (
        (searched, ("search",)),
        (shown, ("recall",)),
        (both, ("search", "recall")),
        (unused, ("recall",)),
    ):
        for channel in channels:
            await seed_retrieval(
                tenant_id=TENANT,
                entry_id=entry.id,
                session_id=session_id,
                at=NOW - timedelta(hours=2),
                channel=channel,
            )
        if session_id != unused:
            await seed_dispatch(
                tenant_id=TENANT, session_id=session_id, at=NOW - timedelta(hours=1)
            )

    reports = await run_upkeep(now=NOW)

    (candidate,) = reports[TENANT].for_review
    assert candidate.sessions == 3
    assert (candidate.search_sessions, candidate.recall_sessions) == (2, 2)


@pytest.mark.asyncio
async def test_old_retrievals_are_deleted() -> None:
    await seed_retrieval(
        tenant_id=TENANT,
        entry_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        at=NOW - timedelta(days=200),
    )
    await seed_retrieval(
        tenant_id=TENANT,
        entry_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        at=NOW - timedelta(days=10),
    )
    await run_upkeep(now=NOW)
    async with get_sessionmaker()() as session:
        left = (await session.scalars(select(LessonRetrieval))).all()
    assert len(left) == 1


@pytest.mark.asyncio
async def test_a_tick_writes_one_report_per_tenant_and_a_total() -> None:
    service = KbService()
    past = (NOW - timedelta(days=1)).isoformat()
    await service.create_entry(TENANT, "old", "old", {"status": "candidate", "expires_at": past})
    await service.create_entry(TENANT, "copy-1", "same")
    await service.create_entry(TENANT, "copy-2", "same")

    await upkeep._run_one_tick()

    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.path == UPKEEP_PATH, AuditLog.operator_sub == SYSTEM_OPERATOR_SUB
                )
            )
        ).all()
    by_tenant = {row.tenant_id: row.payload for row in rows}
    assert {TENANT, UPKEEP_SYSTEM_TENANT_ID} <= set(by_tenant)
    report = by_tenant[TENANT]
    assert report["retired"] == ["old"]
    assert report["merged"] == [{"slug": "copy-2", "into": "copy-1"}]
    assert report["refreshed"] == []
    assert set(report["numbers"]) >= {
        "repeat_mistake_pct",
        "hit_rate_pct",
        "precision_pct",
        "first_correct_action_median_seconds",
    }
    assert by_tenant[UPKEEP_SYSTEM_TENANT_ID]["merged_count"] == 1
    assert by_tenant[UPKEEP_SYSTEM_TENANT_ID]["retired_count"] == 1


def test_settings_default_off_and_fixed_weekly_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    from meho_backplane.lessons import upkeep as lessons_upkeep

    monkeypatch.delenv("KNOWLEDGE_UPKEEP_ENABLED", raising=False)
    monkeypatch.setenv("KNOWLEDGE_UPKEEP_INTERVAL_SECONDS", "60")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.knowledge_upkeep_enabled is False
    assert Settings.model_fields["knowledge_upkeep_enabled"].default is False
    assert not hasattr(settings, "knowledge_upkeep_interval_seconds")
    assert lessons_upkeep.UPKEEP_INTERVAL_SECONDS == 604800
    monkeypatch.setenv("KNOWLEDGE_UPKEEP_ENABLED", "true")
    get_settings.cache_clear()
    assert get_settings().knowledge_upkeep_enabled is True


@pytest.mark.asyncio
async def test_upkeep_loop_waits_one_week_even_when_removed_interval_env_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``KNOWLEDGE_UPKEEP_ENABLED=true`` and ``KNOWLEDGE_UPKEEP_INTERVAL_SECONDS=60`` wait 7d."""
    from meho_backplane.lessons import upkeep as lessons_upkeep

    monkeypatch.setenv("KNOWLEDGE_UPKEEP_ENABLED", "true")
    monkeypatch.setenv("KNOWLEDGE_UPKEEP_INTERVAL_SECONDS", "60")
    get_settings.cache_clear()
    seen: list[int] = []

    async def _fake_wait(**kwargs: Any) -> None:
        seen.append(int(kwargs["interval_seconds"]))
        raise asyncio.CancelledError

    monkeypatch.setattr(lessons_upkeep, "wait_until_first_run", _fake_wait)
    with pytest.raises(asyncio.CancelledError):
        await lessons_upkeep._upkeep_loop()
    assert seen == [604800]


@pytest.mark.asyncio
async def test_the_loop_starts_and_stops_cleanly() -> None:
    task = start_knowledge_upkeep()
    await asyncio.sleep(0)
    assert not task.done()
    await stop_knowledge_upkeep(task)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_the_same_body_in_two_tenants_is_not_merged() -> None:
    other = uuid.UUID("00000000-0000-0000-0000-0000000057e2")
    await KbService().create_entry(TENANT, "note", "same body")
    await KbService().create_entry(other, "note", "same body")
    reports = await run_upkeep(now=NOW)
    assert reports[TENANT].merged == []
    assert "status" not in await _status("note")


@pytest.mark.asyncio
async def test_a_merge_twice_changes_nothing_more() -> None:
    await KbService().create_entry(TENANT, "a", "same")
    await KbService().create_entry(TENANT, "b", "same")
    first = await run_upkeep(now=NOW)
    second = await run_upkeep(now=NOW)
    assert first[TENANT].merged_count == 1
    assert second[TENANT].merged_count == 0


def _after_scan(edit: Callable[[], Awaitable[object]]) -> object:
    """Patch the scan so *edit* runs once, after the job read the entries."""
    real_read = upkeep._read
    done = False

    async def read_then_edit(stmt: object) -> list[object]:
        nonlocal done
        rows = await real_read(stmt)
        if not done:
            done = True
            await edit()
        return rows

    return patch.object(upkeep, "_read", read_then_edit)


@pytest.mark.asyncio
async def test_an_entry_confirmed_after_the_read_is_not_retired() -> None:
    past = (NOW - timedelta(days=1)).isoformat()
    await KbService().create_entry(
        TENANT, "old", "old", {"status": "candidate", "expires_at": past}
    )

    async def reviewer_confirms() -> None:
        await _update("old", "old", {"status": "confirmed"})

    with _after_scan(reviewer_confirms):
        reports = await run_upkeep(now=NOW)

    assert reports[TENANT].retired == []
    assert (await _status("old"))["status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("Set MODE=PROD.", "Set MODE=prod.", id="case"),
        pytest.param("if ok:\n    run()\nstop()", "if ok:\n    run()\n    stop()", id="indent"),
        pytest.param("a  b", "a b", id="spaces"),
    ],
)
async def test_bodies_that_differ_in_case_or_spaces_are_not_merged(first: str, second: str) -> None:
    await KbService().create_entry(TENANT, "one", first)
    await KbService().create_entry(TENANT, "two", second)
    reports = await run_upkeep(now=NOW)
    assert reports[TENANT].merged == []
    assert "status" not in await _status("one")
    assert "status" not in await _status("two")


@pytest.mark.asyncio
async def test_a_copy_edited_after_the_scan_is_not_replaced() -> None:
    await KbService().create_entry(TENANT, "a", "same")
    await KbService().create_entry(TENANT, "b", "same")

    async def edit_copy() -> None:
        await _update("b", "a new, different lesson")

    with _after_scan(edit_copy):
        reports = await run_upkeep(now=NOW)

    assert reports[TENANT].merged == []
    assert "status" not in await _status("b")


@pytest.mark.asyncio
async def test_a_copy_is_not_replaced_when_the_kept_entry_changed_or_is_gone() -> None:
    await KbService().create_entry(TENANT, "a", "same")
    await KbService().create_entry(TENANT, "b", "same")
    await KbService().create_entry(TENANT, "c", "other")
    await KbService().create_entry(TENANT, "d", "other")

    async def edit_and_delete_keepers() -> None:
        await _update("a", "a new body")
        assert await KbService().delete_entry(TENANT, "c")

    with _after_scan(edit_and_delete_keepers):
        reports = await run_upkeep(now=NOW)

    assert reports[TENANT].merged == []
    assert "status" not in await _status("b")
    assert "status" not in await _status("d")


@pytest.mark.asyncio
async def test_a_failed_report_rolls_back_the_changes_and_writes_no_total() -> None:
    await KbService().create_entry(TENANT, "copy-1", "same")
    await KbService().create_entry(TENANT, "copy-2", "same")
    real_row = upkeep._report_row

    def broken_row(*args: Any) -> AuditLog:
        row = real_row(*args)
        row.path = None  # type: ignore[assignment]  # NOT NULL: the commit fails
        return row

    with patch.object(upkeep, "_report_row", broken_row), pytest.raises(UpkeepIncompleteError):
        await upkeep._run_one_tick()

    assert "status" not in await _status("copy-2")
    assert await _upkeep_rows() == {}

    await upkeep._run_one_tick()

    assert (await _status("copy-2"))["status"] == "replaced"
    rows = await _upkeep_rows()
    assert rows[TENANT]["merged"] == [{"slug": "copy-2", "into": "copy-1"}]
    assert rows[UPKEEP_SYSTEM_TENANT_ID]["merged_count"] == 1


async def _upkeep_rows() -> dict[uuid.UUID, Any]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.path == UPKEEP_PATH, AuditLog.operator_sub == SYSTEM_OPERATOR_SUB
                )
            )
        ).all()
    return {row.tenant_id: row.payload for row in rows}


def test_report_lists_are_cut_but_counts_are_complete() -> None:
    changes = upkeep._Changes()
    changes.retired[TENANT] = [f"slug-{i:03}" for i in range(upkeep.REPORT_LIST_LIMIT + 5)]
    empty = RetrievalNumbers(
        hit_rate_pct=None,
        hit_rate_retrievals=0,
        hit_rate_used=0,
        precision_pct=None,
        precision_judged=0,
        precision_right=0,
    )
    numbers = upkeep.LearningMetrics(
        repeat_mistake_pct=None,
        repeat_mistake_failures=0,
        repeat_mistake_repeats=0,
        hit_rate_pct=None,
        hit_rate_retrievals=0,
        hit_rate_used=0,
        precision_pct=None,
        precision_judged=0,
        precision_right=0,
        first_correct_action_median_seconds=None,
        first_correct_action_sessions=0,
        search=empty,
        recall=empty,
    )
    report = upkeep._report(TENANT, changes, since=NOW, now=NOW, numbers=numbers)
    assert report.retired_count == upkeep.REPORT_LIST_LIMIT + 5
    assert len(report.retired) == upkeep.REPORT_LIST_LIMIT


@pytest.mark.asyncio
async def test_the_loop_survives_a_failed_run() -> None:
    sleeps = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError

    tick = AsyncMock(side_effect=[RuntimeError("database down"), None])
    with (
        patch.object(upkeep, "wait_until_first_run", AsyncMock()),
        patch.object(upkeep, "_run_one_tick", tick),
        patch.object(upkeep.asyncio, "sleep", fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await upkeep._upkeep_loop()
    assert tick.await_count == 2
