# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Spool files written by a runner older than the 1,000-results limit.

An older runner could spool a batch with more results than MEHO now takes,
and could store an answer or an error with a secret value in it. After an
update the runner must still send those results, in order, and must not copy
a secret value from such a file into a log line or another file.
"""

from __future__ import annotations

import itertools
import json
import os
import traceback
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.runner.client import RunnerClient
from meho_backplane.runner.loop import RunnerState, run_one_tick
from meho_backplane.runner.result_clean import clean_result
from meho_backplane.runner.spool import (
    CommandStoreStateError,
    ExecutedCommandStore,
    ResultSpool,
)
from meho_backplane.runner.wire import (
    RESULTS_PER_BATCH_MAX,
    RunnerAssignment,
    RunnerPrincipal,
    RunnerResult,
    RunnerWorkItem,
)

#: A made-up secret; no log line may hold it.
_SECRET = "zq-made-up-4b81c0de92"


def _result(ref: str) -> dict[str, object]:
    return json.loads(
        RunnerResult(
            result_uid=uuid.uuid4().hex, check_ref=ref, op_id="net.tcp_check", status="ok"
        ).model_dump_json()
    )


def _raw(ref: str) -> dict[str, object]:
    """A result as an older runner stored it: the vendor answer and error as they came."""
    return _result(ref) | {
        "result": {"password": _SECRET, "rows": [{"api_key": _SECRET}], "count": 3},
        "error": f'body {{"password": "{_SECRET}"}} was refused',
    }


def _all_text(folder: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in folder.rglob("*.json*"))


def _disk_full_after(monkeypatch: pytest.MonkeyPatch, step: str, good: int) -> None:
    """Let *good* calls of *step* (``write`` or ``replace``) work, then fail each one."""
    calls = itertools.count()
    real_write, real_replace = Path.write_text, os.replace

    def full() -> None:
        if next(calls) >= good:
            raise OSError(28, "No space left on device")

    def write(self: Path, *args: Any, **kwargs: Any) -> int:
        full()
        return real_write(self, *args, **kwargs)

    def replace(src: Any, dst: Any) -> None:
        full()
        real_replace(src, dst)

    if step == "write":
        monkeypatch.setattr(Path, "write_text", write)
    else:
        monkeypatch.setattr(os, "replace", replace)


def _client(posted: list[list[str]]) -> RunnerClient:
    """A client whose MEHO takes every batch and has no new assignment."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/assignment"):
            return httpx.Response(304)
        refs = [entry["check_ref"] for entry in json.loads(request.content)["results"]]
        if refs:
            posted.append(refs)
        return httpx.Response(200, json={"accepted": len(refs), "duplicates": 0})

    return RunnerClient(
        central_url="https://central.example",
        runner_id="r1",
        token="tok",
        transport=httpx.MockTransport(handler),
    )


def _state(items: list[RunnerWorkItem]) -> RunnerState:
    return RunnerState(
        summary_sent=True,
        assignment=RunnerAssignment(assignment_version="v1", items=items),
        assignment_version="v1",
    )


