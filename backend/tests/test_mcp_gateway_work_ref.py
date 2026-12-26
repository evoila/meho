# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Calls that reach ``/mcp`` through a gateway keep the gateway's ticket id.

A gateway sends the ticket id of the run in the ``Meho-Work-Ref`` header and
may send the calls of many logins over one pool of connections. These tests go
through ``POST /mcp`` and check that:

* a ``work_ref`` argument never moves a call under the run approval of
  another ticket, in the same tenant or another one;
* every tool that writes the ticket id refuses a different one, and a search
  filter does not;
* calls of two logins, sessions and tenants at the same time stay apart.
"""

from __future__ import annotations

import asyncio
import json
import unicodedata
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors import registry as connector_registry
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, ScheduledTrigger
from meho_backplane.main import app
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.schemas import INVALID_PARAMS
from meho_backplane.mcp.session_binding import issue_session_id
from meho_backplane.mcp.work_ref_conflict import work_ref_conflicts
from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._audit import work_ref_var
from meho_backplane.operations.run_approval_schemas import RunApprovalCreate, RunApprovalEntry
from meho_backplane.operations.run_approvals import RunApprovalService
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from tests._people_behind_helpers import give_service_a_known_person
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)
from tests.test_mcp_work_ref_header import _StubConnector

_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")
_SERVICE = "svc-behind-gateway"
_MISSION = "mission-a"
_APPROVED_RUN = "mission-b"
_OP_ID = "stub.gateway_write"
_CONNECTOR_ID = "stub-1.x"


def _login(
    sub: str = _SERVICE,
    *,
    tenant_id: uuid.UUID = OPERATOR_TENANT_ID,
    kind: PrincipalKind = PrincipalKind.SERVICE,
) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


async def _write_handler(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"written": True}


@pytest.fixture
async def _write_op() -> AsyncIterator[None]:
    """A write that waits for approval unless a run approval covers it."""
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.0] * EMBEDDING_DIMENSION
    embedding.encode.return_value = [[0.0] * EMBEDDING_DIMENSION]
    embedding.dimension = EMBEDDING_DIMENSION
    register_connector_v2(product="stub", version="", impl_id="", cls=_StubConnector)
    reset_dispatcher_caches()
    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub",
        op_id=_OP_ID,
        handler=_write_handler,
        summary="Stub write for the gateway tests.",
        description="A caution-level write a service login needs an approval for.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution",
        embedding_service=embedding,
    )
    for tenant_id in (OPERATOR_TENANT_ID, _TENANT_B):
        await give_service_a_known_person(tenant_id, _SERVICE)
    try:
        yield
    finally:
        connector_registry._REGISTRY_V2.pop(("stub", "", ""), None)
        reset_dispatcher_caches()


async def _approve_run(work_ref: str) -> uuid.UUID:
    """A person approves the stub write for *work_ref* in the first tenant."""
    service = RunApprovalService()
    body = RunApprovalCreate(
        work_ref=work_ref,
        entries=[RunApprovalEntry(connector_id=_CONNECTOR_ID, op_id=_OP_ID)],
        reason="one run",
    )
    with bound_target_view(WHOLE_TENANT):
        read = await service.request(_login(), body)
        await service.approve(_login("person-approver", kind=PrincipalKind.USER), read.id)
    return read.id


@pytest.fixture
def gateway() -> Iterator[TestClient]:
    """One client for many logins, as a gateway: ``X-Test-Login`` picks the login."""

    async def _fake_verify(request: Request) -> Operator:
        sub, tenant = request.headers["x-test-login"].split("|")
        return _login(sub, tenant_id=uuid.UUID(tenant))

    app.dependency_overrides[verify_mcp_jwt_and_bind] = _fake_verify
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


def _headers(login: Operator, work_ref: str | None, session_id: uuid.UUID) -> dict[str, str]:
    headers = {
        "X-Test-Login": f"{login.sub}|{login.tenant_id}",
        "Mcp-Session-Id": str(session_id),
    }
    return headers if work_ref is None else {**headers, "Meho-Work-Ref": work_ref}


def _body(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    params = {"name": name, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


def _write(client: TestClient, login: Operator, header: str | None, **extra: Any) -> dict[str, Any]:
    """Send the stub write as *login*; return the JSON-RPC answer."""
    response = client.post(
        "/mcp",
        json=_body("call_operation", {"connector_id": _CONNECTOR_ID, "op_id": _OP_ID, **extra}),
        headers=_headers(login, header, issue_session_id(login)),
    )
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = response.json()
    return answer


def _status(answer: dict[str, Any]) -> str:
    assert "error" not in answer, answer
    status: str = json.loads(answer["result"]["content"][0]["text"])["status"]
    return status


def _assert_conflict(answer: dict[str, Any], *hidden: str) -> None:
    error = answer["error"]
    assert error["code"] == INVALID_PARAMS
    assert error["data"] == {"reason": "work_ref_conflict"}
    for text in hidden:
        assert text not in str(answer)


async def _audit_rows(*where: Any) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(select(AuditLog).where(*where).order_by(AuditLog.occurred_at))
        return list(rows.all())


async def _count(model: Any) -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# --- A run approval cannot be borrowed ---------------------------------------


@pytest.mark.usefixtures("_write_op")
async def test_an_argument_cannot_borrow_the_run_approval_of_another_ticket(
    gateway: TestClient,
) -> None:
    approval_id = await _approve_run(_APPROVED_RUN)

    _assert_conflict(
        _write(gateway, _login(), _MISSION, work_ref=_APPROVED_RUN), _MISSION, _APPROVED_RUN
    )
    assert await _audit_rows(AuditLog.method == "DISPATCH") == []
    used = [
        row
        for row in await _audit_rows(AuditLog.method == "APPROVAL")
        if row.payload.get("run_approval_id") == str(approval_id)
        and row.payload.get("decision") == "auto-approved"
    ]
    assert used == []
    assert await _count(ApprovalRequest) == 0

    # The approval itself is good: the same write runs under its own ticket,
    # and under the gateway's ticket it waits for a person.
    assert _status(_write(gateway, _login(), _APPROVED_RUN)) == "ok"
    assert _status(_write(gateway, _login(), _APPROVED_RUN, work_ref=_APPROVED_RUN)) == "ok"
    assert _status(_write(gateway, _login(), _MISSION)) == "awaiting_approval"


@pytest.mark.usefixtures("_write_op")
async def test_the_run_approval_of_one_tenant_covers_nothing_in_another(
    gateway: TestClient,
) -> None:
    await _approve_run(_APPROVED_RUN)
    other = _login(tenant_id=_TENANT_B)

    _assert_conflict(_write(gateway, other, _MISSION, work_ref=_APPROVED_RUN), _APPROVED_RUN)
    assert _status(_write(gateway, other, _APPROVED_RUN)) == "awaiting_approval"


@pytest.mark.usefixtures("_write_op")
async def test_controls_of_call_operation_do_not_skip_the_check(gateway: TestClient) -> None:
    """The background start and the check of a call are refused the same way."""
    await _approve_run(_APPROVED_RUN)
    for extra in ({"async": True}, {"run_id": str(uuid.uuid4())}):
        answer = _write(gateway, _login(), _MISSION, work_ref=_APPROVED_RUN, **extra)
        _assert_conflict(answer, _APPROVED_RUN)
    assert await _audit_rows(AuditLog.method == "DISPATCH") == []


@pytest.mark.usefixtures("_write_op")
async def test_two_headers_with_different_ids_are_refused(gateway: TestClient) -> None:
    """A gateway that adds its header next to the client's cannot be outvoted."""
    await _approve_run(_APPROVED_RUN)
    login = _login()
    base = list(_headers(login, None, issue_session_id(login)).items())
    body = _body("call_operation", {"connector_id": _CONNECTOR_ID, "op_id": _OP_ID})
    for first, second in ((_APPROVED_RUN, _MISSION), (_MISSION, _APPROVED_RUN)):
        headers = [*base, ("Meho-Work-Ref", first), ("Meho-Work-Ref", second)]
        response = gateway.post("/mcp", json=body, headers=headers)
        assert response.status_code == 400
        assert "more than once" in response.json()["detail"]
        assert _MISSION not in response.text and _APPROVED_RUN not in response.text
    assert await _audit_rows(AuditLog.method == "DISPATCH") == []


