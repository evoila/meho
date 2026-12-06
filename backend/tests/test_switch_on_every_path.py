# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A switch-on behaves the same on every path: REST, the MCP tools and ``policy.switch_on``.

* A secret in the reason makes no request and no card.
* A request is for the caller's own tenant or for the whole install;
  another tenant is refused and the answer names the web console.
* The card shows the risk level in force for the tenant, and a large
  card holds the count and at most the first 50 names.
* A switch-on comes in a call of its own, also with ``CUSTOM_POLICY`` on.
* A call that turns nothing on runs at once and saves the tenant's choice.
* A service login and a runner login, a rejection, a switch-off, a person
  in the web console, and a tenant Admin who approves the request of their
  own token in the console.

Drives the production ``meho_backplane.main:app``. DB is the autouse
per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import update

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.policy.switch_on import CARD_NAMES_SHOWN, ask_switch_on
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools.connector_admin import (
    _disable_handler,
    _edit_op_handler,
    _enable_handler,
)
from meho_backplane.operations.approval_queue import reject_request
from meho_backplane.operations.ingest import ReviewService

from . import _install_limits_helpers as h
from . import _switch_on_helpers as s
from ._install_limits_helpers import client_fixture, embedding_fixture, switch_on_fixture
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._secret_reason import made_up_key
from ._targets_helpers import _empty_connector_registry, _isolated_jwks_cache, _settings_env

#: The shared fixtures this module uses; pytest finds them by these names.
__all__ = [
    "_empty_connector_registry",
    "_isolated_jwks_cache",
    "_settings_env",
    "client_fixture",
    "embedding_fixture",
    "switch_on_fixture",
]

_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")


def _op(op_id: str, **fields: Any) -> dict[str, Any]:
    return {"connector_id": s.IMPORT, "op_id": op_id, "tenant_id": str(h.TENANT), **fields}


