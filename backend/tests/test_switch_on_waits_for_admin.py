# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A switch-on by a caller that is not a person in the web console waits for an Admin.

* A service login, a person's token (the CLI, REST, MCP) and an agent ask
  for the switch-on of an operation, a connector or a tenant setting; it
  waits with ``policy.switch_on`` and nothing is on. After an Admin's
  approval it is on; after a rejection it stays off.
* A person in the web console switches on at once. Switching off runs at
  once for everyone.
* A tenant Admin approves a switch-on for the tenant; only a platform
  admin approves one for the whole install. The asker does not approve
  their own request.
* The switch rows of the audit log name the kind of caller and the
  approval request.

Drives the production ``meho_backplane.main:app``. DB is the autouse
per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import update

from meho_backplane.auth.operator import PrincipalKind, TenantRole
from meho_backplane.connectors.policy.switch_on import (
    SWITCH_ON_CHANGED,
    SWITCH_ON_NEEDS_APPROVAL,
    SWITCH_ON_OP_ID,
    SwitchOnChangedError,
    ask_switch_on,
    policy_switch_on,
    switch_on_card,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    EndpointDescriptor,
    OperationGroup,
)
from meho_backplane.mcp.tools.connector_admin import _edit_op_handler, _enable_handler
from meho_backplane.operations.approval_queue import (
    ApprovalError,
    ApprovalRoleFloorError,
    reject_request,
)
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.tenant_operation_settings import set_operation_setting

from . import _install_limits_helpers as h
from . import _switch_on_helpers as s
from ._install_limits_helpers import client_fixture, embedding_fixture
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import _empty_connector_registry, _isolated_jwks_cache, _settings_env

#: The shared fixtures this module uses; pytest finds them by these names.
__all__ = [
    "_empty_connector_registry",
    "_isolated_jwks_cache",
    "_settings_env",
    "client_fixture",
    "embedding_fixture",
]

# ---------------------------------------------------------------------------
# A service login and a person's token ask; an Admin approves or rejects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_logins_operation_switch_on_waits_then_is_on_after_approval(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-service-op")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
            json={"is_enabled": True, "reason": "set up by the agent"},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
        request_id = s.waits(asked, ops=1)
        assert "An Admin of the tenant approves it" in asked.json()["message"]
        assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.stop"] is False
        request = await s.request(request_id)
        assert request.op_id == SWITCH_ON_OP_ID
        card = request.proposed_effect["preview"]
        assert card["what"] == "operation"
        assert card["connector_id"] == s.IMPORT
        assert card["op_id"] == "swon.vm.stop"
        assert (card["scope"], card["scope_tenant_id"]) == ("tenant", str(h.TENANT))
        assert (card["ops_switched_on"], card["highest_risk_level"]) == (1, "dangerous")
        assert card["groups"] == ["vm"]
        assert card["requested_by"] == "service_agent"

        clicked = await h.console_approve(
            client, key, request_id, sub="admin-b", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.stop"] is True
    (row,) = await s.switch_rows("meho_connector_edit_op")
    assert row.operator_sub == "admin-b"
    assert row.payload["is_enabled_set_to"] is True
    assert row.payload["caller_kind"] == "service_agent"
    assert row.payload["approval_request_id"] == str(request_id)
    assert row.payload["reason"] == "set up by the agent"


@pytest.mark.asyncio
async def test_a_persons_token_connector_switch_on_waits_and_stays_off_after_rejection(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-token-enable")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.post(
            f"/api/v1/connectors/{s.IMPORT}/enable", headers=s.headers(s.token(key))
        )
    request_id = s.waits(asked, ops=3)
    card = (await s.request(request_id)).proposed_effect["preview"]
    assert card["groups_turned_on"] == ["vm"]
    assert card["highest_risk_level"] == "dangerous"
    assert card["requested_by"] == "personal_agent"
    async with get_sessionmaker()() as session:
        await reject_request(session, request_id, operator=h.person("admin-b"), reason="not now")
        await session.commit()
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await s.switch_rows("meho_connector_enable") == []


@pytest.mark.asyncio
async def test_a_service_logins_tenant_group_setting_waits_then_an_admin_approves_it(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-tenant-group")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/vm",
            json={"enabled": True},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    request_id = s.waits(asked, ops=3)
    assert await s.tenant_settings() == {}
    card = (await s.request(request_id)).proposed_effect["preview"]
    assert (card["what"], card["scope"], card["group_key"]) == ("tenant_group", "tenant", "vm")
    # A tenant Admin approves it on the command line (no web session).
    await h.approve(request_id, h.person("admin-b", platform_admin=False, web=False))
    assert set((await s.tenant_settings()).values()) == {True}
    (row,) = await s.switch_rows("meho_connector_tenant_setting")
    assert row.payload["caller_kind"] == "service_agent"
    assert row.payload["approval_request_id"] == str(request_id)


@pytest.mark.asyncio
async def test_switching_off_and_a_switch_on_of_what_is_on_run_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    await ReviewService(h.person("admin-a")).edit_op(
        s.IMPORT, "swon.vm.list", tenant_id=h.TENANT, is_enabled=True
    )
    key = make_rsa_keypair("kid-swon-off")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = s.token(key, kind="service", sub="svc-a")
        again = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.list",
            json={"is_enabled": True},
            headers=s.headers(bearer),
        )
        off = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.list",
            json={"is_enabled": False},
            headers=s.headers(bearer),
        )
    assert again.status_code == 200, again.text
    assert off.status_code == 200, off.text
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.list"] is False
    assert await h.requests() == []
    rows = await s.switch_rows("meho_connector_edit_op")
    assert [(r.payload["caller_kind"], r.payload["approval_request_id"]) for r in rows] == [
        ("person", None),
        ("service_agent", None),
        ("service_agent", None),
    ]


