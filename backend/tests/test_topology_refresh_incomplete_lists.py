# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A discovery that cannot read a complete, correct list fails the refresh.

After a good refresh, each bad answer below makes the next refresh report
the error, and the nodes of the good refresh stay live:

* Keycloak: a redirected identity provider list, a provider with no
  ``alias`` and no ``internalId`` (``[{}]``), and a server that ignores
  ``first`` and ``max`` (the same page twice);
* Proxmox: ``{"data": [null]}``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.keycloak.connector import KeycloakConnector
from meho_backplane.connectors.keycloak.session import KeycloakClientCredentials
from meho_backplane.connectors.proxmox.connector import ProxmoxConnector
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, Target, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.topology.refresh import refresh_target_topology

_BASE = "https://auth.example.com"
_IDPS = f"{_BASE}/admin/realms/meho/identity-provider/instances"


@pytest.fixture(autouse=True)
def _estate_graph_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _op(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="topology-test-operator",
        raw_jwt="test-jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        in_code_kind="person",
    )


@contextmanager
def _refresh_with(connector_cls: type, connector: object) -> Iterator[None]:
    with (
        patch("meho_backplane.topology.refresh.resolve_connector", return_value=connector_cls),
        patch(
            "meho_backplane.topology.refresh.get_or_create_connector_instance",
            return_value=connector,
        ),
        patch("meho_backplane.topology.refresh.ensure_refresh_in_read_scope", new=AsyncMock()),
        patch("meho_backplane.topology.refresh.forget_target_if_changed", new=AsyncMock()),
    ):
        yield


async def _seed_target(tenant_id: uuid.UUID, **fields: Any) -> Target:
    target = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        port=443,
        secret_ref="vault:secret/data/topology-refresh",
        auth_model="shared_service_account",
        **fields,
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"inc-{tenant_id.hex[:8]}", name="Incomplete"))
        session.add(target)
    return target


async def _live_nodes(tenant_id: uuid.UUID) -> set[tuple[str, str]]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(GraphNode.kind, GraphNode.name).where(
                    GraphNode.tenant_id == tenant_id, GraphNode.last_seen.is_not(None)
                )
            )
        ).all()
        return {(kind, name) for kind, name in rows}


def _keycloak_connector() -> KeycloakConnector:
    async def _loader(_target: Any, _operator: Operator) -> KeycloakClientCredentials:
        return KeycloakClientCredentials(client_id="meho-admin", client_secret="test-value")

    return KeycloakConnector(credentials_loader=_loader)


def _redirected(router: respx.MockRouter) -> None:
    other = f"{_BASE}/admin/realms/other/identity-provider/instances"
    router.get(_IDPS).mock(return_value=httpx.Response(302, headers={"Location": other}))
    router.get(other).mock(return_value=httpx.Response(200, json=[{"alias": "other-idp"}]))


def _no_alias(router: respx.MockRouter) -> None:
    router.get(_IDPS).mock(return_value=httpx.Response(200, json=[{}]))


def _ignores_paging(router: respx.MockRouter) -> None:
    page = [{"alias": f"idp-{idx:03d}"} for idx in range(100)]
    router.get(_IDPS).mock(return_value=httpx.Response(200, json=page))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_answer",
    [_redirected, _no_alias, _ignores_paging],
    ids=["redirected-list", "provider-without-alias", "server-ignores-first-and-max"],
)
async def test_keycloak_refresh_with_an_incomplete_list_fails_and_keeps_the_graph(
    bad_answer: Callable[[respx.MockRouter], None],
) -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    target = await _seed_target(
        tenant_id,
        name="kc-01",
        product="keycloak",
        host="auth.example.com",
        extras={"admin_realm": "master", "managed_realm": "meho"},
    )
    connector = _keycloak_connector()

    def _common(router: respx.MockRouter) -> None:
        router.post(f"{_BASE}/realms/master/protocol/openid-connect/token").mock(
            return_value=httpx.Response(200, json={"access_token": "kc-tok", "expires_in": 300})
        )
        router.get(f"{_BASE}/admin/realms/meho").mock(
            return_value=httpx.Response(200, json={"realm": "meho", "enabled": True})
        )

    try:
        with _refresh_with(KeycloakConnector, connector):
            with respx.mock(assert_all_called=False) as router:
                _common(router)
                router.get(_IDPS).mock(
                    return_value=httpx.Response(200, json=[{"alias": "corp-oidc"}])
                )
                await refresh_target_topology(target, op)
            good = await _live_nodes(tenant_id)
            assert ("identity-provider", "meho/corp-oidc") in good

            with respx.mock(assert_all_called=False) as router:
                _common(router)
                bad_answer(router)
                with pytest.raises((httpx.HTTPStatusError, ValueError)):
                    await refresh_target_topology(target, op)
    finally:
        await connector.aclose()

    assert await _live_nodes(tenant_id) == good


@pytest.mark.asyncio
async def test_proxmox_refresh_with_a_null_entry_fails_and_keeps_the_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    target = await _seed_target(
        tenant_id, name="pve-01", product="proxmox", host="pve-01.example.com"
    )
    connector = ProxmoxConnector()
    answers: list[dict[str, Any]] = [
        {
            "data": [
                {"type": "node", "node": "pve01", "status": "online"},
                {"type": "qemu", "vmid": 100, "name": "app-vm", "node": "pve01"},
            ]
        },
        {"data": [None]},
    ]

    async def fake_get_json(_target: Any, path: str, **_kwargs: Any) -> dict[str, Any]:
        assert path == "/api2/json/cluster/resources"
        return answers.pop(0)

    monkeypatch.setattr(connector, "_get_json", fake_get_json)
    try:
        with _refresh_with(ProxmoxConnector, connector):
            await refresh_target_topology(target, op)
            good = await _live_nodes(tenant_id)
            assert ("vm", "app-vm (100)") in good
            with pytest.raises(RuntimeError, match="not an object"):
                await refresh_target_topology(target, op)
    finally:
        await connector.aclose()

    assert await _live_nodes(tenant_id) == good
