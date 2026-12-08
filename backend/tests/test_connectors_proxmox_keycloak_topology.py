# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for Proxmox VE and Keycloak topology discovery."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.keycloak._topology import (
    build_keycloak_topology_hints,
    discover_keycloak_topology,
)
from meho_backplane.connectors.keycloak.connector import KeycloakConnector
from meho_backplane.connectors.keycloak.session import (
    KeycloakClientCredentials,
    KeycloakManagedRealmMissingError,
)
from meho_backplane.connectors.proxmox._topology import (
    build_proxmox_topology_hints,
    discover_proxmox_topology,
)
from meho_backplane.connectors.proxmox.connector import ProxmoxConnector
from meho_backplane.topology.testing import assert_valid_topology_hints


def _operator() -> Operator:
    return Operator(
        sub="topology-test-operator",
        raw_jwt="test-jwt",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.OPERATOR,
        in_code_kind="person",
    )


@dataclass
class _KeycloakTarget:
    name: str
    host: str = "auth.example.test"
    port: int | None = 443
    secret_ref: str | None = "secret/data/keycloak/admin"
    auth_model: str | None = "shared_service_account"
    extras: dict[str, Any] = field(default_factory=dict)
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant_id: uuid.UUID = field(default_factory=uuid.uuid4)


def _keycloak_connector() -> KeycloakConnector:
    async def _loader(_target: Any, _operator: Operator) -> KeycloakClientCredentials:
        return KeycloakClientCredentials(
            client_id="meho-admin",
            client_secret="fake-client-secret",
        )

    return KeycloakConnector(credentials_loader=_loader)


# ---------------------------------------------------------------------------
# Proxmox VE topology discovery
# ---------------------------------------------------------------------------


def test_build_proxmox_topology_hints_nodes_vms_lxc_and_storage() -> None:
    hints = build_proxmox_topology_hints(
        "pve-site",
        [
            {
                "type": "node",
                "node": "pve-01.example.test",
                "status": "online",
                "maxcpu": 32,
                "maxmem": 128 * 1024**3,
            },
            {
                "type": "storage",
                "storage": "nvme-zfs",
                "node": "pve-01.example.test",
                "plugintype": "zfspool",
                "status": "available",
                "maxdisk": 2000 * 1024**3,
                "disk": 500 * 1024**3,
                "shared": 0,
            },
            {
                "type": "qemu",
                "vmid": 101,
                "name": "app-01.example.test",
                "node": "pve-01.example.test",
                "status": "running",
                "maxcpu": 4,
                "maxmem": 8192 * 1024 * 1024,
                "tags": "prod;web",
            },
            {
                "type": "lxc",
                "vmid": 201,
                "name": "dns-cache",
                "node": "pve-01.example.test",
                "status": "running",
                "maxcpu": 2,
                "maxmem": 2048 * 1024 * 1024,
            },
            {
                "type": "qemu",
                "vmid": 9000,
                "name": "ubuntu-template",
                "node": "pve-01.example.test",
                "template": 1,
            },
        ],
        target_host="pve-01.example.test",
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )

    assert_valid_topology_hints(hints, require_target_root=True)
    node_keys = {(n.kind, n.name) for n in hints.nodes}
    assert ("target", "pve-site") in node_keys
    assert ("host", "pve-01.example.test") in node_keys
    assert ("datastore", "pve-01.example.test:nvme-zfs") in node_keys
    assert ("vm", "app-01.example.test (101)") in node_keys
    assert ("vm", "dns-cache (201)") in node_keys
    assert not any("ubuntu-template" in n.name for n in hints.nodes)

    ds_node = next(n for n in hints.nodes if n.kind == "datastore")
    assert ds_node.properties["storage"] == "nvme-zfs"

    edges = {(e.from_kind, e.from_name, e.kind, e.to_kind, e.to_name) for e in hints.edges}
    assert ("host", "pve-01.example.test", "belongs-to", "target", "pve-site") in edges
    assert (
        "host",
        "pve-01.example.test",
        "mounts",
        "datastore",
        "pve-01.example.test:nvme-zfs",
    ) in edges
    assert ("vm", "app-01.example.test (101)", "runs-on", "host", "pve-01.example.test") in edges
    assert ("vm", "dns-cache (201)", "runs-on", "host", "pve-01.example.test") in edges


