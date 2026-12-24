# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The list of one change: which requests it takes, its hash and its run note."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import pairwise
from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalPresenceChallenge, ApprovalRequest, Tenant
from meho_backplane.operations import approval_lists as lists
from meho_backplane.operations.approval_queue import ApprovalNotFoundError
from meho_backplane.settings import Settings, get_settings
from meho_backplane.ui.auth.session_kind import kind_of_sign_in, on_phone
from tests.test_ui_approvals import _TENANT_A, _TENANT_B, _bff_env, _operator

__all__ = ["_bff_env"]

_CHANGE = "gh:example/repo#7"
_BASE = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _required(_bff_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", "required")
    get_settings.cache_clear()


def _admin(**changes: Any) -> Operator:
    operator = _operator(tenant_id=_TENANT_A, role=TenantRole.TENANT_ADMIN)
    return operator.model_copy(update=changes)


def _row(step: int, level: str = "dangerous", **values: Any) -> ApprovalRequest:
    effect = {"safety_level": level, "registered_level": level, **values.pop("effect", {})}
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": _TENANT_A,
        "principal_sub": "agent-7",
        "op_id": "op.same",
        "connector_id": "linux",
        "params_hash": "0" * 64,
        "params": {},
        "proposed_effect": effect,
        "preview_hash": "1" * 64 if level == "destructive" else None,
        "status": "pending",
        "work_ref": _CHANGE,
        "created_at": _BASE + timedelta(seconds=step),
        "expires_at": datetime.now(UTC) + timedelta(days=1),
        **values,
    }
    return ApprovalRequest(**fields)


async def _store(*rows: ApprovalRequest) -> list[uuid.UUID]:
    ids = [row.id for row in rows]
    async with get_sessionmaker()() as session, session.begin():
        for tenant, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
            if await session.get(Tenant, tenant) is None:
                session.add(Tenant(id=tenant, slug=slug, name=slug))
        await session.flush()
        session.add_all(rows)
    return ids


async def _build(ids: list[uuid.UUID], operator: Operator | None = None) -> lists.ApprovalList:
    async with get_sessionmaker()() as session:
        return await lists.build_list(session, operator or _admin(), ids)


async def _refused(ids: list[uuid.UUID], operator: Operator | None = None) -> str:
    with pytest.raises(lists.ApprovalListError) as caught:
        await _build(ids, operator)
    return caught.value.reason


async def _why(row: ApprovalRequest, operator: Operator | None = None) -> str:
    await _store(row)
    async with get_sessionmaker()() as session:
        _may, left_out = await lists.pending_of_change(session, operator or _admin(), _CHANGE)
    (out,) = left_out
    return out.why


async def test_the_list_is_oldest_first_and_groups_equal_steps() -> None:
    ids = await _store(
        _row(2, "destructive", effect={"blast_radius": {"object": {"kind": "vm"}}}),
        _row(1, "destructive", effect={"blast_radius": {"object": {"kind": "vm"}}}),
        _row(3, op_id="op.other"),
    )
    shown = await _build(ids)
    assert [row.id for row in shown.lines] == [ids[1], ids[0], ids[2]]
    assert [(g.op_id, g.count, g.removes) for g in shown.summary] == [
        ("op.same", 2, "vm"),
        ("op.other", 1, None),
    ]
    assert shown.destructive == 2


async def test_the_hash_is_stable_and_every_fact_of_a_step_changes_it() -> None:
    ids = await _store(_row(1, params_hash="a" * 64), _row(2))
    hashes = {(await _build(ids)).list_hash}
    assert (await _build(ids[::-1])).list_hash in hashes
    hashes.add((await _build(ids[:1])).list_hash)
    changes: list[dict[str, Any]] = [
        {"params_hash": "b" * 64},
        {"preview_hash": "b" * 64},
        {"target_hash": "b" * 64},
        {"proposed_effect": {"safety_level": "destructive"}},
    ]
    for change in changes:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, ids[0])
            assert row is not None
            for name, value in change.items():
                setattr(row, name, value)
        hashes.add((await _build(ids)).list_hash)
    assert len(hashes) == 2 + len(changes)