@pytest.mark.asyncio
async def test_a_switch_on_with_other_fields_from_a_token_is_refused(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-mixed")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        mixed = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
            json={"is_enabled": True, "custom_description": "Stops the VM."},
            headers=s.headers(s.token(key)),
        )
    assert mixed.status_code == 400, mixed.text
    assert "switch_on_alone" in mixed.text
    assert await h.requests() == []


# ---------------------------------------------------------------------------
# A person in the web console, MCP, an agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_person_in_the_web_console_switches_on_at_once(embedding: AsyncMock) -> None:
    await s.setup(embedding)
    person = h.person("admin-a", platform_admin=False)
    params = {"what": "connector", "connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}
    assert await switch_on_card(person, params) is None
    await ReviewService(person).enable_connector(s.IMPORT, tenant_id=h.TENANT)
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {True}
    (row,) = await s.switch_rows("meho_connector_enable")
    assert (row.payload["caller_kind"], row.payload["approval_request_id"]) == ("person", None)


@pytest.mark.asyncio
async def test_mcp_switch_on_with_a_persons_token_waits(embedding: AsyncMock) -> None:
    await s.setup(embedding)
    person = s.login("admin-a", PrincipalKind.USER)
    answer = await _edit_op_handler(
        person,
        {
            "connector_id": s.IMPORT,
            "op_id": "swon.vm.restart",
            "tenant_id": str(h.TENANT),
            "is_enabled": True,
        },
    )
    assert set(answer) == {"connector_id", "op_id", "status", "approval_request_id", "message"}
    assert answer["status"] == "awaiting_approval"
    assert answer["approval_request_id"] in answer["message"]
    card = (await s.request(uuid.UUID(answer["approval_request_id"]))).proposed_effect["preview"]
    assert card["requested_by"] == "personal_agent"
    assert (card["ops_switched_on"], card["highest_risk_level"]) == (1, "caution")
    assert card["op_ids"] == ["swon.vm.restart"]
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.restart"] is False


@pytest.mark.asyncio
async def test_a_switch_on_for_the_install_waits_for_a_platform_admin(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.product == "swbi")
            .values(review_status="disabled")
        )
    asker = s.login("platform-a", PrincipalKind.SERVICE).model_copy(update={"platform_admin": True})
    answer = await _enable_handler(asker, {"connector_id": s.BUILTIN, "tenant_id": None})
    assert answer["status"] == "awaiting_approval"
    assert "A platform admin approves it" in answer["message"]
    request_id = uuid.UUID(answer["approval_request_id"])
    card = (await s.request(request_id)).proposed_effect["preview"]
    assert (card["scope"], card["scope_tenant_id"]) == ("install", None)

    with pytest.raises(ApprovalRoleFloorError):
        await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert set((await s.enabled("swbi", tenant=None)).values()) == {False}
    await h.approve(request_id, h.person("platform-b", platform_admin=True))
    assert set((await s.enabled("swbi", tenant=None)).values()) == {True}