def test_proxmox_local_storage_is_host_scoped_and_shared_storage_is_merged() -> None:
    """Two hosts with local ``local-lvm`` get distinct datastores; shared pools stay one node."""
    hints = build_proxmox_topology_hints(
        "pve-cluster",
        [
            # Put pve-01 local-lvm before its node entry to also cover second-pass linking.
            {
                "type": "storage",
                "storage": "local-lvm",
                "node": "pve-01",
                "plugintype": "lvmthin",
                "status": "available",
                "maxdisk": 500 * 1024**3,
                "disk": 100 * 1024**3,
                "shared": 0,
            },
            {"type": "node", "node": "pve-01", "status": "online"},
            {"type": "node", "node": "pve-02", "status": "online"},
            {
                "type": "storage",
                "storage": "local-lvm",
                "node": "pve-02",
                "plugintype": "lvmthin",
                "status": "available",
                "maxdisk": 1000 * 1024**3,
                "disk": 250 * 1024**3,
                "shared": 0,
            },
            {
                "type": "storage",
                "storage": "ceph-pool",
                "node": "pve-01",
                "plugintype": "rbd",
                "status": "available",
                "maxdisk": 4000 * 1024**3,
                "disk": 1000 * 1024**3,
                "shared": 1,
            },
            {
                "type": "storage",
                "storage": "ceph-pool",
                "node": "pve-02",
                "plugintype": "rbd",
                "status": "available",
                "maxdisk": 4000 * 1024**3,
                "disk": 1000 * 1024**3,
                "shared": 1,
            },
        ],
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )

    assert_valid_topology_hints(hints, require_target_root=True)
    datastores = {n.name: n for n in hints.nodes if n.kind == "datastore"}
    assert set(datastores) == {"pve-01:local-lvm", "pve-02:local-lvm", "ceph-pool"}
    assert datastores["pve-01:local-lvm"].properties["storage"] == "local-lvm"
    assert datastores["pve-01:local-lvm"].properties["capacity_gb"] == 500.0
    assert datastores["pve-02:local-lvm"].properties["storage"] == "local-lvm"
    assert datastores["pve-02:local-lvm"].properties["capacity_gb"] == 1000.0
    assert datastores["ceph-pool"].properties["storage"] == "ceph-pool"
    assert datastores["ceph-pool"].properties["shared"] is True

    edges = {(e.from_kind, e.from_name, e.kind, e.to_kind, e.to_name) for e in hints.edges}
    assert ("host", "pve-01", "mounts", "datastore", "pve-01:local-lvm") in edges
    assert ("host", "pve-02", "mounts", "datastore", "pve-02:local-lvm") in edges
    assert ("host", "pve-01", "mounts", "datastore", "ceph-pool") in edges
    assert ("host", "pve-02", "mounts", "datastore", "ceph-pool") in edges


@pytest.mark.asyncio
async def test_proxmox_connector_discover_topology_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = ProxmoxConnector()
    target = SimpleNamespace(name="pve-01", host="pve01.example.test")

    async def fake_get_json(
        _target: Any,
        path: str,
        *,
        operator: Operator | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del operator, params
        assert path == "/api2/json/cluster/resources"
        return {
            "data": [
                {"type": "node", "node": "pve01", "status": "online"},
                {"type": "qemu", "vmid": 100, "name": "k8s-cp-01", "node": "pve01"},
            ]
        }

    monkeypatch.setattr(connector, "_get_json", fake_get_json)
    try:
        hints = await connector.discover_topology(target, operator=_operator())
    finally:
        await connector.aclose()

    assert_valid_topology_hints(hints, require_target_root=True)
    assert ("vm", "k8s-cp-01 (100)") in {(n.kind, n.name) for n in hints.nodes}

    # Also test direct helper
    direct = await discover_proxmox_topology(
        "pve-01",
        lambda _p: fake_get_json(target, "/api2/json/cluster/resources"),
    )
    assert_valid_topology_hints(direct, require_target_root=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [{"data": None}, {}, None, {"data": "not-a-list"}])
async def test_proxmox_discover_topology_fails_closed_on_malformed_payload(
    malformed: Any,
) -> None:
    async def fake_get_json(_path: str) -> Any:
        return malformed

    with pytest.raises(
        RuntimeError,
        match="Proxmox /api2/json/cluster/resources response did not carry a list",
    ):
        await discover_proxmox_topology("pve-01", fake_get_json)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 501])