async def _builtin_on(op_id: str) -> None:
    """Turn the built-in row *op_id* on for the install."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == op_id)
            .values(is_enabled=True)
        )


# ---------------------------------------------------------------------------
# The reason, another tenant, the level in force, a mixed edit, a large card
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_secret_in_the_reason_makes_no_request_and_no_card_on_any_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    secret = made_up_key()
    key = make_rsa_keypair("kid-swon-secret-reason")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        rest = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
            json={"is_enabled": True, "reason": secret},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    assert rest.status_code == 400, rest.text
    assert secret not in rest.text
    with pytest.raises(McpInvalidParamsError):
        await _edit_op_handler(
            s.login("admin-a", PrincipalKind.USER),
            _op("swon.vm.stop", is_enabled=True, reason=secret),
        )
    direct = await ask_switch_on(
        s.login("svc-a", PrincipalKind.SERVICE),
        {"what": "operation", **_op("swon.vm.stop"), "reason": secret},
    )
    assert direct["status"] != "awaiting_approval", direct
    assert secret not in str(direct)
    assert await h.requests() == []
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.stop"] is False


@pytest.mark.asyncio
async def test_a_switch_on_for_another_tenant_is_refused_on_every_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-other-tenant")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        # A platform admin's own token (a person's agent): the route lets a
        # person cross tenants, the switch-on does not.
        rest = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/vm",
            params={"tenant_id": str(_OTHER_TENANT)},
            json={"enabled": True},
            headers=s.headers(s.token(key, platform_admin=True)),
        )
    assert rest.status_code == 403, rest.text
    assert "web console" in rest.text
    asker = s.login("admin-a", PrincipalKind.USER).model_copy(update={"platform_admin": True})
    other = str(_OTHER_TENANT)
    for handler, arguments in (
        (_edit_op_handler, {**_op("swon.vm.stop", is_enabled=True), "tenant_id": other}),
        (_enable_handler, {"connector_id": s.IMPORT, "tenant_id": other}),
    ):
        with pytest.raises(McpInvalidParamsError, match="web console"):
            await handler(asker, arguments)
    direct = await ask_switch_on(
        s.login("svc-a", PrincipalKind.SERVICE),
        {"what": "tenant_group", "connector_id": s.BUILTIN, "group_key": "vm", "tenant_id": other},
    )
    assert direct["status"] != "awaiting_approval", direct
    assert "web console" in str(direct)
    assert await h.requests() == []
    assert await s.tenant_settings() == {}


@pytest.mark.asyncio
async def test_the_card_shows_the_risk_level_in_force_for_the_tenant(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    # The tenant's own policy raises the safe operation to destructive.
    await ReviewService(h.person("admin-a")).edit_op(
        s.IMPORT, "swon.vm.list", tenant_id=h.TENANT, safety_level="destructive"
    )
    answer = await _edit_op_handler(
        s.login("admin-a", PrincipalKind.USER), _op("swon.vm.list", is_enabled=True)
    )
    card = (await s.request(uuid.UUID(answer["approval_request_id"]))).proposed_effect["preview"]
    assert (card["ops_switched_on"], card["highest_risk_level"]) == (1, "destructive")


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_switch_on_with_a_policy_field_is_refused_with_custom_policy_on(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-mixed-policy")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        rest = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.list",
            json={"is_enabled": True, "safety_level": "dangerous"},
            headers=s.headers(s.token(key)),
        )
    assert rest.status_code == 400, rest.text
    assert "switch_on_alone" in rest.text
    with pytest.raises(McpInvalidParamsError, match="switch_on_alone"):
        await _edit_op_handler(
            s.login("admin-a", PrincipalKind.USER),
            _op("swon.vm.list", is_enabled=True, safety_level="dangerous"),
        )
    assert await h.requests() == []
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.list"] is False


@pytest.mark.asyncio
async def test_a_large_card_holds_the_count_and_the_first_50_names(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding, extra_ops=60)
    answer = await _enable_handler(
        s.login("admin-a", PrincipalKind.USER),
        {"connector_id": s.IMPORT, "tenant_id": str(h.TENANT)},
    )
    assert set(answer) == {"connector_id", "op_id", "status", "approval_request_id", "message"}
    card = (await s.request(uuid.UUID(answer["approval_request_id"]))).proposed_effect["preview"]
    assert card["ops_switched_on"] == 63
    assert len(card["op_ids"]) == card["names_shown"] == CARD_NAMES_SHOWN == 50
    assert card["highest_risk_level"] == "dangerous"
    assert len(card["ops_digest"]) == 64
    await h.approve(uuid.UUID(answer["approval_request_id"]), h.person("admin-b"))
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {True}


# ---------------------------------------------------------------------------
# A call that turns nothing on
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_that_turns_nothing_on_saves_the_choice_on_every_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    await _builtin_on("swbi.vm.list")
    direct = await ask_switch_on(
        s.login("svc-a", PrincipalKind.SERVICE),
        {"what": "tenant_operation", "connector_id": s.BUILTIN, "op_id": "swbi.vm.list"},
    )
    assert direct["status"] == "ok", direct
    assert direct["result"]["ops_switched_on"] == 0
    after_direct = await s.tenant_settings()
    key = make_rsa_keypair("kid-swon-nothing")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        rest = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/operations/swbi.vm.restart",
            json={"enabled": False},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
        same = client.put(
            f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/operations/swbi.vm.list",
            json={"enabled": True},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    assert (rest.status_code, same.status_code) == (200, 200), (rest.text, same.text)
    assert after_direct == {"swbi.vm.list": True}
    assert await s.tenant_settings() == {"swbi.vm.list": True, "swbi.vm.restart": False}
    assert await h.requests() == []
    rows = await s.switch_rows("meho_connector_tenant_setting")
    assert [(r.payload["caller_kind"], r.payload["approval_request_id"]) for r in rows] == [
        ("service_agent", None),
        ("service_agent", None),
    ]


# ---------------------------------------------------------------------------
# Every kind of login, a rejection, a switch-off, the web console
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_login_waits_on_the_enable_route_and_on_edit_op(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-service-enable")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        enable = client.post(
            f"/api/v1/connectors/{s.IMPORT}/enable",
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    s.waits(enable, ops=3)
    answer = await _edit_op_handler(
        s.login("svc-b", PrincipalKind.SERVICE), _op("swon.vm.stop", is_enabled=True)
    )
    assert answer["status"] == "awaiting_approval"
    assert "An Admin of the tenant approves it" in answer["message"]
    assert len(await h.pending_requests()) == 2
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}


@pytest.mark.asyncio
async def test_a_runner_login_switches_nothing_on_on_any_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-runner")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        runner_token = s.token(key, kind="runner", sub="runner-a", runner_id=str(uuid.uuid4()))
        bearer = s.headers(runner_token)
        answers = [
            client.patch(
                f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
                json={"is_enabled": True},
                headers=bearer,
            ),
            client.post(f"/api/v1/connectors/{s.IMPORT}/enable", headers=bearer),
            client.put(
                f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/vm",
                json={"enabled": True},
                headers=bearer,
            ),
        ]
    assert [a.status_code for a in answers] == [403, 403, 403], [a.text for a in answers]
    runner = s.login("runner-a", PrincipalKind.RUNNER)
    for handler, arguments in (
        (_edit_op_handler, _op("swon.vm.stop", is_enabled=True)),
        (_enable_handler, {"connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}),
    ):
        answer = await handler(runner, arguments)
        assert answer["status"] == "awaiting_approval", answer
    direct = await ask_switch_on(runner, {"what": "connector", "connector_id": s.IMPORT})
    assert direct["status"] != "ok", direct
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await s.tenant_settings() == {}


@pytest.mark.asyncio
async def test_a_rejection_leaves_everything_off_on_every_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-reject-all")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = s.headers(s.token(key, kind="service", sub="svc-a"))
        asked = [
            s.waits(
                client.patch(
                    f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
                    json={"is_enabled": True},
                    headers=bearer,
                ),
                ops=1,
            ),
            s.waits(client.post(f"/api/v1/connectors/{s.IMPORT}/enable", headers=bearer), ops=3),
            s.waits(
                client.put(
                    f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/vm",
                    json={"enabled": True},
                    headers=bearer,
                ),
                ops=3,
            ),
        ]
    person = s.login("admin-a", PrincipalKind.USER)
    for answer in (
        await _edit_op_handler(person, _op("swon.vm.restart", is_enabled=True)),
        await _enable_handler(person, {"connector_id": s.IMPORT, "tenant_id": str(h.TENANT)}),
    ):
        asked.append(uuid.UUID(answer["approval_request_id"]))
    direct = await ask_switch_on(
        s.login("agent-a", PrincipalKind.AGENT),
        {"what": "operation", **_op("swon.vm.list")},
    )
    asked.append(uuid.UUID(str(direct["extras"]["approval_request_id"])))
    async with get_sessionmaker()() as session:
        for request_id in asked:
            await reject_request(session, request_id, operator=h.person("admin-b"), reason="no")
        await session.commit()
    assert [r.status for r in await h.requests()] == ["rejected"] * 6
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await s.tenant_settings() == {}


@pytest.mark.asyncio
async def test_switching_off_runs_at_once_on_every_path(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    person = h.person("admin-a", platform_admin=False)
    await ReviewService(person).enable_connector(s.IMPORT, tenant_id=h.TENANT)
    await _builtin_on("swbi.vm.list")
    key = make_rsa_keypair("kid-swon-off-all")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        bearer = s.headers(s.token(key, kind="service", sub="svc-a"))
        answers = [
            client.patch(
                f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.stop",
                json={"is_enabled": False},
                headers=bearer,
            ),
            client.put(
                f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/operations/swbi.vm.list",
                json={"enabled": False},
                headers=bearer,
            ),
        ]
    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    service = s.login("svc-b", PrincipalKind.SERVICE)
    await _edit_op_handler(service, _op("swon.vm.restart", is_enabled=False))
    assert (await s.enabled("swon", tenant=h.TENANT)) == {
        "swon.vm.list": True,
        "swon.vm.restart": False,
        "swon.vm.stop": False,
    }
    await _disable_handler(service, {"connector_id": s.IMPORT, "tenant_id": str(h.TENANT)})
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {False}
    assert await s.tenant_settings() == {"swbi.vm.list": False}
    assert await h.requests() == []


@pytest.mark.asyncio
async def test_a_person_in_the_web_console_switches_on_through_the_console_route(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    key = make_rsa_keypair("kid-swon-console-enable")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        clicked = await s.console_post(
            client, key, f"/ui/connectors/registry/{s.IMPORT}/enable", sub="admin-a"
        )
    assert clicked.status_code == 200, clicked.text
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {True}
    assert await h.requests() == []
    (row,) = await s.switch_rows("meho_connector_enable")
    assert (row.payload["caller_kind"], row.payload["approval_request_id"]) == ("person", None)


@pytest.mark.asyncio
async def test_a_tenant_admin_approves_in_the_console_the_request_of_their_own_token(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.tenant_id == h.TENANT)
            .values(review_status="disabled")
        )
    key = make_rsa_keypair("kid-swon-own-token")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        asked = client.post(
            f"/api/v1/connectors/{s.IMPORT}/enable", headers=s.headers(s.token(key, sub="admin-a"))
        )
        request_id = s.waits(asked, ops=3)
        clicked = await h.console_approve(
            client, key, request_id, sub="admin-a", platform_admin=False
        )
    # An Admin may approve their own change (the rule for an own change); the
    # request of their own token counts as theirs.
    assert clicked.status_code == 200, clicked.text
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {True}
    (row,) = await s.switch_rows("meho_connector_enable")
    assert row.operator_sub == "admin-a"
    assert row.payload["caller_kind"] == "personal_agent"
    assert row.payload["approval_request_id"] == str(request_id)
