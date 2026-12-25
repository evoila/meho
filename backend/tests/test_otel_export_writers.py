# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each audit writer of MEHO sends each saved row to the collector once.

The collector is a small HTTP server on 127.0.0.1, so the sender, the socket
and the time limits are the real ones. The five writers run as they are:

* the request middleware (``audit._write_audit_row``),
* a route that saves its change and its row together
  (``audit.commit_with_request_audit_row``),
* the MCP front (``mcp.audit.write_mcp_audit_row``),
* the dispatcher (``operations._audit._store_row``, and its short row when
  the database refuses the full one),
* the approval queue (``operations.approval_queue._write_audit_row``).

What an event may hold and how the sender retries is in
``test_otel_export.py``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
import sqlalchemy.exc as sa_exc
import structlog
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.audit import AuditMiddleware, commit_with_request_audit_row
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditEventClass, AuditLog
from meho_backplane.mcp.audit import write_mcp_audit_row
from meho_backplane.operations import dispatch, register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.operations.approval_queue import (
    create_pending_request,
    record_approval_step_event,
)
from meho_backplane.operations.audit_row_safe import FULL_ROW_LOST
from meho_backplane.otel_export import exporter as exporter_module
from meho_backplane.otel_export import otel_export
from meho_backplane.settings import get_settings

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
_OP_ID = "demo.thing.write"
_SECRET = "made-up-secret-77ab10"

type _Answer = Literal["ok", "http_500", "hang"]
type _Writer = Callable[[Operator], Awaitable[None]]


class _LocalCollector:
    """An OTLP/HTTP collector on a local port."""

    def __init__(self, answer: _Answer) -> None:
        self.answer = answer
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.asked = asyncio.Event()
        self._connections: set[asyncio.Task[None]] = set()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                headers = dict(line.lower().split(": ", 1) for line in head[1:] if line)
                body = json.loads(await reader.readexactly(int(headers["content-length"])))
                self.requests.append((head[0].split()[1], body))
                self.asked.set()
                if self.answer == "hang":
                    await asyncio.sleep(3600)
                status = "200 OK" if self.answer == "ok" else "500 Internal Server Error"
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                    "Content-Length: 2\r\n\r\n{}".encode()
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # MEHO closed the connection.
        finally:
            writer.close()

    def events(self) -> list[dict[str, Any]]:
        """Each log event that arrived, as ``{attribute: value}``."""
        return [
            {a["key"]: next(iter(a["value"].values())) for a in record["attributes"]}
            for path, body in self.requests
            if path == "/v1/logs"
            for record in body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        ]

    def dropped(self, reason: str) -> int:
        """The newest count of events that MEHO dropped for *reason*."""
        body = [body for path, body in self.requests if path == "/v1/metrics"][-1]
        for metric in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
            if metric["name"] == "meho.otel_export.dropped":
                for point in metric["sum"]["dataPoints"]:
                    if point["attributes"][0]["value"]["stringValue"] == reason:
                        return int(point["asInt"])
        raise AssertionError(f"no count for {reason}")