async def test_fifty_steps_fit_and_fifty_one_do_not() -> None:
    ids = await _store(*[_row(n) for n in range(51)])
    assert len((await _build(ids[:50])).lines) == 50
    assert await _refused(ids) == "list_too_long"


@pytest.mark.parametrize("value", ["0", "51", "-1", "many"])
def test_the_limit_cannot_be_raised_over_fifty(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("APPROVAL_BATCH_MAX_LINES", value)
    get_settings.cache_clear()
    with pytest.raises(ValueError):
        get_settings()


def test_the_limit_is_fifty_by_default() -> None:
    assert Settings.model_fields["approval_batch_max_lines"].default == 50


async def test_no_step_and_two_changes_are_no_list() -> None:
    ids = await _store(_row(1), _row(2, work_ref="gh:example/repo#8"), _row(3, work_ref=None))
    assert await _refused([]) == "list_empty"
    assert await _refused(ids[:2]) == "list_not_one_change"
    assert await _refused(ids[2:]) == "list_not_one_change"


async def test_a_step_of_another_tenant_reads_as_unknown() -> None:
    ids = await _store(_row(1), _row(2, tenant_id=_TENANT_B))
    with pytest.raises(ApprovalNotFoundError):
        await _build(ids)
    async with get_sessionmaker()() as session:
        may, left_out = await lists.pending_of_change(session, _admin(), _CHANGE)
    assert [row.id for row in may] == ids[:1]
    assert left_out == []


async def test_every_page_of_a_long_change_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lists, "_PAGE", 3)
    ids = await _store(*[_row(n) for n in range(7)])
    async with get_sessionmaker()() as session:
        may, _left_out = await lists.pending_of_change(session, _admin(), _CHANGE)
    assert [row.id for row in may] == ids


@pytest.mark.parametrize(
    ("values", "why"),
    [
        ({"expires_at": _BASE}, "deadline"),
        ({"rights_change": True}, "change of rights"),
        ({"effect": {"preview_unavailable": True}}, "preview failed"),
        ({"level": "destructive", "preview_hash": None}, "no stored preview"),
        ({"reveal_secret": True}, "only when the person who asked"),
        ({"op_id": "linux.script.run"}, "runs a script"),
    ],
    ids=["deadline", "rights", "preview-failed", "no-preview", "reveal", "script"],
)
async def test_a_step_that_needs_its_own_look_stays_out(values: dict[str, Any], why: str) -> None:
    if values.get("op_id"):
        values["op_id"] = min(lists.SCRIPT_OP_IDS)
    assert why in await _why(_row(1, values.pop("level", "dangerous"), **values))


async def test_a_step_the_person_may_not_approve_stays_out() -> None:
    row = _row(1)
    reader = _admin(tenant_role=TenantRole.READ_ONLY)
    assert await _why(row, reader)
    assert await _refused([row.id], reader) == "list_refused"


async def _touch(shown: lists.ApprovalList, *, on_phone: bool = False) -> lists.ListProof:
    async with get_sessionmaker()() as session, session.begin():
        challenge = await lists.start_list_touch(
            session, shown, operator=_admin(), channel="web", session_kind="browser"
        )
        return await lists.use_list_touch(
            session,
            challenge.id,
            operator=_admin(),
            nonce=challenge.binding_hash,
            on_phone=on_phone,
        )


async def test_the_use_checks_the_phone_rule_itself() -> None:
    shown = await _build(await _store(_row(1, "destructive")))
    with pytest.raises(lists.ApprovalListError) as caught:
        await _touch(shown)
    assert caught.value.reason == "list_phone_only"
    assert (await _touch(shown, on_phone=True)).list_hash == shown.list_hash


async def _replaced_list(times: int) -> tuple[list[uuid.UUID], uuid.UUID | None]:
    """The ids of a list that was replaced *times* times, and the one MEHO finds from the first."""
    shown = await _build(await _store(_row(1)))
    async with get_sessionmaker()() as session, session.begin():
        chain = [
            await lists.start_list_touch(
                session, shown, operator=_admin(), channel="web", session_kind="browser"
            )
            for _ in range(times + 1)
        ]
        ids = [challenge.id for challenge in chain]
        for before, after in pairwise(ids):
            await lists.end_list_touch(session, before, operator=_admin(), replaced_by=after)
    async with get_sessionmaker()() as session:
        found = await lists.current_list_touch(session, ids[0], operator=_admin())
    return ids, found.id if found is not None else None