# --- Every tool that writes the ticket id ------------------------------------

#: The tools whose ``work_ref`` is stored or bound, with arguments their
#: input check accepts.
_WRITERS: dict[str, dict[str, Any]] = {
    "call_operation": {"connector_id": _CONNECTOR_ID, "op_id": _OP_ID},
    "meho_agents_run": {"name": "some-agent", "input": "do it"},
    "meho_broadcast_announce": {"activity": "working"},
    "meho_runbook_start": {"template_slug": "some-runbook", "target": "some-target"},
    "meho_scheduler_create": {
        "kind": "cron",
        "cron_expr": "0 * * * *",
        "agent_definition_id": str(uuid.uuid4()),
        "identity_sub": "some-agent",
    },
}

#: The tools whose ``work_ref`` is only a search filter.
_FILTERS = {
    "meho_agents_list_runs",
    "meho_approvals_list",
    "meho_runbook_list_runs",
    "meho_scheduler_list",
}


def test_every_tool_with_a_work_ref_is_a_writer_or_a_filter() -> None:
    """A new tool lands on one of the two lists; ``op_class`` decides the check.

    ``op_class`` defaults to ``read``, so a write tool that forgets it would
    skip the check. It fails here first.
    """
    mcp_registry.eager_import_mcp_modules()
    found: dict[bool, set[str]] = {True: set(), False: set()}
    for name in mcp_registry.registered_tool_names():
        entry = mcp_registry.get_tool(name)
        assert entry is not None
        if "work_ref" in entry[0].inputSchema.get("properties", {}):
            found[entry[0].op_class == "read"].add(name)
    assert found == {True: _FILTERS, False: set(_WRITERS)}