@asynccontextmanager
async def _exporting(answer: _Answer = "ok") -> AsyncIterator[_LocalCollector]:
    """Export to a local collector; at the end everything that waited was sent."""
    collector = _LocalCollector(answer)
    server = await asyncio.start_server(collector._serve, "127.0.0.1", 0)
    try:
        async with otel_export(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"):
            yield collector
    finally:
        for connection in collector._connections:
            connection.cancel()
        await asyncio.gather(*collector._connections, return_exceptions=True)
        server.close()
        await server.wait_closed()


# --- the five writers ---------------------------------------------------------


def _person(tenant_id: uuid.UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=f"person-{tenant_id.hex[-1]}",
        name=None,
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


async def _post(operator: Operator, path: str) -> httpx.Response:
    """Send one signed-in request through the real audit middleware."""
    api = FastAPI()
    api.add_middleware(AuditMiddleware)

    def sign_in() -> None:
        structlog.contextvars.bind_contextvars(
            operator_sub=operator.sub, tenant_id=str(operator.tenant_id)
        )

    @api.post("/plain")
    async def plain() -> dict[str, bool]:
        sign_in()
        return {"ok": True}

    @api.post("/together")
    async def together(request: Request) -> dict[str, bool]:
        sign_in()
        async with get_sessionmaker()() as session:
            await commit_with_request_audit_row(session, request.scope, uuid.uuid4())
        return {"ok": True}

    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://meho.test") as client:
        return await client.post(path)


async def _request_middleware(operator: Operator) -> None:
    assert (await _post(operator, "/plain")).status_code == 200


async def _route_with_its_own_commit(operator: Operator) -> None:
    assert (await _post(operator, "/together")).status_code == 200


async def _mcp(operator: Operator) -> None:
    await write_mcp_audit_row(
        event_class=AuditEventClass.OPERATION_EXECUTION,
        operator=operator,
        method="MCP",
        path="/mcp/tools/call/demo",
        status_code=200,
        duration_ms=1.0,
        payload={"op_class": "read", "params": {"password": _SECRET}},
        audit_query=False,
    )


async def _dispatcher(operator: Operator) -> None:
    result = await dispatch(
        operator=operator, connector_id="demo-1.x", op_id=_OP_ID, target=None, params={}
    )
    assert result.status == "ok", result.error


async def _ask(session: AsyncSession, operator: Operator) -> ApprovalRequest:
    return await create_pending_request(
        session,
        operator=operator,
        connector_id="demo-1.x",
        op_id=_OP_ID,
        target=None,
        params={},
        params_hash=compute_params_hash({}),
        proposed_effect={"safety_level": "caution", "registered_level": "caution"},
    )


async def _approval_queue(operator: Operator) -> None:
    async with get_sessionmaker()() as session:
        await _ask(session, operator)
        await session.commit()


#: Writer, and the ``method`` and ``path`` of the row it saves.
_WRITERS = [
    pytest.param(_request_middleware, "POST", "/plain", id="request-middleware"),
    pytest.param(_route_with_its_own_commit, "POST", "/together", id="route-commit"),
    pytest.param(_mcp, "MCP", "/mcp/tools/call/demo", id="mcp"),
    pytest.param(_dispatcher, "DISPATCH", _OP_ID, id="dispatcher"),
    pytest.param(_approval_queue, "APPROVAL", "approval.request", id="approval-queue"),
]


class _DemoConnector(Connector):
    product = "demo"
    version = "1.x"
    impl_id = "demo"

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:  # type: ignore[override]
        raise NotImplementedError


async def _demo_handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    return {"password": _SECRET}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, chat_notices_off: None) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
async def _demo_op(_env: None) -> None:
    embedding = [0.1] * 384
    service = AsyncMock()
    service.encode_one.return_value = embedding
    service.encode.return_value = [embedding]
    service.dimension = 384
    register_connector_v2(product="demo", version="", impl_id="", cls=_DemoConnector)
    await register_typed_operation(
        product="demo",
        version="1.x",
        impl_id="demo",
        op_id=_OP_ID,
        handler=_demo_handler,
        summary="Demo op.",
        description="Demo op for the export tests.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        embedding_service=service,
        safety_level="safe",
        requires_approval=False,
    )


async def _saved() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(AuditLog))).scalars().all())


def _ids(events: list[dict[str, Any]]) -> list[str]:
    return sorted(event["meho.audit_id"] for event in events)


# --- one event for each saved row ------------------------------------------------


@pytest.mark.parametrize(("write", "method", "path"), _WRITERS)
async def test_each_writer_sends_its_row_once_with_its_own_tenant(
    write: _Writer, method: str, path: str
) -> None:
    async with _exporting() as collector:
        await asyncio.gather(write(_person(_TENANT_A)), write(_person(_TENANT_B)))
    rows = await _saved()
    assert [(row.method, row.path) for row in rows] == [(method, path)] * 2
    assert {row.tenant_id for row in rows} == {_TENANT_A, _TENANT_B}
    # Lists, not sets: a second event for the same row fails here.
    assert sorted(
        (e["meho.audit_id"], e["meho.tenant_id"], e["meho.principal_sub"])
        for e in collector.events()
    ) == sorted((str(row.id), str(row.tenant_id), row.operator_sub) for row in rows)
    assert _SECRET not in json.dumps(collector.requests)


# --- the short row of the dispatcher ------------------------------------------------