@pytest.mark.asyncio
async def test_an_agent_asks_with_call_operation_and_waits(embedding: AsyncMock) -> None:
    await s.setup(embedding)
    agent = s.login("agent-a", PrincipalKind.AGENT, role=TenantRole.OPERATOR)
    result = await ask_switch_on(
        agent,
        {
            "what": "operation",
            "connector_id": s.IMPORT,
            "op_id": "swon.vm.list",
            "tenant_id": str(h.TENANT),
        },
    )
    assert result["status"] == "awaiting_approval", result
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    card = (await s.request(request_id)).proposed_effect["preview"]
    assert card["requested_by"] == "service_agent"
    with pytest.raises(ApprovalError):
        await h.approve(request_id, s.login("agent-b", PrincipalKind.AGENT))
    await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.list"] is True


# ---------------------------------------------------------------------------
# Who approves, and the approved run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_service_login_that_asked_does_not_approve_its_own_switch_on(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    asker = s.login("svc-a", PrincipalKind.SERVICE)
    params = {"what": "connector", "connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}
    result = await ask_switch_on(asker, params)
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    with pytest.raises(ApprovalError):
        await h.approve(request_id, asker)
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}


@pytest.mark.asyncio
async def test_the_approved_run_refuses_when_what_it_turns_on_changed(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    asker = s.login("svc-a", PrincipalKind.SERVICE)
    params = {"what": "connector", "connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}
    result = await ask_switch_on(asker, params)
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    # A person switches one operation on in the web console while the request waits.
    await ReviewService(h.person("admin-c")).edit_op(
        s.IMPORT, "swon.vm.list", tenant_id=h.TENANT, is_enabled=True
    )
    ran = await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert SWITCH_ON_CHANGED in str(ran)
    enabled = await s.enabled("swon", tenant=h.TENANT)
    assert (enabled["swon.vm.restart"], enabled["swon.vm.stop"]) == (False, False)


@pytest.mark.asyncio
async def test_the_handler_without_an_approval_refuses_a_call_that_turns_something_on(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    params = {"what": "connector", "connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}
    with pytest.raises(SwitchOnChangedError, match="waits for an Admin's approval"):
        await policy_switch_on(s.login("svc-a", PrincipalKind.SERVICE), None, params)
    assert SWITCH_ON_NEEDS_APPROVAL.startswith("This call turns something on")
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await s.switch_rows("meho_connector_enable") == []


# ---------------------------------------------------------------------------
# Edge cases: unknown names, back to the install default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unknown_connector_or_operation_answers_404_and_makes_no_request(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-unknown")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = s.token(key, kind="service", sub="svc-a")
        no_connector = client.post(
            "/api/v1/connectors/nothere-1.x/enable", headers=s.headers(bearer)
        )
        no_op = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.nothere",
            json={"is_enabled": True},
            headers=s.headers(bearer),
        )
        no_group = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/nothere",
            json={"enabled": True},
            headers=s.headers(bearer),
        )
    assert [no_connector.status_code, no_op.status_code, no_group.status_code] == [404, 404, 404]
    assert await h.requests() == []


@pytest.mark.asyncio
async def test_back_to_the_install_default_waits_when_it_turns_an_operation_on(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == "swbi.vm.list")
            .values(is_enabled=True)
        )
    await set_operation_setting(
        h.person("admin-a"),
        tenant_id=h.TENANT,
        connector_id=s.BUILTIN,
        op_id="swbi.vm.list",
        enabled=False,
    )
    key = make_rsa_keypair("kid-swon-default")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/operations/swbi.vm.list",
            json={"enabled": None},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    s.waits(asked, ops=1)
    assert await s.tenant_settings() == {"swbi.vm.list": False}