def _old_file(folder: Path, name: str, refs: list[str]) -> Path:
    """Write a spool file the way an older runner did: any number of results."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}-{uuid.uuid4().hex}.json"
    path.write_text(
        json.dumps({"runner_id": "r1", "results": [_result(ref) for ref in refs]}),
        encoding="utf-8",
    )
    return path


def _log_text(logs: list[dict[str, object]]) -> str:
    return json.dumps(logs, default=str)


def test_an_old_long_file_is_split_into_batches_in_order(tmp_path: Path) -> None:
    count = 2 * RESULTS_PER_BATCH_MAX + 1
    old = _old_file(tmp_path, "0000000000001-000000", [f"c{n}" for n in range(count)])
    _old_file(tmp_path, "0000000000002-000000", ["newer"])
    spool = ResultSpool(tmp_path, max_files=100)

    loaded = spool.load_oldest_first()

    assert [len(batch.results) for _path, batch in loaded] == [
        RESULTS_PER_BATCH_MAX,
        RESULTS_PER_BATCH_MAX,
        1,
        1,
    ]
    refs = [r.check_ref for _path, batch in loaded for r in batch.results]
    assert refs == [f"c{n}" for n in range(count)] + ["newer"]
    assert not old.exists()
    assert all(batch.runner_id == "r1" for _path, batch in loaded)


@pytest.mark.parametrize("count", [0, 1, RESULTS_PER_BATCH_MAX])
def test_a_file_within_the_limit_is_left_as_it_is(tmp_path: Path, count: int) -> None:
    old = _old_file(tmp_path, "0000000000001-000000", [f"c{n}" for n in range(count)])
    spool = ResultSpool(tmp_path, max_files=100)

    loaded = spool.load_oldest_first()

    assert [(path, len(batch.results)) for path, batch in loaded] == [(old, count)]


@pytest.mark.parametrize("body", ["{not json", '{"results": "x"}', "[]", ""])
def test_a_broken_file_is_not_split_and_is_skipped(tmp_path: Path, body: str) -> None:
    folder = tmp_path / "spool"
    folder.mkdir()
    path = folder / "0000000000001-000000-a.json"
    path.write_text(body, encoding="utf-8")
    spool = ResultSpool(folder, max_files=100)

    assert spool.load_oldest_first() == []
    assert [p.name for p in folder.iterdir()] == [path.name]


@pytest.mark.parametrize("step", ["write", "replace"])
@pytest.mark.parametrize("good", [0, 1, 2])
def test_a_split_that_fails_part_way_leaves_only_the_old_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, good: int
) -> None:
    """The disk fills up after *good* of 3 parts: no part and no newer file goes out."""
    before = _old_file(tmp_path, "0000000000001-000000", ["oldest"])
    old = _old_file(tmp_path, "0000000000002-000000", ["c"] * (2 * RESULTS_PER_BATCH_MAX + 1))
    newer = _old_file(tmp_path, "0000000000003-000000", ["newer"])
    content = old.read_bytes()
    spool = ResultSpool(tmp_path, max_files=100)

    with monkeypatch.context() as patched, capture_logs() as logs:
        _disk_full_after(patched, step, good)
        loaded = spool.load_oldest_first()

    assert [path for path, _batch in loaded] == [before]
    assert spool.held_back is True
    assert sorted(tmp_path.glob("*.json*")) == [before, old, newer]
    assert old.read_bytes() == content
    failed = [entry for entry in logs if entry["event"] == "runner_spool_split_failed"]
    assert [entry["error"] for entry in failed] == ["OSError"]

    # With room on the disk again, everything goes out in order.
    sizes = [len(batch.results) for _path, batch in spool.load_oldest_first()]
    assert sizes == [1, RESULTS_PER_BATCH_MAX, RESULTS_PER_BATCH_MAX, 1, 1]
    assert spool.held_back is False


async def test_new_results_wait_behind_a_file_that_could_not_be_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEHO keeps the newest reading, so a new result sent first would drop the old ones."""
    count = RESULTS_PER_BATCH_MAX + 1
    _old_file(tmp_path, "0000000000001-000000", [f"c{n}" for n in range(count)])
    item = RunnerWorkItem(
        check_ref="new",
        op_id="net.tcp_check",
        product="net",
        handler_ref="outside.module.fn",  # refused by the runner, so nothing is called
        safety_level="safe",
        principal=RunnerPrincipal(
            sub="s", tenant_id=uuid.uuid4(), tenant_role=TenantRole.READ_ONLY
        ),
    )
    posted: list[list[str]] = []
    spool = ResultSpool(tmp_path, max_files=100)
    state = _state([item])

    def cannot_split(_path: Path, _stored: object) -> None:
        raise OSError(28, "No space left on device")

    async with _client(posted) as client:
        with monkeypatch.context() as patched:
            patched.setattr(spool, "_split", cannot_split)
            await run_one_tick(client=client, spool=spool, state=state, runner_id="r1")
        assert posted == []

        await run_one_tick(client=client, spool=spool, state=state, runner_id="r1")

    # The old results first, then the waiting new one, then the one of this tick.
    assert [len(refs) for refs in posted] == [RESULTS_PER_BATCH_MAX, 1, 1, 1]
    sent = [ref for refs in posted for ref in refs]
    assert sent == [f"c{n}" for n in range(count)] + ["new", "new"]


def test_a_crash_between_the_parts_loses_nothing(tmp_path: Path) -> None:
    """One part is in place and the old file is still there: every result still goes out."""
    count = RESULTS_PER_BATCH_MAX + 2
    old = _old_file(tmp_path, "0000000000001-000000", [f"c{n}" for n in range(count)])
    data = json.loads(old.read_text(encoding="utf-8"))
    part = old.with_name(f"{old.stem}-0000.json")
    part.write_text(
        json.dumps(data | {"results": data["results"][:RESULTS_PER_BATCH_MAX]}), encoding="utf-8"
    )
    _old_file(tmp_path, "0000000000002-000000", ["newer"])

    loaded = ResultSpool(tmp_path, max_files=100).load_oldest_first()

    refs = [r.check_ref for _path, batch in loaded for r in batch.results]
    # The first part goes out twice; MEHO saves a result once.
    assert refs == [f"c{n}" for n in range(RESULTS_PER_BATCH_MAX)] + [
        f"c{n}" for n in range(count)
    ] + ["newer"]
    assert not old.exists()


async def test_a_tick_sends_every_result_of_an_old_long_file_in_order(
    tmp_path: Path,
) -> None:
    count = RESULTS_PER_BATCH_MAX + 5
    _old_file(tmp_path, "0000000000001-000000", [f"c{n}" for n in range(count)])
    posted: list[list[str]] = []
    spool = ResultSpool(tmp_path, max_files=100)

    async with _client(posted) as client:
        await run_one_tick(client=client, spool=spool, state=_state([]), runner_id="r1")

    assert [len(refs) for refs in posted] == [RESULTS_PER_BATCH_MAX, 5]
    assert [ref for refs in posted for ref in refs] == [f"c{n}" for n in range(count)]
    assert spool.load_oldest_first() == []


