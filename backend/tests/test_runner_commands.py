# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The runner's command worker when a call fails, or the runner stops half-way.

MEHO is a stand-in here (:class:`httpx.MockTransport`), so each test can make
it answer as it likes. ``test_runner_commands_end_to_end`` runs the real one.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from structlog.testing import capture_logs

from meho_backplane.runner import commands as commands_module
from meho_backplane.runner import loop as loop_module
from meho_backplane.runner.client import RunnerClient, RunnerClientError
from meho_backplane.runner.commands import (
    ALREADY_REPORTED,
    INTERRUPTED,
    CommandWorker,
    open_command_worker,
)
from meho_backplane.runner.effect_audit import (
    EFFECT_RECORDS_PER_REPORT_MAX,
    EffectAuditChain,
    EffectAuditRecord,
    EffectPhase,
)
from meho_backplane.runner.settings import RunnerSettings
from meho_backplane.runner.spool import ExecutedCommandStore
from meho_backplane.runner.wire import COMMAND_ANSWER_MAX_BYTES, GatewayResultBody, RunnerResult
from meho_backplane.runner.work_item_signing import (
    TARGETLESS_SCOPE,
    SignedWorkItem,
    params_digest,
    sign_remote_write_item,
)
from meho_backplane.settings import get_settings

_RUNNER = "site-one.a"
_TENANT = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_HANDLER = "meho_backplane.connectors.net.ops.net_tcp_check"


@pytest.fixture(autouse=True)
def _short_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in MEHO answers an empty queue at once; do not wait a second after it."""
    monkeypatch.setattr(commands_module, "_EMPTY_POLL_PAUSE_SECONDS", 0.1)


def _ack(report: dict[str, Any], status_code: int = 200) -> httpx.Response:
    """MEHO's answer to a report it took."""
    return httpx.Response(
        status_code,
        json={
            "command_id": report["command_id"],
            "status": report["outcome"],
            "completed_at": "2026-01-01T00:00:00+00:00",
        },
    )


def _effects_ack(seqs: list[int]) -> httpx.Response:
    """MEHO's answer to effect records it took without a report."""
    return httpx.Response(200, json={"last_seq": seqs[-1]})


class _Central:
    """A stand-in MEHO: a queue of commands, and the answer to each report."""

    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []
        self.reports: list[dict[str, Any]] = []
        self.polls = 0
        self.paths: set[str] = set()
        self.report_answer: Callable[[dict[str, Any]], httpx.Response] = _ack
        #: The numbers of the effect records of each call without a report.
        self.effects: list[list[int]] = []
        self.effects_answer: Callable[[list[int]], httpx.Response] = _effects_ack

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.add(request.url.raw_path.decode().partition("?")[0])
        if request.method == "GET":
            self.polls += 1
            if self.queue:
                return httpx.Response(200, json=self.queue.pop(0))
            return httpx.Response(204)
        if request.url.path.endswith("/effects"):
            body = json.loads(request.content)
            self.effects.append([record["seq"] for record in body["effect_records"]])
            return self.effects_answer(self.effects[-1])
        self.reports.append(json.loads(request.content))
        return self.report_answer(self.reports[-1])


def _worker(central: Callable[[httpx.Request], httpx.Response], folder: Path) -> CommandWorker:
    """A runner process that starts on *folder*."""
    client = RunnerClient(
        central_url="https://meho.test",
        runner_id=_RUNNER,
        token="tok",
        transport=httpx.MockTransport(central),
    )
    return CommandWorker(
        client=client, store=_store(folder), chain=_chain(folder), runner_id=_RUNNER
    )


def _store(folder: Path) -> ExecutedCommandStore:
    return ExecutedCommandStore(folder / "commands")


def _chain(folder: Path) -> EffectAuditChain:
    return EffectAuditChain(folder / "effect-chain", runner_id=_RUNNER)


async def _serve(worker: CommandWorker, seconds: float = 1.5) -> None:
    # The runner asks for a command only while a full second is left. So it has
    # half a second to send what waits, also on a busy machine.
    await worker.serve_until(asyncio.get_running_loop().time() + seconds)


