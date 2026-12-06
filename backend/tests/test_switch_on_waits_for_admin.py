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

import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.policy.switch_on import (
    SWITCH_ON_CHANGED,
    SWITCH_ON_NEEDS_APPROVAL,
    SWITCH_ON_OP_ID,
    ask_switch_on,
    policy_switch_on,
    register_switch_on_operation,
    switch_on_card,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
    OperationGroup,
    TenantOperationSetting,
)
from meho_backplane.mcp.tools.connector_admin import _edit_op_handler, _enable_handler
from meho_backplane.operations.approval_queue import (
    ApprovalError,
    ApprovalRoleFloorError,
    reject_request,
)
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.tenant_operation_settings import set_operation_setting
from meho_backplane.operations.typed_register import register_typed_operation

from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

#: A connector the tenant imported: its own rows, staged and off.
_IMPORT = "swon-1.x"
#: A built-in connector only: rows shared by the install, off.
_BUILTIN = "swbi-1.x"
_OPS = (("vm.list", "safe"), ("vm.restart", "caution"), ("vm.stop", "dangerous"))


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ran": True}


async def _tenant_import() -> None:
    """Copy the built-in ``swon`` rows into the tenant: staged group, operations off."""
    async with get_sessionmaker()() as session, session.begin():
        group = (
            await session.execute(select(OperationGroup).where(OperationGroup.product == "swon"))
        ).scalar_one()
        copy = OperationGroup(
            tenant_id=h.TENANT,
            product="swon",
            version="1.x",
            impl_id="swon",
            group_key=group.group_key,
            name=group.name,
            when_to_use=group.when_to_use,
            review_status="staged",
        )
        session.add(copy)
        await session.flush()
        rows = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.product == "swon")
            )
        ).scalars()
        for row in list(rows):
            columns = {
                attr.key: getattr(row, attr.key)
                for attr in EndpointDescriptor.__mapper__.column_attrs
                if attr.key not in {"id", "tenant_id", "group_id", "is_enabled"}
            }
            session.add(
                EndpointDescriptor(
                    **columns, tenant_id=h.TENANT, group_id=copy.id, is_enabled=False
                )
            )


async def _setup(embedding: AsyncMock) -> None:
    await register_switch_on_operation(embedding_service=embedding)
    for product in ("swon", "swbi"):
        for name, level in _OPS:
            await register_typed_operation(
                product=product,
                version="1.x",
                impl_id=product,
                op_id=f"{product}.{name}",
                handler=_handler,
                summary="Fixture operation.",
                description="Fixture operation.",
                parameter_schema={"type": "object", "properties": {}},
                group_key="vm",
                when_to_use="Fixture group.",
                safety_level=level,
                embedding_service=embedding,
            )
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product.in_(("swon", "swbi")))
            .values(is_enabled=False)
        )
    await _tenant_import()


async def _enabled(product: str, *, tenant: uuid.UUID | None) -> dict[str, bool]:
    async with get_sessionmaker()() as session:
        stmt = select(EndpointDescriptor.op_id, EndpointDescriptor.is_enabled).where(
            EndpointDescriptor.product == product
        )
        stmt = stmt.where(
            EndpointDescriptor.tenant_id.is_(None)
            if tenant is None
            else EndpointDescriptor.tenant_id == tenant
        )
        return dict((await session.execute(stmt)).tuples().all())


async def _tenant_settings() -> dict[str, bool]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(TenantOperationSetting.op_id, TenantOperationSetting.enabled)
        )
        return dict(rows.tuples().all())


async def _switch_rows(path: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(AuditLog).where(AuditLog.path == path).order_by(AuditLog.occurred_at)
        )
        return list(rows.scalars())


def _token(key: Any, *, kind: str = "user", sub: str = "admin-a", **claims: Any) -> str:
    claims.setdefault("platform_admin", False)
    return h.token(key, sub=sub, principal_kind=kind, **claims)


def _headers(bearer: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bearer}"}


def _waits(response: Any, *, ops: int) -> uuid.UUID:
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "awaiting_approval"
    assert body["matched_operations"] == ops
    assert body["changed_operations"] == 0
    request_id = uuid.UUID(body["approval_request_id"])
    assert str(request_id) in body["message"]
    return request_id


def _login(
    sub: str, kind: PrincipalKind, *, role: TenantRole = TenantRole.TENANT_ADMIN
) -> Operator:
    return Operator(
        sub=sub,
        tenant_id=h.TENANT,
        tenant_role=role,
        principal_kind=kind,
        platform_admin=False,
        raw_jwt="header.payload.signature",
        runner_id=uuid.uuid4() if kind is PrincipalKind.RUNNER else None,
        token_checked=kind is PrincipalKind.USER,
        acr="1",
        auth_time=int(time.time()),
    )


