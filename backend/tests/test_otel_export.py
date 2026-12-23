# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The OTLP export: what leaves, when it leaves, and what an outage does.

The collector is an ``httpx.MockTransport``, so each test reads the exact
bytes MEHO sends. Audit rows are saved through the real session, and one test
uses the audit writer of the dispatcher.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from meho_backplane import main
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.operations._audit import write_audit_row
from meho_backplane.otel_export import OtlpEndpointError, audit_feed, otel_export
from meho_backplane.otel_export import exporter as exporter_module
from meho_backplane.otel_export.endpoint import check_endpoint
from meho_backplane.otel_export.exporter import OtlpExporter
from meho_backplane.otel_export.schema import METRIC_LABELS, AuditExportEvent, event_from_row
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import build_operator

_ENDPOINT = "http://collector.test:4318"
_SECRET = "made-up-secret-5c1e77"
_PARAMS_HASH = "made-up-params-hash-41d9"
_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")


class _Collector:
    """A fake collector that keeps each request and gives the set answer."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[], httpx.Response] = lambda: httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer()

    def bodies(self, signal: str) -> list[dict[str, Any]]:
        sent = [r for r in self.requests if r.url.path == f"/v1/{signal}"]
        return [json.loads(r.content) for r in sent]

    def events(self) -> list[dict[str, Any]]:
        """Each log event as ``{attribute: value}``."""
        return [
            _plain(record["attributes"])
            for body in self.bodies("logs")
            for record in body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        ]

    def metrics(self) -> dict[str, list[tuple[dict[str, Any], int]]]:
        """The points of the newest metrics request, by metric name."""
        body = self.bodies("metrics")[-1]
        return {
            metric["name"]: [
                (_plain(point["attributes"]), int(point["asInt"]))
                for point in metric["sum"]["dataPoints"]
            ]
            for metric in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        }


def _plain(attributes: list[dict[str, Any]]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values())) for a in attributes}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def collector(monkeypatch: pytest.MonkeyPatch) -> _Collector:
    """Connect every exporter that a test starts to one fake collector."""
    fake = _Collector()
    monkeypatch.setattr(
        audit_feed,
        "OtlpExporter",
        lambda endpoint: OtlpExporter(endpoint, transport=httpx.MockTransport(fake)),
    )
    return fake


def _exporter(fake: _Collector, **options: Any) -> OtlpExporter:
    return OtlpExporter(_ENDPOINT, transport=httpx.MockTransport(fake), **options)


def _row(**fields: Any) -> dict[str, Any]:
    """An audit row of one dispatched operation, with secrets in every free field."""
    return {
        "id": uuid.uuid4(),
        "occurred_at": datetime.now(UTC),
        "event_class": AuditEventClass.OPERATION_EXECUTION,
        "operator_sub": "person-a",
        "tenant_id": _TENANT_A,
        "method": "DISPATCH",
        "path": "demo.thing.list",
        "status_code": 200,
        "duration_ms": Decimal("12.50"),
        "policy_decision": "auto-execute",
        "work_ref": _SECRET,
        "step_id": _SECRET,
        "payload": {
            "op_id": "demo.thing.list",
            "op_class": "read",
            "source_kind": "typed",
            "params_hash": _PARAMS_HASH,
            "params": {"password": _SECRET},
            "headers": {"Authorization": f"Bearer {_SECRET}"},
            "error": {"upstream_message": _SECRET},
            "principal_name": _SECRET,
        },
        "raw_payload": {"password": _SECRET},
        "redaction_manifest": [
            {"rule": _SECRET, "pattern": _SECRET, "path": _SECRET, "count": 2},
            {"rule": "token", "count": 3},
        ],
        **fields,
    }


def _event(**fields: Any) -> AuditExportEvent:
    return event_from_row(_row(**fields))


async def _save(*rows: dict[str, Any]) -> None:
    async with get_sessionmaker()() as session:
        session.add_all([AuditLog(**row, audit_query=False) for row in rows])
        await session.commit()


# --- on and off -------------------------------------------------------------


async def test_an_empty_endpoint_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the export must not start")

    monkeypatch.setattr(audit_feed, "OtlpExporter", refuse)
    assert get_settings().otel_exporter_otlp_endpoint == ""
    tasks = asyncio.all_tasks()
    async with otel_export(get_settings().otel_exporter_otlp_endpoint):
        assert asyncio.all_tasks() == tasks
        await _save(_row())
    assert collector.requests == []


async def test_a_blank_endpoint_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "   ")
    get_settings.cache_clear()
    assert get_settings().otel_exporter_otlp_endpoint == ""


async def test_a_set_endpoint_sends_logs_and_metrics(collector: _Collector) -> None:
    row = _row()
    async with otel_export(f"{_ENDPOINT}/base/"):
        await _save(row)
    paths = {request.url.path for request in collector.requests}
    assert paths == {"/base/v1/logs", "/base/v1/metrics"}
    assert {r.headers["content-type"] for r in collector.requests} == {"application/json"}


async def test_rows_saved_after_the_stop_are_not_sent(collector: _Collector) -> None:
    async with otel_export(_ENDPOINT):
        pass
    collector.requests.clear()
    await _save(_row())
    assert collector.requests == []


# --- a wrong endpoint stops the start ----------------------------------------

_BAD_ENDPOINTS = [
    "collector.test:4318",
    "ftp://collector.test",
    "http://",
    "http://:4318",
    "http://collector.test:notaport",
    "http://collector.test:0",
    "http://collector.test:99999",
    "http://[::1",
    "http://collector .test",
    "http://collector.test/\nx",
    "https://user:" + _SECRET + "@collector.test",
    f"https://collector.test/?token={_SECRET}",
    f"https://collector.test/#{_SECRET}",
]


@pytest.mark.parametrize("endpoint", _BAD_ENDPOINTS)
async def test_a_wrong_endpoint_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    async def not_reached() -> None:
        raise AssertionError("the start must stop before this step")

    monkeypatch.setattr(main, "_run_lifespan_startup", not_reached)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    get_settings.cache_clear()
    with pytest.raises(OtlpEndpointError, match="OTEL_EXPORTER_OTLP_ENDPOINT") as caught:
        async with main.lifespan(main.app):
            pass
    assert _SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert _SECRET not in repr(get_settings())


@pytest.mark.parametrize(
    "endpoint", ["http://localhost:4318", "https://collector.test/otlp", "http://[::1]:4318"]
)
def test_a_usable_endpoint_is_kept(endpoint: str) -> None:
    assert check_endpoint(f"{endpoint}/") == endpoint


# --- what leaves --------------------------------------------------------------


async def test_a_secret_never_leaves(collector: _Collector) -> None:
    # The second row has the secret where a caller can type an operation or a path.
    typed = _row(method="POST", path=f"/hooks/{_SECRET}", payload={"op_id": _SECRET})
    typed["payload"]["op_class"] = _SECRET
    async with otel_export(_ENDPOINT):
        await _save(_row(), typed)
    sent = b"".join(request.content for request in collector.requests)
    headers = repr([request.headers.raw for request in collector.requests])
    assert len(collector.events()) == 2
    assert _SECRET.encode() not in sent
    assert _SECRET not in headers
    assert _PARAMS_HASH.encode() not in sent
    assert "meho.op_id" not in collector.events()[1]


async def test_a_secret_in_a_failure_is_not_logged() -> None:
    fake = _Collector()

    def fail() -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {_SECRET}")

    with capture_logs() as logs:
        for answer in (fail, lambda: httpx.Response(400, text=_SECRET)):
            fake.answer = answer
            exporter = _exporter(fake)
            exporter.offer(_event())
            await exporter.send_waiting()
            await exporter.stop()
    assert {"otel_export_failed"} <= {line["event"] for line in logs}
    assert _SECRET not in repr(logs)


async def test_a_row_that_does_not_fit_is_saved_counted_and_not_logged(
    collector: _Collector,
) -> None:
    bad = _row(operator_sub=_SECRET * 100)
    with capture_logs() as logs:
        async with otel_export(_ENDPOINT):
            await _save(bad)
    async with get_sessionmaker()() as session:
        assert await session.get(AuditLog, bad["id"]) is not None
    assert collector.events() == []
    assert ({"reason": "invalid"}, 1) in collector.metrics()["meho.otel_export.dropped"]
    assert "otel_export_event_invalid" in {line["event"] for line in logs}
    assert _SECRET not in repr(logs)


def test_an_event_refuses_a_field_that_is_not_in_the_list() -> None:
    fields = _event().model_dump()
    with pytest.raises(ValidationError):
        AuditExportEvent(**fields, params_hash=_PARAMS_HASH)


async def test_the_log_event_holds_the_allowed_fields_only(collector: _Collector) -> None:
    row = _row()
    async with otel_export(_ENDPOINT):
        await _save(row)
    assert collector.events() == [
        {
            "meho.audit_id": str(row["id"]),
            "meho.event_class": "operation_execution",
            "meho.op_class": "read",
            "meho.outcome": "ok",
            "meho.status_code": "200",
            "meho.policy_decision": "auto-execute",
            "meho.principal_sub": "person-a",
            "meho.test_mode": False,
            "meho.tenant_id": str(_TENANT_A),
            "meho.op_id": "demo.thing.list",
            "meho.duration_ms": 12.5,
            "meho.redaction_hits": "5",
        }
    ]


@pytest.mark.parametrize(
    ("manifest", "hits"),
    [
        (None, None),
        ([], 0),
        ([{"count": 2}], 2),
        ("text", None),
        ([{"count": "2"}], None),
        ([{"count": True}], None),
        ([{"count": -1}], None),
        ([{}], None),
        ([None], None),
    ],
)
def test_redaction_hits_are_a_count_or_not_known(manifest: Any, hits: int | None) -> None:
    assert _event(redaction_manifest=manifest).redaction_hits == hits


@pytest.mark.parametrize("payload", [None, [], "text", {}, {"op_class": 7}, {"op_class": None}])
def test_an_odd_payload_gives_no_operation(payload: Any) -> None:
    event = _event(payload=payload)
    assert (event.op_id, event.op_class) == (None, "other")


async def test_the_row_of_a_failed_dispatch_leaves_without_its_error(
    collector: _Collector,
) -> None:
    descriptor = SimpleNamespace(
        op_id="GET:/api/things/{id}",
        source_kind="ingested",
        product="acme",
        version="1.x",
        impl_id="acme-1",
    )
    audit_id = uuid.uuid4()
    async with otel_export(_ENDPOINT):
        await write_audit_row(
            audit_id=audit_id,
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator=build_operator(TenantRole.OPERATOR),
            descriptor=descriptor,  # type: ignore[arg-type]
            target=None,
            params_hash=_PARAMS_HASH,
            result_status="error",
            duration_ms=1.0,
            raw_payload={"password": _SECRET},
            redaction_manifest=[{"rule": "password", "count": 1}],
            error_extras={"error_code": "connector_error", "upstream_message": _SECRET},
        )
    (event,) = collector.events()
    assert event["meho.audit_id"] == str(audit_id)
    assert event["meho.op_id"] == "GET:/api/things/{id}"
    assert event["meho.op_class"] == "read"
    assert event["meho.outcome"] == "server_error"
    assert event["meho.redaction_hits"] == "1"
    sent = b"".join(request.content for request in collector.requests)
    assert _SECRET.encode() not in sent
    assert _PARAMS_HASH.encode() not in sent


# --- metric labels -------------------------------------------------------------


async def test_metric_labels_come_from_fixed_lists(collector: _Collector) -> None:
    rows = [
        _row(
            operator_sub=f"person-{n}",
            tenant_id=uuid.uuid4(),
            path=f"demo.thing{n}.list",
            payload={"params_hash": f"hash-{n}", "source_kind": "typed", "op_class": f"c{n}"},
        )
        for n in range(30)
    ]
    async with otel_export(_ENDPOINT):
        await _save(*rows)
    metrics = collector.metrics()
    assert metrics["meho.audit.events"] == [
        (
            {
                "event_class": "operation_execution",
                "op_class": "other",
                "outcome": "ok",
                "policy_decision": "auto-execute",
            },
            30,
        )
    ]
    assert metrics["meho.audit.redaction_hits"] == [({}, 150)]
    assert not {"principal_sub", "params_hash", "tenant_id", "op_id"} & set(METRIC_LABELS)
    sent = json.dumps(collector.bodies("metrics"))
    assert "person-" not in sent
    assert "hash-" not in sent


# --- tenants and transactions ----------------------------------------------------


async def test_each_event_keeps_its_own_tenant(collector: _Collector) -> None:
    row_a, row_b = _row(), _row(tenant_id=_TENANT_B, operator_sub="person-b")
    async with otel_export(_ENDPOINT):
        await asyncio.gather(_save(row_a), _save(row_b))
    got = {
        e["meho.audit_id"]: (e["meho.tenant_id"], e["meho.principal_sub"])
        for e in collector.events()
    }
    assert got == {
        str(row_a["id"]): (str(_TENANT_A), "person-a"),
        str(row_b["id"]): (str(_TENANT_B), "person-b"),
    }


async def test_a_row_that_was_not_saved_is_not_sent(collector: _Collector) -> None:
    kept = _row()
    async with otel_export(_ENDPOINT), get_sessionmaker()() as session:
        session.add(AuditLog(**_row(), audit_query=False))
        await session.flush()
        await session.rollback()
        session.add(AuditLog(**_row(), audit_query=False))
        await session.flush()
        await session.close()
        session.add(AuditLog(**kept, audit_query=False))
        await session.commit()
    assert [e["meho.audit_id"] for e in collector.events()] == [str(kept["id"])]


async def test_a_savepoint_waits_for_the_outer_commit(collector: _Collector) -> None:
    outer, released, undone = _row(), _row(), _row()
    exporter_seen: list[int] = []
    async with otel_export(_ENDPOINT), get_sessionmaker()() as session:
        session.add(AuditLog(**outer, audit_query=False))
        await session.flush()
        async with session.begin_nested():
            session.add(AuditLog(**released, audit_query=False))
        nested = await session.begin_nested()
        session.add(AuditLog(**undone, audit_query=False))
        await session.flush()
        await nested.rollback()
        assert audit_feed._exporter is not None
        exporter_seen.append(len(audit_feed._exporter._queue))
        await session.commit()
        exporter_seen.append(len(audit_feed._exporter._queue))
    assert exporter_seen == [0, 2]
    assert {e["meho.audit_id"] for e in collector.events()} == {
        str(outer["id"]),
        str(released["id"]),
    }


# --- outage --------------------------------------------------------------------


async def test_an_outage_never_blocks_and_drops_what_does_not_fit() -> None:
    fake = _Collector()

    def down() -> httpx.Response:
        raise httpx.ConnectError("down")

    fake.answer = down
    exporter = _exporter(fake, queue_limit=3)
    events = [_event() for _ in range(10)]
    for event in events:
        exporter.offer(event)
    assert fake.requests == []  # adding an event does not talk to the collector
    await exporter.send_waiting()
    assert len(fake.requests) == 1  # and a send gives up after one try
    assert len(exporter._queue) == 3
    assert exporter._dropped["queue_full"] == 7

    fake.answer = lambda: httpx.Response(200, json={"partialSuccess": {}})
    fake.requests.clear()
    await exporter.send_waiting()
    assert [e["meho.audit_id"] for e in fake.events()] == [str(e.audit_id) for e in events[:3]]
    # The counts hold every event, also the dropped ones.
    assert sum(n for _, n in fake.metrics()["meho.audit.events"]) == 10
    assert ({"reason": "queue_full"}, 7) in fake.metrics()["meho.otel_export.dropped"]
    await exporter.stop()


async def test_a_collector_that_hangs_does_not_hold_the_audit_write_or_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        raise AssertionError("not reached")

    monkeypatch.setattr(exporter_module, "_SEND_EVERY_SECONDS", 0.0)
    monkeypatch.setattr(exporter_module, "_LAST_SEND_SECONDS", 0.05)
    monkeypatch.setattr(
        audit_feed,
        "OtlpExporter",
        lambda endpoint: OtlpExporter(endpoint, transport=httpx.MockTransport(hang)),
    )
    row = _row()
    with capture_logs() as logs:
        async with asyncio.timeout(10), otel_export(_ENDPOINT):
            await asyncio.sleep(0.01)
            await _save(row)
    async with get_sessionmaker()() as session:
        assert await session.get(AuditLog, row["id"]) is not None
    assert {"event": "otel_export_events_lost_at_stop", "count": 1, "log_level": "warning"} in logs


@pytest.mark.parametrize("status", [408, 429, 502, 503, 504])
async def test_a_busy_collector_gets_the_same_events_again(status: int) -> None:
    fake = _Collector()
    fake.answer = lambda: httpx.Response(status)
    exporter = _exporter(fake)
    exporter.offer(_event())
    await exporter.send_waiting()
    assert (len(exporter._queue), exporter._failures) == (1, 1)
    fake.answer = lambda: httpx.Response(204)
    await exporter.send_waiting()
    assert (len(exporter._queue), exporter._failures) == (0, 0)
    assert exporter._dropped["refused"] == 0
    await exporter.stop()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(302, headers={"Location": "http://elsewhere.test/"}),
        httpx.Response(400),
        httpx.Response(401),
        httpx.Response(403),
        httpx.Response(404),
        httpx.Response(500),
        httpx.Response(501),
        httpx.Response(200, text="<html>a web page</html>"),
        httpx.Response(200, text="[1]"),
        httpx.Response(200, json={"partialSuccess": {"rejectedLogRecords": "many"}}),
        httpx.Response(200, content=b" " * (64 * 1024 + 1)),
    ],
    ids=lambda r: f"{r.status_code}-{len(r.content)}",
)
async def test_a_refused_batch_is_counted_and_not_sent_again(answer: httpx.Response) -> None:
    fake = _Collector()
    fake.answer = lambda: httpx.Response(
        answer.status_code, headers=answer.headers, content=answer.content
    )
    exporter = _exporter(fake)
    exporter.offer(_event())
    await exporter.send_waiting()
    assert len(exporter._queue) == 0
    assert exporter._dropped["refused"] == 1
    assert {request.url.host for request in fake.requests} == {"collector.test"}
    await exporter.stop()


async def test_events_the_collector_rejects_in_part_are_counted() -> None:
    fake = _Collector()
    fake.answer = lambda: httpx.Response(200, json={"partialSuccess": {"rejectedLogRecords": "2"}})
    exporter = _exporter(fake)
    for _ in range(3):
        exporter.offer(_event())
    await exporter.send_waiting()
    assert exporter._dropped["refused"] == 2
    await exporter.stop()


async def test_a_long_line_is_sent_whole_in_batches() -> None:
    fake = _Collector()
    exporter = _exporter(fake)
    events = [_event() for _ in range(1100)]
    for event in events:
        exporter.offer(event)
    await exporter.send_waiting()
    assert len(fake.bodies("logs")) == 3
    assert [e["meho.audit_id"] for e in fake.events()] == [str(e.audit_id) for e in events]
    await exporter.stop()