def _finished(folder: Path, answer: dict[str, Any] | None = None, status: str = "ok") -> str:
    """A command that ran, whose result MEHO does not have yet. Returns its id."""
    command_id = str(uuid.uuid4())
    store = _store(folder)
    assert store.record(command_id)
    store.store_result(
        command_id,
        RunnerResult(
            result_uid=uuid.uuid4().hex,
            check_ref=f"command:{command_id}",
            op_id="demo.op",
            status=status,
            result=answer if answer is not None else {"done": True},
        ),
    )
    return command_id


def _effects(folder: Path, command_id: str) -> None:
    fields: dict[str, Any] = {
        "command_id": command_id,
        "op_id": "demo.op",
        "params_hash": "0" * 64,
        "signature": "sig",
        "target_scope": "",
    }
    _chain(folder).record_intent(**fields)
    _chain(folder).record_outcome(**fields, outcome="ok")


def _one_record() -> EffectAuditRecord:
    return EffectAuditRecord(
        runner_id=_RUNNER,
        seq=0,
        phase=EffectPhase.INTENT,
        command_id=str(uuid.uuid4()),
        op_id="demo.op",
        params_hash="0" * 64,
        target_scope="",
        recorded_at="2026-01-01T00:00:00+00:00",
        prev_hash="0" * 64,
        record_hash="1" * 64,
    )


def _signed_read(signer: Ed25519PrivateKey, port: int) -> dict[str, Any]:
    """A signed one-off read, as MEHO delivers it."""
    command_id = uuid.uuid4()
    params = {"host": "127.0.0.1", "port": port}
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    signature = sign_remote_write_item(
        signer,
        SignedWorkItem(
            op_id="net.tcp_check",
            params_hash=params_digest(params),
            safety_level="safe",
            handler_ref=_HANDLER,
            target_scope=TARGETLESS_SCOPE,
            target_connection=TARGETLESS_SCOPE,
            principal_tenant_id=str(_TENANT),
            principal_sub="asker",
            principal_role="operator",
            principal_kind="user",
            command_id=str(command_id),
            runner_id=_RUNNER,
            expires_at=expires_at,
        ),
    )
    return {
        "id": str(command_id),
        "op_id": "net.tcp_check",
        "params": params,
        "target_descriptor": None,
        "signature": signature,
        "expires_at": expires_at.isoformat(),
        "safety_level": "safe",
        "dispatch": {
            "product": "net",
            "version": "1.x",
            "impl_id": "net-probe",
            "handler_ref": _HANDLER,
            "principal": {
                "sub": "asker",
                "tenant_id": str(_TENANT),
                "tenant_role": "operator",
                "principal_kind": "user",
            },
        },
    }