async def _request(request_id: uuid.UUID) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id))
        ).scalar_one()


# ---------------------------------------------------------------------------
# A service login and a person's token ask; an Admin approves or rejects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_logins_operation_switch_on_waits_then_is_on_after_approval(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-swon-service-op")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.patch(
            f"/api/v1/connectors/{_IMPORT}/operations/swon.vm.stop",
            json={"is_enabled": True, "reason": "set up by the agent"},
            headers=_headers(_token(key, kind="service", sub="svc-a")),
        )
        request_id = _waits(asked, ops=1)
        assert "An Admin of the tenant approves it" in asked.json()["message"]
        assert (await _enabled("swon", tenant=h.TENANT))["swon.vm.stop"] is False
        request = await _request(request_id)
        assert request.op_id == SWITCH_ON_OP_ID
        card = request.proposed_effect["preview"]
        assert card["what"] == "operation"
        assert card["connector_id"] == _IMPORT
        assert card["op_id"] == "swon.vm.stop"
        assert (card["scope"], card["same_tenant"]) == ("tenant", True)
        assert (card["ops_switched_on"], card["highest_risk_level"]) == (1, "dangerous")
        assert card["groups"] == ["vm"]
        assert card["requested_by"] == "service_agent"

        clicked = await h.console_approve(
            client, key, request_id, sub="admin-b", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
    assert (await _enabled("swon", tenant=h.TENANT))["swon.vm.stop"] is True
    (row,) = await _switch_rows("meho_connector_edit_op")
    assert row.operator_sub == "admin-b"
    assert row.payload["is_enabled_set_to"] is True
    assert row.payload["caller_kind"] == "service_agent"
    assert row.payload["approval_request_id"] == str(request_id)
    assert row.payload["reason"] == "set up by the agent"


@pytest.mark.asyncio
async def test_a_persons_token_connector_switch_on_waits_and_stays_off_after_rejection(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-swon-token-enable")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.post(f"/api/v1/connectors/{_IMPORT}/enable", headers=_headers(_token(key)))
    request_id = _waits(asked, ops=3)
    card = (await _request(request_id)).proposed_effect["preview"]
    assert card["groups_turned_on"] == ["vm"]
    assert card["highest_risk_level"] == "dangerous"
    assert card["requested_by"] == "personal_agent"
    async with get_sessionmaker()() as session:
        await reject_request(session, request_id, operator=h.person("admin-b"), reason="not now")
        await session.commit()
    assert set((await _enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await _switch_rows("meho_connector_enable") == []


@pytest.mark.asyncio
async def test_a_service_logins_tenant_group_setting_waits_then_an_admin_approves_it(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-swon-tenant-group")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.put(
            f"/api/v1/connectors/{_BUILTIN}/tenant-settings/groups/vm",
            json={"enabled": True},
            headers=_headers(_token(key, kind="service", sub="svc-a")),
        )
    request_id = _waits(asked, ops=3)
    assert await _tenant_settings() == {}
    card = (await _request(request_id)).proposed_effect["preview"]
    assert (card["what"], card["scope"], card["group_key"]) == ("tenant_group", "tenant", "vm")
    # A tenant Admin approves it on the command line (no web session).
    await h.approve(request_id, h.person("admin-b", platform_admin=False, web=False))
    assert set((await _tenant_settings()).values()) == {True}
    (row,) = await _switch_rows("meho_connector_tenant_setting")
    assert row.payload["caller_kind"] == "service_agent"
    assert row.payload["approval_request_id"] == str(request_id)


@pytest.mark.asyncio
async def test_switching_off_and_a_switch_on_of_what_is_on_run_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    await ReviewService(h.person("admin-a")).edit_op(
        _IMPORT, "swon.vm.list", tenant_id=h.TENANT, is_enabled=True
    )
    key = make_rsa_keypair("kid-swon-off")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = _token(key, kind="service", sub="svc-a")
        again = client.patch(
            f"/api/v1/connectors/{_IMPORT}/operations/swon.vm.list",
            json={"is_enabled": True},
            headers=_headers(bearer),
        )
        off = client.patch(
            f"/api/v1/connectors/{_IMPORT}/operations/swon.vm.list",
            json={"is_enabled": False},
            headers=_headers(bearer),
        )
    assert again.status_code == 200, again.text
    assert off.status_code == 200, off.text
    assert (await _enabled("swon", tenant=h.TENANT))["swon.vm.list"] is False
    assert await h.requests() == []
    rows = await _switch_rows("meho_connector_edit_op")
    assert [(r.payload["caller_kind"], r.payload["approval_request_id"]) for r in rows] == [
        ("person", None),
        ("service_agent", None),
        ("service_agent", None),
    ]


@pytest.mark.asyncio
async def test_a_switch_on_with_other_fields_from_a_token_is_refused(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-swon-mixed")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        mixed = client.patch(
            f"/api/v1/connectors/{_IMPORT}/operations/swon.vm.stop",
            json={"is_enabled": True, "custom_description": "Stops the VM."},
            headers=_headers(_token(key)),
        )
    assert mixed.status_code == 400, mixed.text
    assert "switch_on_alone" in mixed.text
    assert await h.requests() == []


# ---------------------------------------------------------------------------
# A person in the web console, MCP, an agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_person_in_the_web_console_switches_on_at_once(embedding: AsyncMock) -> None:
    await _setup(embedding)
    person = h.person("admin-a", platform_admin=False)
    params = {"what": "connector", "connector_id": _IMPORT, "tenant_id": str(h.TENANT)}
    assert await switch_on_card(person, params) is None
    await ReviewService(person).enable_connector(_IMPORT, tenant_id=h.TENANT)
    assert set((await _enabled("swon", tenant=h.TENANT)).values()) == {True}
    (row,) = await _switch_rows("meho_connector_enable")
    assert (row.payload["caller_kind"], row.payload["approval_request_id"]) == ("person", None)


@pytest.mark.asyncio
async def test_mcp_switch_on_with_a_persons_token_waits(embedding: AsyncMock) -> None:
    await _setup(embedding)
    person = _login("admin-a", PrincipalKind.USER)
    answer = await _edit_op_handler(
        person,
        {
            "connector_id": _IMPORT,
            "op_id": "swon.vm.restart",
            "tenant_id": str(h.TENANT),
            "is_enabled": True,
        },
    )
    assert set(answer) == {"connector_id", "op_id", "status", "approval_request_id", "message"}
    assert answer["status"] == "awaiting_approval"
    assert answer["approval_request_id"] in answer["message"]
    card = (await _request(uuid.UUID(answer["approval_request_id"]))).proposed_effect["preview"]
    assert card["requested_by"] == "personal_agent"
    assert (card["ops_switched_on"], card["highest_risk_level"]) == (1, "caution")
    assert card["op_ids"] == ["swon.vm.restart"]
    assert (await _enabled("swon", tenant=h.TENANT))["swon.vm.restart"] is False


@pytest.mark.asyncio
async def test_a_switch_on_for_the_install_waits_for_a_platform_admin(
    embedding: AsyncMock,
) -> None:
    await _setup(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.product == "swbi")
            .values(review_status="disabled")
        )
    asker = _login("platform-a", PrincipalKind.SERVICE).model_copy(update={"platform_admin": True})
    answer = await _enable_handler(asker, {"connector_id": _BUILTIN, "tenant_id": None})
    assert answer["status"] == "awaiting_approval"
    assert "A platform admin approves it" in answer["message"]
    request_id = uuid.UUID(answer["approval_request_id"])
    card = (await _request(request_id)).proposed_effect["preview"]
    assert (card["scope"], card["scope_tenant_id"]) == ("install", None)

    with pytest.raises(ApprovalRoleFloorError):
        await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert set((await _enabled("swbi", tenant=None)).values()) == {False}
    await h.approve(request_id, h.person("platform-b", platform_admin=True))
    assert set((await _enabled("swbi", tenant=None)).values()) == {True}


@pytest.mark.asyncio
async def test_an_agent_asks_with_call_operation_and_waits(embedding: AsyncMock) -> None:
    await _setup(embedding)
    agent = _login("agent-a", PrincipalKind.AGENT, role=TenantRole.OPERATOR)
    result = await ask_switch_on(
        agent,
        {
            "what": "operation",
            "connector_id": _IMPORT,
            "op_id": "swon.vm.list",
            "tenant_id": str(h.TENANT),
        },
    )
    assert result["status"] == "awaiting_approval", result
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    card = (await _request(request_id)).proposed_effect["preview"]
    assert card["requested_by"] == "service_agent"
    with pytest.raises(ApprovalError):
        await h.approve(request_id, _login("agent-b", PrincipalKind.AGENT))
    await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert (await _enabled("swon", tenant=h.TENANT))["swon.vm.list"] is True


# ---------------------------------------------------------------------------
# Who approves, and the approved run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_service_login_that_asked_does_not_approve_its_own_switch_on(
    embedding: AsyncMock,
) -> None:
    await _setup(embedding)
    asker = _login("svc-a", PrincipalKind.SERVICE)
    params = {"what": "connector", "connector_id": _IMPORT, "tenant_id": str(h.TENANT)}
    result = await ask_switch_on(asker, params)
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    with pytest.raises(ApprovalError):
        await h.approve(request_id, asker)
    assert set((await _enabled("swon", tenant=h.TENANT)).values()) == {False}


@pytest.mark.asyncio
async def test_the_approved_run_refuses_when_what_it_turns_on_changed(
    embedding: AsyncMock,
) -> None:
    await _setup(embedding)
    asker = _login("svc-a", PrincipalKind.SERVICE)
    params = {"what": "connector", "connector_id": _IMPORT, "tenant_id": str(h.TENANT)}
    result = await ask_switch_on(asker, params)
    request_id = uuid.UUID(str(result["extras"]["approval_request_id"]))
    # A person switches one operation on in the web console while the request waits.
    await ReviewService(h.person("admin-c")).edit_op(
        _IMPORT, "swon.vm.list", tenant_id=h.TENANT, is_enabled=True
    )
    ran = await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert SWITCH_ON_CHANGED in str(ran)
    enabled = await _enabled("swon", tenant=h.TENANT)
    assert (enabled["swon.vm.restart"], enabled["swon.vm.stop"]) == (False, False)


@pytest.mark.asyncio
async def test_the_handler_runs_only_after_an_approval(embedding: AsyncMock) -> None:
    await _setup(embedding)
    params = {"what": "connector", "connector_id": _IMPORT, "tenant_id": str(h.TENANT)}
    with pytest.raises(ValueError, match="only after an Admin approves"):
        await policy_switch_on(h.person("admin-a"), None, params)
    assert SWITCH_ON_NEEDS_APPROVAL.startswith("This switch-on runs only after")
    assert set((await _enabled("swon", tenant=h.TENANT)).values()) == {False}


# ---------------------------------------------------------------------------
# Edge cases: nothing to turn on, another tenant, unknown names, back to default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_that_turns_nothing_on_or_names_another_tenant_makes_no_request(
    embedding: AsyncMock,
) -> None:
    await _setup(embedding)
    asker = _login("svc-a", PrincipalKind.SERVICE)
    nothing = await ask_switch_on(
        asker,
        {
            "what": "tenant_operation",
            "connector_id": _BUILTIN,
            "op_id": "swbi.vm.list",
            "tenant_id": str(h.TENANT),
            "enabled": False,
        },
    )
    other = await ask_switch_on(
        asker,
        {
            "what": "tenant_group",
            "connector_id": _BUILTIN,
            "group_key": "vm",
            "tenant_id": str(uuid.uuid4()),
        },
    )
    assert nothing["status"] != "awaiting_approval", nothing
    assert other["status"] != "awaiting_approval", other
    assert await h.requests() == []
    assert await _tenant_settings() == {}


@pytest.mark.asyncio
async def test_an_unknown_connector_or_operation_answers_404_and_makes_no_request(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    key = make_rsa_keypair("kid-swon-unknown")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = _token(key, kind="service", sub="svc-a")
        no_connector = client.post(
            "/api/v1/connectors/nothere-1.x/enable", headers=_headers(bearer)
        )
        no_op = client.patch(
            f"/api/v1/connectors/{_IMPORT}/operations/swon.vm.nothere",
            json={"is_enabled": True},
            headers=_headers(bearer),
        )
        no_group = client.put(
            f"/api/v1/connectors/{_BUILTIN}/tenant-settings/groups/nothere",
            json={"enabled": True},
            headers=_headers(bearer),
        )
    assert [no_connector.status_code, no_op.status_code, no_group.status_code] == [404, 404, 404]
    assert await h.requests() == []


@pytest.mark.asyncio
async def test_back_to_the_install_default_waits_when_it_turns_an_operation_on(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == "swbi.vm.list")
            .values(is_enabled=True)
        )
    await set_operation_setting(
        h.person("admin-a"),
        tenant_id=h.TENANT,
        connector_id=_BUILTIN,
        op_id="swbi.vm.list",
        enabled=False,
    )
    key = make_rsa_keypair("kid-swon-default")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.put(
            f"/api/v1/connectors/{_BUILTIN}/tenant-settings/operations/swbi.vm.list",
            json={"enabled": None},
            headers=_headers(_token(key, kind="service", sub="svc-a")),
        )
    _waits(asked, ops=1)
    assert await _tenant_settings() == {"swbi.vm.list": False}