async def test_a_replaced_list_is_followed_only_so_far() -> None:
    ids, found = await _replaced_list(lists._MAX_REPLACED)
    assert found == ids[-1]
    # Not an old list from the middle: that one would read as "ended".
    _ids, found = await _replaced_list(lists._MAX_REPLACED + 1)
    assert found is None


async def test_lists_that_replace_each_other_do_not_loop_for_ever() -> None:
    ids, _found = await _replaced_list(1)
    async with get_sessionmaker()() as session, session.begin():
        await lists.end_list_touch(session, ids[1], operator=_admin(), replaced_by=ids[0])
    async with get_sessionmaker()() as session:
        assert await lists.current_list_touch(session, ids[0], operator=_admin()) is None


def _challenge(**values: Any) -> ApprovalPresenceChallenge:
    now = datetime.now(UTC)
    fields = {"used_at": now, "expires_at": now + timedelta(minutes=1), **values}
    return ApprovalPresenceChallenge(id=uuid.uuid4(), **fields)


def _note(state: str, *, age: int = 0, step: int = 2) -> dict[str, Any]:
    at = datetime.now(UTC) - timedelta(seconds=age)
    return {"step": step, "state": state, "detail": None, "at": at.isoformat()}


@pytest.mark.parametrize(
    ("values", "state", "stopped_at"),
    [
        ({"used_at": None}, "waiting", None),
        ({"used_at": None, "expires_at": _BASE}, "ended", None),
        ({"list_progress": partial(_note, "running")}, "running", None),
        ({"list_progress": partial(_note, "running", age=300)}, "stopped", 2),
        ({"list_progress": partial(_note, "done", age=300)}, "done", None),
        ({"list_progress": partial(_note, "stopped", step=3)}, "stopped", 3),
        ({"list_progress": {}, "used_at": _BASE}, "stopped", 1),
    ],
)
def test_where_a_run_is(values: dict[str, Any], state: str, stopped_at: int | None) -> None:
    # The note gets its time now, not when the tests were collected.
    values = {k: v() if callable(v) else v for k, v in values.items()}
    run = lists.list_run(_challenge(**values))
    assert (run.state, run.stopped_at) == (state, stopped_at)


@pytest.mark.parametrize(
    ("return_to", "kind"),
    [
        ("/ui/approvals?app=1", "installed_app"),
        ("/ui/approvals?app=1&tab=pending", "installed_app"),
        ("/ui/approvals", "browser"),
        ("/ui/approvals?app=2", "browser"),
        ("/ui/approvals/lists/x?app=1", "browser"),
        ("https://elsewhere.example/ui/approvals?app=1", "browser"),
        ("//elsewhere.example/ui/approvals?app=1", "browser"),
        ("app:/ui/approvals?app=1", "browser"),
        ("//[", "browser"),
        ("", "browser"),
        (None, "browser"),
    ],
)
def test_the_kind_of_a_sign_in(return_to: str | None, kind: str) -> None:
    assert kind_of_sign_in(return_to) == kind


@pytest.mark.parametrize(
    ("kind", "agent", "yes"),
    [
        ("installed_app", "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0)", True),
        ("installed_app", "Mozilla/5.0 (Linux; Android 16; K) Chrome/143 Mobile Safari", True),
        ("installed_app", "Mozilla/5.0 (Linux; Android 16; Tab) Chrome/143 Safari", False),
        ("installed_app", "Mozilla/5.0 (Macintosh)", False),
        ("installed_app", None, False),
        ("browser", "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0)", False),
        ("", "Mozilla/5.0 (iPhone)", False),
    ],
)
def test_the_app_on_a_phone(kind: str, agent: str | None, yes: bool) -> None:
    assert on_phone(kind, agent) is yes
