# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A token call with ``reveal_secret`` gets a link to the web console, never a value.

MEHO shows secret values only in the web console. These tests check, on
REST ``POST /api/v1/operations/call`` and on MCP ``call_operation``:

* a person's call with ``reveal_secret: true`` does not run and makes no
  approval request, at a level that would run at once and at one that
  would wait. The answer has no value, the fixed sentence and the link;
* the link opens the console's Operations page with the connector, the
  operation and the target filled in, and holds no parameter value;
* the answer does not say ``Cache-Control: no-store``: it holds no value;
* each such call writes one audit row, with no value;
* a call without ``reveal_secret`` returns the same body as before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations.reveal_in_console import REVEAL_IN_CONSOLE_TEXT
from meho_backplane.settings import get_settings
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

#: A person with a token, on the default MCP working surface.
_PERSON = build_operator(TenantRole.OPERATOR, scopes=frozenset())

#: ``vault.kv.read`` with ``reveal_secret`` would wait for approval; the
#: plain read would run at once.
_LEVELS = pytest.mark.parametrize("op_id", [READ_OP, PLAIN_OP], ids=["would-wait", "at-once"])


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The app, with every REST and MCP call made by :data:`_PERSON`."""

    async def _person() -> Operator:
        structlog.contextvars.bind_contextvars(
            operator_sub=_PERSON.sub, tenant_id=str(_PERSON.tenant_id)
        )
        return _PERSON

    app.dependency_overrides[verify_jwt_and_bind] = _person
    app.dependency_overrides[verify_mcp_jwt_and_bind] = _person
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


@pytest.fixture
async def vault_ops(client: TestClient) -> AsyncIterator[None]:
    clear_registry()
    reset_dispatcher_caches()
    await register_vault_read()
    await register_plain_read()
    yield
    clear_registry()
    reset_dispatcher_caches()


def _params(op_id: str, *, reveal: bool) -> dict[str, Any]:
    params: dict[str, Any] = {"path": "app/db"} if op_id == READ_OP else {}
    if reveal:
        params["reveal_secret"] = True
    return params


def _rest_call(client: TestClient, op_id: str, *, reveal: bool) -> Any:
    return client.post(
        "/api/v1/operations/call",
        json={
            "connector_id": CONNECTOR_ID,
            "op_id": op_id,
            "params": _params(op_id, reveal=reveal),
        },
    )


def _mcp_call(client: TestClient, op_id: str, *, reveal: bool) -> Any:
    arguments = {
        "connector_id": CONNECTOR_ID,
        "op_id": op_id,
        "params": _params(op_id, reveal=reveal),
    }
    return post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "call_operation", "arguments": arguments},
        },
    )


async def _count(model: type[Any]) -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _audit_rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.method == "DISPATCH", AuditLog.path == op_id)
        return list((await session.execute(query)).scalars().all())


def _assert_link_answer(response: Any, body: dict[str, Any], op_id: str) -> None:
    assert body["status"] == "denied", body
    assert body["result"] is None
    link = body["extras"]["console_link"]
    base = get_settings().backplane_url.rstrip("/")
    assert link == f"{base}/ui/operations?connector_id={CONNECTOR_ID}&op={op_id}"
    assert body["extras"]["reveal"] == "console_only"
    assert body["error"] == f"denied: {REVEAL_IN_CONSOLE_TEXT} {link}"
    assert "app/db" not in link
    assert SECRET_VALUE not in response.text
    assert response.headers.get("cache-control") != "no-store"
    assert "pragma" not in response.headers


async def _assert_ran_nothing(op_id: str) -> None:
    assert await _count(ApprovalRequest) == 0
    (row,) = await _audit_rows(op_id)
    assert row.payload["result_status"] == "denied"
    assert row.payload["reveal_secret"] is True
    assert row.raw_payload is None


@_LEVELS
@pytest.mark.usefixtures("vault_ops")
async def test_rest_reveal_gets_the_link_and_runs_nothing(client: TestClient, op_id: str) -> None:
    response = _rest_call(client, op_id, reveal=True)

    assert response.status_code == 200, response.text
    _assert_link_answer(response, response.json(), op_id)
    await _assert_ran_nothing(op_id)


@_LEVELS
@pytest.mark.usefixtures("vault_ops")
async def test_mcp_reveal_gets_the_same_answer(client: TestClient, op_id: str) -> None:
    rest = _rest_call(client, op_id, reveal=True).json()
    response = _mcp_call(client, op_id, reveal=True)

    assert response.status_code == 200, response.text
    body = response.json()["result"]["structuredContent"]
    _assert_link_answer(response, body, op_id)
    for key in ("status", "result", "error"):
        assert body[key] == rest[key]
    for key in ("reveal", "console_link", "reason_code", "error_code"):
        assert body["extras"][key] == rest["extras"][key]
    # One row per call: the REST call and the MCP call.
    assert len(await _audit_rows(op_id)) == 2


@pytest.mark.usefixtures("vault_ops")
async def test_a_call_without_reveal_returns_the_same_body_as_before(client: TestClient) -> None:
    """The same fields, the placeholder for each value, no link and no sentence."""
    rest = _rest_call(client, READ_OP, reveal=False)
    mcp = _mcp_call(client, READ_OP, reveal=False)

    assert rest.status_code == 200, rest.text
    body = rest.json()
    assert body["status"] == "ok", body
    hidden = "[REDACTED:secret_value]"
    assert body["result"] == {"data": {"password": hidden, "username": hidden}, "version": 1}
    assert "console_link" not in body["extras"]
    assert "reveal" not in body["extras"]
    assert REVEAL_IN_CONSOLE_TEXT not in rest.text
    assert mcp.json()["result"]["structuredContent"]["result"] == body["result"]
    assert await _count(ApprovalRequest) == 0