async def test_a_runner_without_the_central_settings_checks_and_runs_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner has no database and no Keycloak address; the signature check needs neither."""
    signer = Ed25519PrivateKey.generate()
    public = base64.b64encode(signer.public_key().public_bytes_raw()).decode()
    for name in ("KEYCLOAK_ISSUER_URL", "KEYCLOAK_AUDIENCE", "DATABASE_URL", "VAULT_ADDR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SATELLITE_WRITE_VERIFY_KEY", public)
    monkeypatch.setenv("MEHO_NETDIAG_PROBE_ALLOWLIST", "127.0.0.1")
    get_settings.cache_clear()
    with pytest.raises(KeyError):
        get_settings()
    central = _Central()
    server = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
    try:
        central.queue.append(_signed_read(signer, server.sockets[0].getsockname()[1]))
        worker = _worker(central, tmp_path)
        await _serve(worker)
        await worker.report_waiting()
    finally:
        server.close()
        await server.wait_closed()
        get_settings.cache_clear()

    (report,) = central.reports
    assert report["outcome"] == "succeeded", report["error"]
    assert report["result"]["connected"] is True
    assert report["effect_records"] == []  # a read changes nothing
    assert central.paths == {
        "/api/v1/gateway/site-one.a/next",
        "/api/v1/gateway/site-one.a/result",
    }


async def test_a_runner_that_stopped_during_a_command_reports_it_and_does_not_run_it(
    tmp_path: Path,
) -> None:
    command_id = str(uuid.uuid4())
    assert _store(tmp_path).record(command_id)  # the last thing the old process did
    central = _Central()

    await _serve(_worker(central, tmp_path))

    (report,) = central.reports
    assert report["command_id"] == command_id
    assert (report["outcome"], report["error"]) == ("failed", INTERRUPTED)


@pytest.mark.parametrize(
    "answer",
    [
        lambda _report: httpx.Response(503),
        lambda _report: httpx.Response(404, text="<html>no route</html>"),
        lambda _report: httpx.Response(404, json={"detail": "gateway_command_not_found"}),
        lambda _report: httpx.Response(422, json={"detail": [{"type": "extra_forbidden"}]}),
        lambda _report: httpx.Response(409, json=["not", "an", "object"]),
        lambda _report: httpx.Response(401, json={"detail": "expired"}),
        # A 200 that is not MEHO's answer to this report.
        lambda _report: httpx.Response(200, text="<html>sign in</html>"),
        lambda _report: httpx.Response(200),
        lambda _report: httpx.Response(200, json={}),
        lambda _report: httpx.Response(200, json=None),
        lambda _report: httpx.Response(200, json=[]),
        lambda report: _ack({**report, "command_id": str(uuid.uuid4())}),
        lambda report: _ack({**report, "command_id": None}),
        # The right answer with another status.
        lambda report: _ack(report, 201),
        lambda report: _ack(report, 202),
        lambda _report: httpx.Response(204),
        # A known code with a status MEHO does not send it with.
        lambda _report: httpx.Response(200, json={"detail": "gateway_command_already_consumed"}),
        lambda _report: httpx.Response(404, json={"detail": "gateway_command_already_consumed"}),
        lambda _report: httpx.Response(409, json={"detail": "gateway_command_not_found"}),
        lambda _report: httpx.Response(502, json={"detail": "gateway_command_not_found"}),
        lambda _report: httpx.Response(400, json={"detail": "effect_chain_tamper: seq 4"}),
    ],
)
async def test_no_new_command_while_a_result_waits_and_the_result_is_sent_again(
    tmp_path: Path, answer: Callable[[dict[str, Any]], httpx.Response]
) -> None:
    command_id = _finished(tmp_path)
    _effects(tmp_path, command_id)
    central = _Central()
    central.report_answer = answer
    worker = _worker(central, tmp_path)

    await _serve(worker)
    assert central.polls == 0
    assert _store(tmp_path).unreported() == [command_id]
    assert len(_chain(tmp_path).unforwarded()) == 2

    central.report_answer = _ack
    await _serve(worker)
    assert central.polls > 0
    assert [r["command_id"] for r in central.reports] == [command_id, command_id]
    assert [r["seq"] for r in central.reports[-1]["effect_records"]] == [0, 1]
    assert _store(tmp_path).unreported() == [] and _chain(tmp_path).unforwarded() == []


async def test_a_lost_answer_counts_as_reported_when_meho_already_has_the_result(
    tmp_path: Path,
) -> None:
    _effects(tmp_path, _finished(tmp_path))
    central = _Central()
    central.report_answer = lambda _report: httpx.Response(
        409, json={"detail": "gateway_command_already_consumed"}
    )

    assert await _worker(central, tmp_path).report_waiting()

    assert _store(tmp_path).unreported() == [] and _chain(tmp_path).unforwarded() == []


async def test_a_broken_effect_chain_stops_the_commands_until_a_restart(tmp_path: Path) -> None:
    command_id = _finished(tmp_path)
    _effects(tmp_path, command_id)
    central = _Central()
    central.report_answer = lambda _report: httpx.Response(
        409, json={"detail": "effect_chain_tamper: expected seq 4"}
    )
    worker = _worker(central, tmp_path)

    await _serve(worker)
    await _serve(worker)

    assert len(central.reports) == 1 and central.polls == 0
    assert _store(tmp_path).unreported() == [command_id]
    await _serve(_worker(central, tmp_path))
    assert len(central.reports) == 2


async def test_a_command_meho_does_not_know_keeps_its_result_until_a_person_closes_it(
    tmp_path: Path,
) -> None:
    command_id = _finished(tmp_path)
    _effects(tmp_path, command_id)
    central = _Central()
    central.report_answer = lambda _report: httpx.Response(
        404, json={"detail": "gateway_command_not_found"}
    )

    with capture_logs() as logs:
        await _serve(_worker(central, tmp_path))
    await _serve(_worker(central, tmp_path))  # also after a restart

    assert central.polls == 0 and len(central.reports) == 2
    assert _store(tmp_path).unreported() == [command_id]
    assert _store(tmp_path).load_result(command_id) is not None
    assert len(_chain(tmp_path).unforwarded()) == 2
    (entry,) = logs
    assert entry["command_id"] == command_id and "gateway_command_not_found" in entry["error"]

    # The way out that docs/codebase/satellite-runner.md describes.
    (tmp_path / "commands" / f"{command_id}.reported").touch()
    await _serve(_worker(central, tmp_path))
    assert central.effects == [[0, 1]] and central.polls > 0


async def test_an_answer_over_the_size_cap_is_left_out_and_the_outcome_stays(
    tmp_path: Path,
) -> None:
    _finished(tmp_path, {"text": "x" * COMMAND_ANSWER_MAX_BYTES})
    central = _Central()

    await _worker(central, tmp_path).report_waiting()

    (report,) = central.reports
    assert (report["outcome"], report["result"]) == ("succeeded", None)
    assert report["error"].startswith("answer too large")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(200, json={}),
        httpx.Response(200, json=None),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"id": "no-uuid", "op_id": 3, "params": []}),
    ],
)
async def test_a_failed_or_unreadable_poll_is_an_error_and_not_an_empty_queue(
    tmp_path: Path, answer: httpx.Response
) -> None:
    worker = _worker(lambda _request: answer, tmp_path)

    with pytest.raises(RunnerClientError):
        await worker._client.fetch_next_command(1)
    with capture_logs() as logs:
        await _serve(worker)

    assert [entry["event"] for entry in logs] == ["runner_command_fetch_failed"]
    assert _store(tmp_path).unreported() == []


def _settings(folder: Path) -> RunnerSettings:
    return RunnerSettings(
        central_url="https://meho.test",
        runner_id=_RUNNER,
        key_dir=str(folder),
        tick_interval_seconds=1.0,
        spool_dir=str(folder),
        spool_max_files=1,
    )


@pytest.mark.parametrize(("key", "takes"), [(None, False), ("  ", False), ("a-key", True)])
async def test_a_runner_takes_commands_only_with_a_key_to_check_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str | None, takes: bool
) -> None:
    monkeypatch.delenv("SATELLITE_WRITE_VERIFY_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("SATELLITE_WRITE_VERIFY_KEY", key)
    async with RunnerClient(central_url="https://meho.test", runner_id="r", token="t") as client:
        assert (open_command_worker(_settings(tmp_path), client) is not None) is takes


async def test_a_failure_of_the_command_work_never_stops_the_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(_Central(), tmp_path)

    async def broken(_deadline: float) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(worker, "serve_until", broken)
    started = time.monotonic()
    with capture_logs() as logs:
        await loop_module._wait_for_next_tick(worker, 0.2)

    assert time.monotonic() - started >= 0.19  # it still waits for the next tick
    assert [entry["event"] for entry in logs] == ["runner_commands_failed"]


async def test_empty_answers_without_a_wait_do_not_make_the_runner_ask_nonstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commands_module, "_EMPTY_POLL_PAUSE_SECONDS", 0.5)
    central = _Central()

    await _serve(_worker(central, tmp_path), seconds=1.8)

    assert 1 <= central.polls <= 3


def test_a_reported_command_stays_recorded_for_a_day_and_keeps_no_answer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old, recent = _finished(tmp_path), _finished(tmp_path)
    store.mark_reported(old)
    assert store.has(old) and not store.record(old) and store.load_result(old) is None

    two_days_ago = time.time() - 2 * 24 * 60 * 60
    os.utime(tmp_path / "commands" / f"{old}.reported", (two_days_ago, two_days_ago))
    store.mark_reported(recent)

    assert not store.has(old) and store.has(recent)


@pytest.mark.parametrize(
    "name",
    [
        *("", ".", "..", "a/b", "a\\b", "a?b", "a#b", "a b"),
        *("a%2fb", "a%2Fb", "%2e%2e", "%2E%2e", "a\r\nb", "a\n", "a\x7fb"),
    ],
)
async def test_a_runner_name_that_could_change_the_address_sends_nothing(name: str) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(204)

    async with RunnerClient(
        central_url="https://meho.test",
        runner_id=name,
        token="tok",
        transport=httpx.MockTransport(answer),
    ) as client:
        with pytest.raises(RunnerClientError, match="runner name"):
            await client.fetch_next_command(1)
        with pytest.raises(RunnerClientError, match="runner name"):
            await client.post_command_result(
                GatewayResultBody(command_id=uuid.uuid4(), outcome="succeeded")
            )
        with pytest.raises(RunnerClientError, match="runner name"):
            await client.post_effect_records([_one_record()])

    assert sent == []


def _break_last_record(chain: Path) -> None:
    (chain / "000000000001.json").write_text('{"runner_id": "cut o', encoding="utf-8")


def _break_all_records(chain: Path) -> None:
    for name in ("000000000000.json", "000000000001.json"):
        (chain / name).write_bytes(b"\xff\xfe\x00")


def _record_without_access(chain: Path) -> None:
    (chain / "000000000001.json").unlink()
    (chain / "000000000001.json").mkdir()  # reading it fails for every user, also root


def _break_head(chain: Path) -> None:
    (chain / "head.json").write_text("{}", encoding="utf-8")


def _break_folder(chain: Path) -> None:
    shutil.rmtree(chain)
    chain.write_text("not a folder", encoding="utf-8")


_BREAKS = [
    _break_last_record,
    _break_all_records,
    _record_without_access,
    _break_head,
    _break_folder,
]


@pytest.mark.parametrize("break_chain", _BREAKS)
async def test_no_report_and_no_new_command_while_the_effect_records_cannot_be_read(
    tmp_path: Path, break_chain: Callable[[Path], None]
) -> None:
    command_id = _finished(tmp_path)
    _effects(tmp_path, command_id)
    chain = tmp_path / "effect-chain"
    shutil.copytree(chain, tmp_path / "good-copy")
    break_chain(chain)
    central = _Central()
    worker = _worker(central, tmp_path)

    with capture_logs() as logs:
        await _serve(worker)

    assert [entry["event"] for entry in logs] == ["runner_effect_chain_unreadable"]
    assert central.reports == [] and central.polls == 0
    assert _store(tmp_path).unreported() == [command_id]

    # Readable again: the result and all its records go out.
    if chain.is_dir():
        shutil.rmtree(chain)
    else:
        chain.unlink()
    shutil.copytree(tmp_path / "good-copy", chain)
    assert await worker.report_waiting()
    (report,) = central.reports
    assert [r["seq"] for r in report["effect_records"]] == [0, 1]


@pytest.mark.parametrize("break_chain", _BREAKS)
async def test_no_new_command_with_unreadable_effect_records_and_no_waiting_result(
    tmp_path: Path, break_chain: Callable[[Path], None]
) -> None:
    _effects(tmp_path, str(uuid.uuid4()))
    break_chain(tmp_path / "effect-chain")
    central = _Central()

    await _serve(_worker(central, tmp_path))

    assert central.polls == 0


def _stop_at(monkeypatch: pytest.MonkeyPatch, owner: type, method: str) -> None:
    """The runner process ends when it calls *method*."""

    def stop(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(owner, method, stop)


def _consumed(_report: dict[str, Any]) -> httpx.Response:
    return httpx.Response(409, json={"detail": "gateway_command_already_consumed"})


async def test_more_effect_records_than_one_report_may_carry_go_out_before_the_next_command(
    tmp_path: Path,
) -> None:
    first = _finished(tmp_path)
    for _ in range(EFFECT_RECORDS_PER_REPORT_MAX // 2 + 1):
        _effects(tmp_path, first)
    central = _Central()
    central.effects_answer = lambda _seqs: httpx.Response(503)
    worker = _worker(central, tmp_path)
    limit = EFFECT_RECORDS_PER_REPORT_MAX

    await _serve(worker)
    assert central.polls == 0 and _store(tmp_path).unreported() == []
    assert [r.seq for r in _chain(tmp_path).unforwarded()] == [limit, limit + 1]

    central.effects_answer = _effects_ack
    await _serve(worker)
    assert central.polls > 0 and _chain(tmp_path).unforwarded() == []
    (report,) = central.reports
    assert [r["seq"] for r in report["effect_records"]] == list(range(limit))
    assert central.effects == [[limit, limit + 1]] * 2


@pytest.mark.parametrize(
    ("owner", "method", "left"),
    [
        (EffectAuditChain, "mark_forwarded", [0, 1, 2, 3, 4, 5]),
        (ExecutedCommandStore, "mark_reported", [4, 5]),
    ],
)
async def test_a_stop_after_the_report_deletes_only_the_records_meho_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: type, method: str, left: list[int]
) -> None:
    monkeypatch.setattr(commands_module, "EFFECT_RECORDS_PER_REPORT_MAX", 4)
    command_id = _finished(tmp_path)
    for _ in range(3):
        _effects(tmp_path, command_id)
    central = _Central()
    with monkeypatch.context() as stopped:
        _stop_at(stopped, owner, method)
        with pytest.raises(KeyboardInterrupt):
            await _worker(central, tmp_path).report_waiting()
    assert [r.seq for r in _chain(tmp_path).unforwarded()] == left

    central.report_answer = _consumed  # MEHO took the first try
    assert await _worker(central, tmp_path).report_waiting()

    # Records 4 and 5 were in no try of the report, so they go out on their own.
    assert all(r["seq"] < 4 for report in central.reports for r in report["effect_records"])
    assert central.effects == [[4, 5]]
    assert _store(tmp_path).unreported() == [] and _chain(tmp_path).unforwarded() == []


async def test_records_written_after_the_first_try_are_not_added_to_the_next_try(
    tmp_path: Path,
) -> None:
    command_id = _finished(tmp_path)
    central = _Central()
    central.report_answer = lambda _report: httpx.Response(503)
    assert not await _worker(central, tmp_path).report_waiting()
    _effects(tmp_path, command_id)

    central.report_answer = _consumed
    assert await _worker(central, tmp_path).report_waiting()

    assert [r["effect_records"] for r in central.reports] == [[], []]
    assert central.effects == [[0, 1]]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, json={"detail": "Not Found"}),  # a MEHO without this route
        httpx.Response(409, json={"detail": "gateway_command_already_consumed"}),
        httpx.Response(200, text="<html>sign in</html>"),
        httpx.Response(200, json={}),
        httpx.Response(200, json=None),
        httpx.Response(200, json={"last_seq": None}),
        httpx.Response(200, json={"last_seq": 0}),
        httpx.Response(200, json={"last_seq": 2}),
        httpx.Response(202, json={"last_seq": 1}),
        httpx.Response(204),
    ],
)
async def test_effect_records_stay_until_meho_names_the_last_one(
    tmp_path: Path, answer: httpx.Response
) -> None:
    _effects(tmp_path, str(uuid.uuid4()))
    central = _Central()
    central.effects_answer = lambda _seqs: answer
    worker = _worker(central, tmp_path)

    await _serve(worker)

    assert central.polls == 0 and len(_chain(tmp_path).unforwarded()) == 2
    central.effects_answer = _effects_ack
    assert await worker.report_waiting()
    assert central.effects == [[0, 1], [0, 1]] and _chain(tmp_path).unforwarded() == []


async def test_effect_records_that_do_not_fit_the_chain_stop_the_commands(tmp_path: Path) -> None:
    _effects(tmp_path, str(uuid.uuid4()))
    central = _Central()
    central.effects_answer = lambda _seqs: httpx.Response(
        409, json={"detail": "effect_chain_tamper: expected seq 4"}
    )
    worker = _worker(central, tmp_path)

    await _serve(worker)
    await _serve(worker)

    assert len(central.effects) == 1 and central.polls == 0
    assert len(_chain(tmp_path).unforwarded()) == 2


def _refuse_listing(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.listdir

    def listdir(path: Any) -> list[str]:
        if Path(path) == folder:
            raise PermissionError(13, "no access")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)


def _refuse_by_mode(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    folder.chmod(0)


def _no_folder(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.rmtree(folder)
    folder.write_text("not a folder", encoding="utf-8")


def _broken_record_number(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (result,) = folder.glob("*.json")
    result.with_suffix(".records").write_text("", encoding="utf-8")


@pytest.mark.parametrize(
    "break_store", [_refuse_listing, _refuse_by_mode, _no_folder, _broken_record_number]
)
async def test_no_report_and_no_new_command_while_the_command_files_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    break_store: Callable[[Path, pytest.MonkeyPatch], None],
) -> None:
    _effects(tmp_path, _finished(tmp_path))
    folder = tmp_path / "commands"
    break_store(folder, monkeypatch)
    central = _Central()

    try:
        with capture_logs() as logs:
            await _serve(_worker(central, tmp_path))
    finally:
        folder.chmod(0o700)

    assert [entry["event"] for entry in logs] == ["runner_command_store_unreadable"]
    assert central.reports == [] and central.effects == [] and central.polls == 0
    assert len(_chain(tmp_path).unforwarded()) == 2


_SECRET_TEXT = "made-up-secret-value-1"


@pytest.mark.parametrize(
    "broken",
    [
        b'{"result_uid": "u1", "status": "ok", "result": {"password": "made-up-secret-value-1',
        b'{"error": "made-up-secret-value-1"}',
        b'"made-up-secret-value-1"',
        b"{}",
        b"[]",
        b"null",
        b" \n",
        b"\x00\x00\x00\x00",
        b"\xff\xfe made-up-secret-value-1",
    ],
)
async def test_a_stored_result_that_cannot_be_read_is_not_reported_as_interrupted(
    tmp_path: Path, broken: bytes
) -> None:
    command_id = _finished(tmp_path, answer={"done": "yes"})
    _effects(tmp_path, command_id)
    path = tmp_path / "commands" / f"{command_id}.json"
    good = path.read_bytes()
    path.write_bytes(broken)
    central = _Central()
    central.queue.append({"id": str(uuid.uuid4()), "op_id": "demo.op", "params": {}})

    with capture_logs() as logs:
        await _serve(_worker(central, tmp_path))
        assert not await _worker(central, tmp_path).report_waiting()  # also after a restart

    assert [(e["event"], e["command_id"]) for e in logs] == [
        ("runner_command_store_unreadable", command_id)
    ] * 2
    assert _SECRET_TEXT not in repr(logs)
    assert central.reports == [] and central.effects == [] and central.polls == 0
    assert path.read_bytes() == broken
    assert _store(tmp_path).unreported() == [command_id]
    assert len(_chain(tmp_path).unforwarded()) == 2

    # Readable again: the real result and its records go out.
    path.write_bytes(good)
    assert await _worker(central, tmp_path).report_waiting()
    (report,) = central.reports
    assert (report["outcome"], report["result"]) == ("succeeded", {"done": "yes"})
    assert [r["seq"] for r in report["effect_records"]] == [0, 1]


async def test_a_stored_result_without_access_is_not_reported_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command_id = _finished(tmp_path)
    path = tmp_path / "commands" / f"{command_id}.json"
    real = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            raise PermissionError(13, "no access")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    central = _Central()

    with capture_logs() as logs:
        await _serve(_worker(central, tmp_path))

    assert [entry["event"] for entry in logs] == ["runner_command_store_unreadable"]
    assert central.reports == [] and central.polls == 0
    assert _store(tmp_path).unreported() == [command_id]


async def test_a_command_delivered_again_after_its_report_is_reported_as_a_duplicate(
    tmp_path: Path,
) -> None:
    """The delivery has no dispatch data: a duplicate is reported before anything else."""
    command_id = _finished(tmp_path)
    central = _Central()
    worker = _worker(central, tmp_path)
    assert await worker.report_waiting()
    central.queue.append(
        {
            "id": command_id,
            "op_id": "demo.op",
            "params": {},
            "target_descriptor": None,
            "signature": None,
            "expires_at": None,
        }
    )
    central.report_answer = lambda _report: httpx.Response(503)

    await _serve(worker)
    assert _store(tmp_path).unreported() == [command_id]
    central.report_answer = _ack
    assert await _worker(central, tmp_path).report_waiting()  # also after a restart

    assert [(r["command_id"], r["outcome"], r["error"]) for r in central.reports] == [
        (command_id, "succeeded", None),
        (command_id, "failed", ALREADY_REPORTED),
        (command_id, "failed", ALREADY_REPORTED),
    ]
    assert _store(tmp_path).unreported() == [] and _store(tmp_path).has(command_id)
