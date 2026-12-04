# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A call with ``reveal_secret: true`` gets values only from a console value page.

Every other such call does not run, makes no approval request, and gets one
refusal: ``status: "denied"``, the reason code ``reveal_console_only``, and
one fixed sentence with the console address. These tests check it on REST
and MCP, for a person's token, an agent and a service login, on an operation
that runs at once and on one that would wait for approval. They also check
the approval wait of a hosted agent, a copied caller, and a failed audit row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import _audit as audit_module
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.meta_tools import call_operation, call_operation_with_approval
from meho_backplane.operations.reveal_console_only import reveal_refusal_text
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    PLAIN_OP,
    READ_OP,
    SECRET_VALUE,
    register_plain_read,
    register_vault_read,
)
from tests.mcp_test_fixtures import (
    build_operator,
    isolated_registry,  # noqa: F401 -- pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 -- pytest-discovered autouse fixture
)

#: A person on the default working surface.
_PERSON = build_operator(TenantRole.OPERATOR, scopes=frozenset())

#: The three kinds of caller outside the console.
_KINDS = pytest.mark.parametrize(
    "kind",
    [PrincipalKind.USER, PrincipalKind.AGENT, PrincipalKind.SERVICE],
    ids=["person-token", "agent", "service"],
)

#: An operation that runs at once, and one that would wait for approval
#: (``vault.kv.read`` with ``reveal_secret`` waits for a second person).
_OPS = pytest.mark.parametrize(
    ("op_id", "params"),
    [(PLAIN_OP, {}), (READ_OP, {"path": "app/db"})],
    ids=["runs-at-once", "would-wait"],
)


class _Caller:
    """The operator both routes see; a test switches it."""

    operator: Operator = _PERSON


@pytest.fixture
def client() -> Iterator[TestClient]:
    _Caller.operator = _PERSON

    async def _caller() -> Operator:
        op = _Caller.operator
        structlog.contextvars.bind_contextvars(operator_sub=op.sub, tenant_id=str(op.tenant_id))
        return op

    app.dependency_overrides[verify_jwt_and_bind] = _caller
    app.dependency_overrides[verify_mcp_jwt_and_bind] = _caller
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


@pytest.fixture
async def reads(client: TestClient) -> AsyncIterator[None]:
    """The two stand-in operations, registered after the app started."""
    clear_registry()
    reset_dispatcher_caches()
    await register_vault_read()
    await register_plain_read()
    yield
    clear_registry()
    reset_dispatcher_caches()


def _as(kind: PrincipalKind) -> Operator:
    return _PERSON.model_copy(update={"principal_kind": kind, "sub": f"{kind.value}-caller"})


async def _rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.path == op_id)
        return list((await session.scalars(query)).all())


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.scalars(select(ApprovalRequest))).all())


async def _assert_refused_once(answer: dict[str, Any], op_id: str) -> None:
    """*answer* is the refusal; nothing ran, nothing waits, one audit row with no value."""
    assert answer["status"] == "denied", answer
    assert answer["error"] == f"denied: {reveal_refusal_text()}"
    assert answer["extras"]["reason_code"] == "reveal_console_only"
    assert answer.get("result") is None
    assert SECRET_VALUE not in str(answer)
    assert await _requests() == []
    (row,) = await _rows(op_id)
    assert row.payload["result_status"] == "denied"
    assert row.payload["reveal_secret"] is True
    assert SECRET_VALUE not in str(row.payload)
    assert row.raw_payload is None