async def test_proxmox_discover_topology_propagates_http_errors(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    connector = ProxmoxConnector()
    target = SimpleNamespace(name="pve-01", host="pve01.example.test")

    async def failing_get_json(
        _target: Any,
        path: str,
        *,
        operator: Operator | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del operator, params
        req = httpx.Request("GET", f"https://pve01.example.test{path}")
        raise httpx.HTTPStatusError(
            f"HTTP {status_code}",
            request=req,
            response=httpx.Response(status_code, request=req),
        )

    monkeypatch.setattr(connector, "_get_json", failing_get_json)
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await connector.discover_topology(target, operator=_operator())
        assert exc_info.value.response.status_code == status_code
    finally:
        await connector.aclose()


# ---------------------------------------------------------------------------
# Keycloak topology discovery
# ---------------------------------------------------------------------------


def test_build_keycloak_topology_hints_realms_and_idps() -> None:
    hints = build_keycloak_topology_hints(
        "kc-prod",
        realms=[
            {"realm": "meho", "enabled": True, "displayName": "MEHO", "sslRequired": "external"},
        ],
        idps_by_realm={
            "meho": [{"alias": "entra-oidc", "providerId": "oidc", "enabled": True}],
        },
        target_host="auth.example.test",
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert_valid_topology_hints(hints, require_target_root=True)
    node_keys = {(n.kind, n.name) for n in hints.nodes}
    assert ("realm", "meho") in node_keys
    assert ("identity-provider", "meho/entra-oidc") in node_keys
    edges = {(e.from_kind, e.from_name, e.kind, e.to_kind, e.to_name) for e in hints.edges}
    assert ("realm", "meho", "authenticates-via", "identity-provider", "meho/entra-oidc") in edges


@pytest.mark.asyncio
async def test_keycloak_discover_topology_scoped_to_managed_realm_only() -> None:
    """A login able to read both ``master`` and ``meho`` must fetch ONLY ``meho``."""
    connector = _keycloak_connector()
    target = _KeycloakTarget(
        name="kc-prod",
        extras={"admin_realm": "master", "managed_realm": "meho"},
    )
    base = "https://auth.example.test"

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{base}/realms/master/protocol/openid-connect/token").mock(
            return_value=httpx.Response(200, json={"access_token": "kc-tok", "expires_in": 300})
        )
        all_realms_route = router.get(f"{base}/admin/realms").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"realm": "master", "enabled": True},
                    {"realm": "meho", "enabled": True},
                ],
            )
        )
        master_route = router.get(f"{base}/admin/realms/master").mock(
            return_value=httpx.Response(200, json={"realm": "master", "enabled": True})
        )
        master_idps_route = router.get(
            f"{base}/admin/realms/master/identity-provider/instances"
        ).mock(
            return_value=httpx.Response(
                200,
                json=[{"alias": "master-idp", "providerId": "oidc", "enabled": True}],
            )
        )
        meho_route = router.get(f"{base}/admin/realms/meho").mock(
            return_value=httpx.Response(
                200,
                json={
                    "realm": "meho",
                    "enabled": True,
                    "displayName": "MEHO",
                    "sslRequired": "external",
                },
            )
        )
        meho_idps_route = router.get(f"{base}/admin/realms/meho/identity-provider/instances").mock(
            return_value=httpx.Response(
                200,
                json=[{"alias": "entra-oidc", "providerId": "oidc", "enabled": True}],
            )
        )

        try:
            hints = await connector.discover_topology(target, operator=_operator())
        finally:
            await connector.aclose()

    assert not all_realms_route.called
    assert not master_route.called
    assert not master_idps_route.called
    assert meho_route.called
    assert meho_idps_route.called

    assert_valid_topology_hints(hints, require_target_root=True)
    node_keys = {(n.kind, n.name) for n in hints.nodes}
    assert node_keys == {
        ("target", "kc-prod"),
        ("realm", "meho"),
        ("identity-provider", "meho/entra-oidc"),
    }
    assert ("realm", "master") not in node_keys