def test_a_split_cleans_the_results_an_older_runner_stored(tmp_path: Path) -> None:
    raw = [_raw(f"c{n}") for n in range(RESULTS_PER_BATCH_MAX + 1)]
    (tmp_path / "0000000000001-000000-a.json").write_text(
        json.dumps({"runner_id": "r1", "results": raw}), encoding="utf-8"
    )
    spool = ResultSpool(tmp_path, max_files=100)

    loaded = spool.load_oldest_first()

    assert len(loaded) == 2
    assert _SECRET not in _all_text(tmp_path)
    for _path, batch in loaded:
        for result in batch.results:
            assert isinstance(result.result, dict) and result.result["count"] == 3
            assert result.error is not None and "was refused" in result.error
            assert _SECRET not in result.model_dump_json()
            # Cleaning a clean result changes nothing.
            assert clean_result(result, connector_id=None, tenant=None) == result


def test_setting_aside_an_old_batch_cleans_it(tmp_path: Path) -> None:
    (tmp_path / "0000000000001-000000-a.json").write_text(
        json.dumps({"runner_id": "r1", "results": [_raw("c1")]}), encoding="utf-8"
    )
    spool = ResultSpool(tmp_path, max_files=100)
    ((path, batch),) = spool.load_oldest_first()

    spool.set_aside(path, batch, status=422, code="validation_error")

    assert [n.check_ref for _name, notices in spool.waiting_notices() for n in notices] == ["c1"]
    assert '"count": 3' in _all_text(tmp_path)
    assert _SECRET not in _all_text(tmp_path)


def test_marking_an_old_set_aside_file_cleans_it(tmp_path: Path) -> None:
    folder = tmp_path / "set-aside"
    folder.mkdir()
    name = "0000000000001-000000-a.json"
    record = {
        "status": 422,
        "code": "validation_error",
        "set_aside_at": "2026-12-01T00:00:00+00:00",
        "notice_done": False,
        "batch": {"runner_id": "r1", "results": [_raw("c1")]},
    }
    (folder / name).write_text(json.dumps(record), encoding="utf-8")
    spool = ResultSpool(tmp_path, max_files=100)

    spool.mark_notices_done([name])

    marked = json.loads((folder / name).read_text(encoding="utf-8"))
    assert marked["notice_done"] is True
    assert marked["batch"]["results"][0]["result"]["count"] == 3
    assert {k: marked[k] for k in ("status", "code", "set_aside_at")} == {
        k: record[k] for k in ("status", "code", "set_aside_at")
    }
    assert _SECRET not in _all_text(tmp_path)
    assert spool.waiting_notices() == []


def test_an_unreadable_spool_file_logs_no_secret_value(tmp_path: Path) -> None:
    # An older runner stored a raw vendor answer of a shape the batch does
    # not take (text), so the error message of the check would quote it.
    bad = _result("c1") | {"result": f"login failed: password={_SECRET}"}
    (tmp_path / "0000000000001-000000-a.json").write_text(
        json.dumps({"runner_id": "r1", "results": [bad]}), encoding="utf-8"
    )
    spool = ResultSpool(tmp_path, max_files=100)

    with capture_logs() as logs:
        assert spool.load_oldest_first() == []

    assert [entry["event"] for entry in logs] == ["runner_spool_unreadable"]
    assert logs[0]["error"] == "ValidationError"
    assert _SECRET not in _log_text(logs)


def test_an_unreadable_stored_command_result_is_an_error_without_the_secret_value(
    tmp_path: Path,
) -> None:
    store = ExecutedCommandStore(tmp_path)
    command_id = str(uuid.uuid4())
    bad = _result("c1") | {"result": f"token {_SECRET}"}
    (tmp_path / f"{command_id}.json").write_text(json.dumps(bad), encoding="utf-8")

    with pytest.raises(CommandStoreStateError, match="ValidationError") as caught:
        store.load_result(command_id)

    # The runner loop logs the whole traceback of an error it does not expect.
    assert _SECRET not in "".join(traceback.format_exception(caught.value))


def test_an_old_long_set_aside_file_still_gives_every_notice(tmp_path: Path) -> None:
    count = RESULTS_PER_BATCH_MAX + 1
    set_aside = tmp_path / "set-aside"
    set_aside.mkdir()
    batch = {"runner_id": "r1", "results": [_result(f"c{n}") for n in range(count)]}
    record = {
        "status": 422,
        "code": "validation_error",
        "set_aside_at": "2026-12-01T00:00:00+00:00",
        "notice_done": False,
        "batch": batch,
    }
    (set_aside / "0000000000001-000000-a.json").write_text(json.dumps(record), encoding="utf-8")
    spool = ResultSpool(tmp_path, max_files=100)

    waiting = spool.waiting_notices()

    assert len(waiting) == 1
    name, notices = waiting[0]
    assert name == "0000000000001-000000-a.json"
    assert [n.check_ref for n in notices] == [f"c{n}" for n in range(count)]
    assert {n.status for n in notices} == {422}