@_KINDS
@_OPS
@pytest.mark.usefixtures("reads")
async def test_a_rest_call_with_reveal_secret_is_refused(
    client: TestClient, kind: PrincipalKind, op_id: str, params: dict[str, Any]
) -> None:
    _Caller.operator = _as(kind)

    response = client.post(
        "/api/v1/operations/call",
        json={
            "connector_id": CONNECTOR_ID,
            "op_id": op_id,
            "params": {**params, "reveal_secret": True},
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") != "no-store"
    await _assert_refused_once(response.json(), op_id)


@_KINDS
@_OPS
@pytest.mark.usefixtures("reads")
async def test_an_mcp_call_with_reveal_secret_is_refused(
    client: TestClient, kind: PrincipalKind, op_id: str, params: dict[str, Any]
) -> None:
    _Caller.operator = _as(kind).model_copy(update={"scopes": frozenset()})

    response = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "call_operation",
                "arguments": {
                    "connector_id": CONNECTOR_ID,
                    "op_id": op_id,
                    "params": {**params, "reveal_secret": True},
                },
            },
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") != "no-store"
    await _assert_refused_once(response.json()["result"]["structuredContent"], op_id)


@pytest.mark.usefixtures("reads")
async def test_a_call_without_reveal_secret_runs_as_before(client: TestClient) -> None:
    response = client.post(
        "/api/v1/operations/call",
        json={"connector_id": CONNECTOR_ID, "op_id": PLAIN_OP, "params": {}},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok", response.text
    assert SECRET_VALUE not in response.text


@pytest.mark.usefixtures("reads")
async def test_a_console_value_page_gets_the_value() -> None:
    in_console = _PERSON.model_copy(update={"web_session": True})

    answer = await call_operation(
        in_console,
        {"connector_id": CONNECTOR_ID, "op_id": PLAIN_OP, "params": {"reveal_secret": True}},
        console_value_page=True,
    )

    assert answer["status"] == "ok", answer
    assert SECRET_VALUE in str(answer["result"])


@pytest.mark.parametrize(
    "caller",
    ["copied-console-caller", "hosted-agent-run-on-a-value-page", "service-on-a-value-page"],
)
@pytest.mark.usefixtures("reads")
async def test_a_copied_or_acting_caller_is_refused(caller: str) -> None:
    """A copy of a console caller without the mark, or an agent that acts, gets no value."""
    in_console = _PERSON.model_copy(update={"web_session": True})
    arguments = {"connector_id": CONNECTOR_ID, "op_id": PLAIN_OP, "params": {"reveal_secret": True}}

    if caller == "copied-console-caller":
        answer = await call_operation(in_console.model_copy(), arguments)
    elif caller == "hosted-agent-run-on-a-value-page":
        with actor_delegation("agent:planner"):
            answer = await call_operation(in_console, arguments, console_value_page=True)
    else:
        service = in_console.model_copy(update={"principal_kind": PrincipalKind.SERVICE})
        answer = await call_operation(service, arguments, console_value_page=True)

    await _assert_refused_once(answer, PLAIN_OP)


@pytest.mark.usefixtures("reads")
async def test_the_approval_wait_of_a_hosted_agent_is_refused() -> None:
    """The agent waiter sends the call again after an approval: it gets no value."""
    arguments = {"connector_id": CONNECTOR_ID, "op_id": PLAIN_OP, "params": {"reveal_secret": True}}

    with actor_delegation("agent:planner"):
        answer = await call_operation_with_approval(_PERSON, arguments)

    await _assert_refused_once(answer, PLAIN_OP)


@pytest.mark.usefixtures("reads")
async def test_a_failed_audit_save_gives_the_audit_failure_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal leaves only after its audit row is saved."""

    async def _fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(audit_module, "write_audit_row", _fail)

    result = await dispatch(
        operator=_PERSON,
        connector_id=CONNECTOR_ID,
        op_id=PLAIN_OP,
        target=None,
        params={"reveal_secret": True},
    )

    assert result.status == "error"
    assert (result.error or "").startswith("audit_commit_failed:")
    assert result.extras["execution_outcome"] == "not_started"
    assert result.extras["retry"] is True
    assert reveal_refusal_text() not in (result.error or "")
    assert SECRET_VALUE not in result.model_dump_json()