@pytest.mark.asyncio
async def test_keycloak_discover_topology_requires_managed_realm() -> None:
    connector = _keycloak_connector()
    target = _KeycloakTarget(name="kc-no-realm", extras={})
    try:
        with pytest.raises(KeycloakManagedRealmMissingError):
            await connector.discover_topology(target, operator=_operator())
    finally:
        await connector.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 501])
@pytest.mark.parametrize("failing_endpoint", ["realm", "idps"])
async def test_keycloak_discover_topology_fails_closed_on_http_errors(
    status_code: int,
    failing_endpoint: str,
) -> None:
    """HTTP 403/404/501 on either the realm or IdP endpoint must fail closed."""
    connector = _keycloak_connector()
    target = _KeycloakTarget(
        name="kc-prod",
        extras={"admin_realm": "master", "managed_realm": "meho"},
    )
    base = "https://auth.example.test"

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{base}/realms/master/protocol/openid-connect/token").mock(
            return_value=httpx.Response(200, json={"access_token": "kc-tok", "expires_in": 300})
        )
        if failing_endpoint == "realm":
            router.get(f"{base}/admin/realms/meho").mock(
                return_value=httpx.Response(status_code, json={"error": "failed"})
            )
        else:
            router.get(f"{base}/admin/realms/meho").mock(
                return_value=httpx.Response(200, json={"realm": "meho", "enabled": True})
            )
            router.get(f"{base}/admin/realms/meho/identity-provider/instances").mock(
                return_value=httpx.Response(status_code, json={"error": "failed"})
            )

        try:
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await connector.discover_topology(target, operator=_operator())
            assert exc_info.value.response.status_code == status_code
        finally:
            await connector.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("realm_body", "idp_body"),
    [
        # Non-dict realm body
        (["not-a-dict"], []),
        ("not-a-dict", []),
        # Wrong or missing realm name in realm body
        ({"realm": "master", "enabled": True}, []),
        ({}, []),
        # Non-list IdP body (exercises strict=True on _get_admin_list)
        ({"realm": "meho", "enabled": True}, {"error": "unexpected object"}),
        ({"realm": "meho", "enabled": True}, "not-a-list"),
        # Non-object entry inside IdP list
        ({"realm": "meho", "enabled": True}, ["not-an-object"]),
    ],
)
async def test_keycloak_discover_topology_fails_closed_on_malformed_bodies(
    realm_body: Any,
    idp_body: Any,
) -> None:
    connector = _keycloak_connector()
    target = _KeycloakTarget(
        name="kc-prod",
        extras={"admin_realm": "master", "managed_realm": "meho"},
    )
    base = "https://auth.example.test"

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{base}/realms/master/protocol/openid-connect/token").mock(
            return_value=httpx.Response(200, json={"access_token": "kc-tok", "expires_in": 300})
        )
        router.get(f"{base}/admin/realms/meho").mock(
            return_value=httpx.Response(200, json=realm_body)
        )
        router.get(f"{base}/admin/realms/meho/identity-provider/instances").mock(
            return_value=httpx.Response(200, json=idp_body)
        )

        try:
            with pytest.raises(ValueError):
                await connector.discover_topology(target, operator=_operator())
        finally:
            await connector.aclose()


@pytest.mark.asyncio
async def test_discover_keycloak_topology_helper_direct_and_malformed() -> None:
    async def ok_json(path: str) -> Any:
        assert path == "/admin/realms/meho"
        return {"realm": "meho", "enabled": True}

    async def ok_list(path: str) -> list[Any]:
        assert path == "/admin/realms/meho/identity-provider/instances"
        return [{"alias": "oidc-corp", "providerId": "oidc", "enabled": True}]

    hints = await discover_keycloak_topology("kc-prod", "meho", ok_json, ok_list)
    assert_valid_topology_hints(hints, require_target_root=True)
    assert ("identity-provider", "meho/oidc-corp") in {(n.kind, n.name) for n in hints.nodes}

    async def bad_list(_path: str) -> Any:
        return {"error": "not a list"}

    with pytest.raises(ValueError, match="JSON array"):
        await discover_keycloak_topology("kc-prod", "meho", ok_json, bad_list)