@asynccontextmanager
async def _database_refuses(step: Literal["insert", "commit"], times: int) -> AsyncIterator[None]:
    """Refuse the first *times* audit rows, at the insert or only at the commit."""
    engine = get_engine().sync_engine
    inserted: set[int] = set()
    left = times

    def refuse() -> None:
        nonlocal left
        if left > 0:
            left -= 1
            raise sa_exc.DataError("audit_log", {}, Exception(_SECRET))

    def after_insert(conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO AUDIT_LOG"):
            if step == "insert":
                refuse()
            inserted.add(id(conn))

    def before_commit(conn: Any) -> None:
        if step == "commit" and id(conn) in inserted:
            inserted.discard(id(conn))
            if left > 0:
                conn.connection.rollback()  # a database undoes what it does not commit
            refuse()

    sa.event.listen(engine, "before_cursor_execute", after_insert)
    sa.event.listen(engine, "commit", before_commit)
    try:
        yield
    finally:
        sa.event.remove(engine, "before_cursor_execute", after_insert)
        sa.event.remove(engine, "commit", before_commit)


@pytest.mark.parametrize("step", ["insert", "commit"])
async def test_the_short_row_is_sent_when_the_full_row_is_lost(
    step: Literal["insert", "commit"],
) -> None:
    async with _exporting() as collector, _database_refuses(step, times=1):
        await _dispatcher(_person(_TENANT_B))
    (row,) = await _saved()
    assert row.payload[FULL_ROW_LOST] == {"error_class": "DataError"}
    (event,) = collector.events()
    assert event["meho.audit_id"] == str(row.id)
    assert event["meho.tenant_id"] == str(_TENANT_B)
    # Only the full row knows how many values were hidden.
    assert "meho.redaction_hits" not in event
    assert _SECRET not in json.dumps(collector.requests)


@pytest.mark.parametrize("step", ["insert", "commit"])
async def test_nothing_is_sent_when_the_short_row_is_lost_too(
    step: Literal["insert", "commit"],
) -> None:
    async with _exporting() as collector, _database_refuses(step, times=2):
        result = await dispatch(
            operator=_person(), connector_id="demo-1.x", op_id=_OP_ID, target=None, params={}
        )
    assert result.extras["error_code"] == "audit_commit_failed"
    assert await _saved() == []
    assert collector.events() == []


# --- savepoints ----------------------------------------------------------------------


async def test_a_released_savepoint_of_a_writer_is_not_sent_after_an_outer_rollback() -> None:
    async with _exporting() as collector, get_sessionmaker()() as session:
        async with session.begin_nested(), session.begin_nested():
            await _ask(session, _person())
        await session.rollback()
        # The next save of the same session sends its own row only.
        await _ask(session, _person(_TENANT_B))
        await session.commit()
    (row,) = await _saved()
    assert row.tenant_id == _TENANT_B
    assert _ids(collector.events()) == [str(row.id)]


async def test_a_released_savepoint_is_not_sent_when_the_outer_commit_fails() -> None:
    async with (
        _exporting() as collector,
        _database_refuses("commit", times=1),
        get_sessionmaker()() as session,
    ):
        async with session.begin_nested():
            await _ask(session, _person())
        with pytest.raises(sa_exc.DataError):
            await session.commit()
    assert await _saved() == []
    assert collector.events() == []


def _audit_row(**fields: Any) -> AuditLog:
    return AuditLog(
        **{
            "id": uuid.uuid4(),
            "event_class": AuditEventClass.OPERATION_EXECUTION,
            "audit_query": False,
            "operator_sub": "person-a",
            "tenant_id": _TENANT_A,
            "method": "MCP",
            "path": "/mcp/tools/call/demo",
            "status_code": 200,
            "payload": {},
            **fields,
        }
    )


@pytest.mark.parametrize("same_object", [True, False])
async def test_a_row_saved_again_after_an_undone_savepoint_is_sent_once(same_object: bool) -> None:
    row = _audit_row(status_code=500)
    audit_id = row.id
    async with _exporting() as collector, get_sessionmaker()() as session:
        savepoint = await session.begin_nested()
        session.add(row)
        await session.flush()
        await savepoint.rollback()
        if same_object:
            row.status_code = 200
        else:
            row = _audit_row(id=audit_id)
        session.add(row)
        await session.commit()
    (saved,) = await _saved()
    assert (saved.id, saved.status_code) == (audit_id, 200)
    # Once, and with the values that were saved.
    assert [(e["meho.audit_id"], e["meho.status_code"]) for e in collector.events()] == [
        (str(audit_id), "200")
    ]


@pytest.mark.parametrize("saved", [True, False])
async def test_a_row_that_does_not_fit_counts_as_lost_only_when_it_is_saved(saved: bool) -> None:
    async with _exporting() as collector, get_sessionmaker()() as session:
        session.add(_audit_row(operator_sub="x" * 600))
        await session.flush()
        await (session.commit() if saved else session.rollback())
    assert len(await _saved()) == saved
    assert collector.events() == []
    assert collector.dropped("invalid") == saved


# --- a collector that fails -------------------------------------------------------------


@pytest.mark.parametrize(("write", "method", "path"), _WRITERS)
@pytest.mark.parametrize("answer", ["http_500", "hang"])
async def test_a_failing_collector_never_fails_a_call(
    monkeypatch: pytest.MonkeyPatch, answer: _Answer, write: _Writer, method: str, path: str
) -> None:
    monkeypatch.setattr(exporter_module, "_SEND_EVERY_SECONDS", 0.0)
    monkeypatch.setattr(exporter_module, "_LAST_SEND_SECONDS", 0.05)
    async with asyncio.timeout(30), _exporting(answer) as collector:
        # The collector fails, or holds the sender, while the call runs.
        await collector.asked.wait()
        await write(_person())
    (row,) = await _saved()
    assert (row.method, row.path) == (method, path)
    if answer == "http_500":
        # Sent once: the OTLP standard does not allow a second try after a 500.
        assert _ids(collector.events()) == [str(row.id)]


# --- approval notices ----------------------------------------------------------------------


async def test_an_approval_notice_sends_no_event() -> None:
    async with _exporting() as collector, get_sessionmaker()() as session:
        undone = await _ask(session, _person())
        session.expunge(undone)
        await session.rollback()
        await record_approval_step_event(
            tenant_id=_TENANT_A, request=undone, decision="pending", audit_id=uuid.uuid4()
        )
        kept = await _ask(session, _person())
        await session.commit()
        for _ in range(2):
            await record_approval_step_event(
                tenant_id=_TENANT_A, request=kept, decision="pending", audit_id=uuid.uuid4()
            )
    (row,) = await _saved()
    assert _ids(collector.events()) == [str(row.id)]
