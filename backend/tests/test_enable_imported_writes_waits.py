# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, switching imported write operations on waits for an Admin's click.

* A tenant Admin's token call that switches an imported ``POST`` operation
  on (the operation PATCH with ``is_enabled=true``, or the connector
  ``enable``) answers ``202`` and switches nothing on. After a click in
  the web console the operations are on.
* When the list of write operations changed since the request was made,
  the click switches nothing on.
* Read operations (``enable-reads``) run at once, as before.
* With the switch off, every enable runs at once, as before.

Drives the production ``meho_backplane.main:app``. DB is the autouse
per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

import meho_backplane.mcp.tools.connector_admin as admin_mod
from meho_backplane.connectors.policy.enable_writes import (
    POLICY_ENABLE_WRITES_OP_ID,
    register_policy_enable_writes_operation,
)
from meho_backplane.connectors.policy.op_edit import POLICY_CHANGED_REFUSAL
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest import ReviewService

from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
    switch_on_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_TRIPLE = {"product": "gadgets", "version": "1.0", "impl_id": "gadgets-rest"}
_CONNECTOR = "gadgets-rest-1.0"
_READ = "GET:/gadgets"
_WRITE = "POST:/gadgets"


async def _setup(embedding: AsyncMock) -> None:
    """A tenant's imported connector: one read and one write, both off, in one staged group."""
    await register_policy_enable_writes_operation(embedding_service=embedding)
    async with get_sessionmaker()() as session, session.begin():
        group = OperationGroup(
            **_TRIPLE,
            tenant_id=h.TENANT,
            group_key="gadgets",
            name="Gadgets",
            when_to_use="Gadgets.",
            review_status="staged",
        )
        session.add(group)
        await session.flush()
        for op_id, method in ((_READ, "GET"), (_WRITE, "POST")):
            session.add(
                EndpointDescriptor(
                    **_TRIPLE,
                    tenant_id=h.TENANT,
                    group_id=group.id,
                    op_id=op_id,
                    source_kind="ingested",
                    method=method,
                    path="/gadgets",
                    summary=f"{method} gadgets",
                    description=f"{method} gadgets",
                    parameter_schema={},
                    response_schema={},
                    tags=[],
                    safety_level="safe" if method == "GET" else "caution",
                    requires_approval=False,
                    is_enabled=False,
                )
            )


async def _on(op_id: str) -> bool:
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).filter_by(**_TRIPLE, op_id=op_id, tenant_id=h.TENANT)
            )
        ).scalar_one()
        return bool(row.is_enabled)


def _bearer(key: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {h.token(key, sub='admin-a', platform_admin=False)}"}


def _patch_on(client: TestClient, key: Any, op_id: str) -> Any:
    return client.patch(
        f"/api/v1/connectors/{_CONNECTOR}/operations/{op_id}",
        json={"is_enabled": True},
        headers=_bearer(key),
    )


def _waits(response: Any) -> uuid.UUID:
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "awaiting_approval"
    assert body["message"].endswith("An Admin approves it in the web console.")
    return uuid.UUID(body["approval_request_id"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_token_call_to_switch_an_imported_post_on_waits_then_runs_after_a_click(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-enable-writes-op")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        request_id = _waits(_patch_on(client, key, _WRITE))
        assert not await _on(_WRITE)
        (request,) = await h.requests()
        assert request.rights_change is True
        card = request.proposed_effect["preview"]
        assert card["scope"] == "tenant"
        assert card["write_op_ids"] == [_WRITE]

        clicked = await h.console_approve(
            client, key, request_id, sub="admin-b", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
    assert await _on(_WRITE)
    assert not await _on(_READ)
    (run_row,) = await h.audit_rows("DISPATCH", POLICY_ENABLE_WRITES_OP_ID)
    assert run_row.operator_sub == "admin-b"


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_token_enable_of_the_connector_waits_then_runs_after_a_click(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-enable-writes-connector")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.post(f"/api/v1/connectors/{_CONNECTOR}/enable", headers=_bearer(key))
        request_id = _waits(asked)
        assert not await _on(_WRITE)
        assert not await _on(_READ)
        clicked = await h.console_approve(
            client, key, request_id, sub="admin-b", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
    assert await _on(_WRITE)
    assert await _on(_READ)


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_click_after_the_write_list_changed_switches_nothing_on(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-enable-writes-changed")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.post(f"/api/v1/connectors/{_CONNECTOR}/enable", headers=_bearer(key))
        request_id = _waits(asked)
        # A person in the web console switches the write on meanwhile.
        await ReviewService(h.person("admin-c", platform_admin=False)).edit_op(
            _CONNECTOR, _WRITE, tenant_id=h.TENANT, is_enabled=True, person_present=True
        )
        await h.console_approve(client, key, request_id, sub="admin-b", platform_admin=False)
    (request,) = await h.requests()
    assert POLICY_CHANGED_REFUSAL in json.dumps(request.resume_result)
    assert not await _on(_READ)


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_read_operations_are_switched_on_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-enable-writes-reads")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        reads = client.post(f"/api/v1/connectors/{_CONNECTOR}/enable-reads", headers=_bearer(key))
        assert reads.status_code == 200, reads.text
        assert reads.json()["ops_enabled"] == 1
        single = _patch_on(client, key, _READ)
        assert single.status_code == 200, single.text
    assert await _on(_READ)
    assert not await _on(_WRITE)
    assert await h.requests() == []


@pytest.mark.asyncio
async def test_with_the_switch_off_a_token_enable_runs_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-enable-writes-off")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        response = _patch_on(client, key, _WRITE)
        assert response.status_code == 200, response.text
    assert await _on(_WRITE)
    assert await h.requests() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
@pytest.mark.parametrize("tool", ["enable", "edit_op"])
async def test_the_mcp_tools_ask_too(client: TestClient, embedding: AsyncMock, tool: str) -> None:
    await _setup(embedding)
    person = h.person("admin-a", platform_admin=False, web=False)
    arguments: dict[str, Any] = {"connector_id": _CONNECTOR, "tenant_id": str(h.TENANT)}
    if tool == "enable":
        answer = await admin_mod._enable_handler(person, arguments)
    else:
        arguments.update({"op_id": _WRITE, "is_enabled": True})
        answer = await admin_mod._edit_op_handler(person, arguments)
    assert answer["status"] == "awaiting_approval", answer
    assert answer["approval_request_id"]
    assert not await _on(_WRITE)