@pytest.mark.parametrize("client_with_operator", [TenantRole.TENANT_ADMIN], indirect=True)
@pytest.mark.parametrize("tool", sorted(_WRITERS))
async def test_every_writer_refuses_another_ticket_id(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    tool: str,
) -> None:
    client, op = client_with_operator
    if tool == "meho_broadcast_announce":  # Refuses a person before it reads any input.
        agent = op.model_copy(update={"principal_kind": PrincipalKind.AGENT})
        app.dependency_overrides[verify_mcp_jwt_and_bind] = lambda: agent
    body = _body(tool, {**_WRITERS[tool], "work_ref": _APPROVED_RUN})
    response = post_mcp(client, body, headers={"Meho-Work-Ref": _MISSION})
    _assert_conflict(response.json(), _MISSION, _APPROVED_RUN)
    assert await _count(ScheduledTrigger) == 0
    (row,) = await _audit_rows(AuditLog.path == f"/mcp/tools/call/{tool}")
    assert (row.work_ref, row.status_code) == (_MISSION, 403)


@pytest.mark.parametrize("client_with_operator", [TenantRole.TENANT_ADMIN], indirect=True)
@pytest.mark.parametrize("tool", sorted(_FILTERS))
def test_a_search_for_another_ticket_id_is_allowed(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    tool: str,
) -> None:
    client, _op = client_with_operator
    response = post_mcp(
        client, _body(tool, {"work_ref": _APPROVED_RUN}), headers={"Meho-Work-Ref": _MISSION}
    )
    assert "error" not in response.json(), response.json()


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize("bad", ["", "   ", "a\u200bb", "x" * 257, 7, ["mission-a"], {}])
async def test_a_bad_argument_is_refused_and_does_not_fall_back_to_the_header(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    bad: Any,
) -> None:
    client, _op = client_with_operator
    body = _body("call_operation", {**_WRITERS["call_operation"], "work_ref": bad})
    response = post_mcp(client, body, headers={"Meho-Work-Ref": _MISSION})
    assert response.json()["error"]["code"] == INVALID_PARAMS
    assert await _audit_rows(AuditLog.method == "DISPATCH") == []


def test_ids_are_compared_after_cleaning() -> None:
    header = "Änderung-7"
    token = work_ref_var.set(header)
    try:
        for same in (header, f"  {header} ", unicodedata.normalize("NFD", header)):
            assert not work_ref_conflicts("write", {"work_ref": same})
        assert not work_ref_conflicts("write", {})
        assert not work_ref_conflicts("write", {"work_ref": None})
        for other in ("änderung-7", "Änderung-70", "Änderung"):
            assert work_ref_conflicts("write", {"work_ref": other})
    finally:
        work_ref_var.reset(token)
    assert not work_ref_conflicts("write", {"work_ref": "CHG-1"})


# --- One pool of connections, many logins ------------------------------------


@asynccontextmanager
async def _pool(connections: int) -> AsyncIterator[tuple[httpx.AsyncClient, set[Any]]]:
    """A client on a real socket, and the client ports MEHO saw requests from."""
    ports: set[Any] = set()

    async def _seen(scope: Any, receive: Any, send: Any) -> None:
        ports.add(scope["client"][1])
        await app(scope, receive, send)

    config = uvicorn.Config(_seen, port=0, lifespan="off", log_config=None)
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(30):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", limits=limits, timeout=60, trust_env=False
        ) as client:
            yield client, ports
    finally:
        server.should_exit = True
        await serving


@pytest.mark.usefixtures("_write_op", "gateway")
async def test_calls_of_many_logins_over_two_connections_stay_apart() -> None:
    """Each audit row carries the login, tenant, session and ticket of its own request."""
    logins = [_login(), _login("svc-other"), _login(tenant_id=_TENANT_B)]
    calls = [
        (login, f"pool-{n}-{turn}" if turn else None, issue_session_id(login))
        for turn in range(3)
        for n, login in enumerate(logins)
    ]
    body = _body("call_operation", {"connector_id": _CONNECTOR_ID, "op_id": "stub.unknown"})
    async with _pool(2) as (client, ports):
        answers = await asyncio.gather(
            *(client.post("/mcp", json=body, headers=_headers(*call)) for call in calls)
        )
    assert [answer.status_code for answer in answers] == [200] * len(calls)
    assert len(ports) == 2  # Nine requests shared two connections.

    sessions = [session for _who, _ref, session in calls]
    rows = await _audit_rows(AuditLog.agent_session_id.in_(sessions))
    got = {(r.operator_sub, r.tenant_id, r.agent_session_id, r.work_ref) for r in rows}
    want = {(login.sub, login.tenant_id, session, ref) for login, ref, session in calls}
    assert got == want


@pytest.mark.usefixtures("gateway")
async def test_a_gateway_cannot_share_one_session_id_between_logins() -> None:
    """One upstream session for many logins is refused with 404, before any call."""
    session_id = issue_session_id(_login())
    async with _pool(1) as (client, _ports):
        for other in (_login("svc-other"), _login(tenant_id=_TENANT_B)):
            answer = await client.post(
                "/mcp", json=_body("meho_status", {}), headers=_headers(other, None, session_id)
            )
            assert answer.status_code == 404
    assert await _audit_rows(AuditLog.agent_session_id == session_id) == []
