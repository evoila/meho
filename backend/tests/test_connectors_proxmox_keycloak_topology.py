# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for Proxmox VE and Keycloak topology discovery."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.keycloak._topology import (
    build_keycloak_topology_hints,
    discover_keycloak_topology,
)
from meho_backplane.connectors.keycloak.connector import KeycloakConnector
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


def test_build_proxmox_topology_hints_nodes_vms_lxc_and_storage() -> None:
    hints = build_proxmox_topology_hints(
        "pve-lab",
        [
            {
                "type": "node",
                "node": "pve-01.lab.local",
                "status": "online",
                "maxcpu": 32,
                "maxmem": 128 * 1024**3,
            },
            {
                "type": "storage",
                "storage": "nvme-zfs",
                "node": "pve-01.lab.local",
                "plugintype": "zfspool",
                "status": "available",
                "maxdisk": 2000 * 1024**3,
                "disk": 500 * 1024**3,
                "shared": 0,
            },
            {
                "type": "qemu",
                "vmid": 101,
                "name": "app-01.lab.local",
                "node": "pve-01.lab.local",
                "status": "running",
                "maxcpu": 4,
                "maxmem": 8192 * 1024 * 1024,
                "tags": "prod;web",
            },
            {
                "type": "lxc",
                "vmid": 201,
                "name": "dns-cache",
                "node": "pve-01.lab.local",
                "status": "running",
                "maxcpu": 2,
                "maxmem": 2048 * 1024 * 1024,
            },
            {
                "type": "qemu",
                "vmid": 9000,
                "name": "ubuntu-template",
                "node": "pve-01.lab.local",
                "template": 1,
            },
        ],
        target_host="pve-01.lab.local",
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )

    assert_valid_topology_hints(hints, require_target_root=True)
    node_keys = {(n.kind, n.name) for n in hints.nodes}
    assert ("target", "pve-lab") in node_keys
    assert ("host", "pve-01.lab.local") in node_keys
    assert ("datastore", "nvme-zfs") in node_keys
    assert ("vm", "app-01.lab.local (101)") in node_keys
    assert ("vm", "dns-cache (201)") in node_keys
    assert not any("ubuntu-template" in n.name for n in hints.nodes)

    edges = {(e.from_kind, e.from_name, e.kind, e.to_kind, e.to_name) for e in hints.edges}
    assert ("host", "pve-01.lab.local", "belongs-to", "target", "pve-lab") in edges
    assert ("host", "pve-01.lab.local", "mounts", "datastore", "nvme-zfs") in edges
    assert ("vm", "app-01.lab.local (101)", "runs-on", "host", "pve-01.lab.local") in edges
    assert ("vm", "dns-cache (201)", "runs-on", "host", "pve-01.lab.local") in edges


@pytest.mark.asyncio
async def test_proxmox_connector_discover_topology_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = ProxmoxConnector()
    target = SimpleNamespace(name="pve-01", host="pve01.lab.local")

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


def test_build_keycloak_topology_hints_realms_and_idps() -> None:
    hints = build_keycloak_topology_hints(
        "kc-prod",
        realms=[
            {"realm": "master", "enabled": True},
            {"realm": "meho", "enabled": True, "displayName": "MEHO", "sslRequired": "external"},
        ],
        idps_by_realm={
            "meho": [{"alias": "entra-oidc", "providerId": "oidc", "enabled": True}],
        },
        target_host="auth.evoila.test",
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert_valid_topology_hints(hints, require_target_root=True)
    node_keys = {(n.kind, n.name) for n in hints.nodes}
    assert ("realm", "meho") in node_keys
    assert ("identity-provider", "meho/entra-oidc") in node_keys
    edges = {(e.from_kind, e.from_name, e.kind, e.to_kind, e.to_name) for e in hints.edges}
    assert ("realm", "meho", "authenticates-via", "identity-provider", "meho/entra-oidc") in edges


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 501])
async def test_keycloak_discover_topology_fails_closed_on_idp_http_errors(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    connector = KeycloakConnector()
    target = SimpleNamespace(name="kc-prod", host="auth.evoila.test")
    strict_flags: list[bool] = []

    async def fake_admin_list(
        _target: Any,
        path: str,
        *,
        operator: Operator,
        params: dict[str, Any] | None = None,
        strict: bool = False,
    ) -> list[Any]:
        del operator, params
        strict_flags.append(strict)
        if path == "/admin/realms":
            return [{"realm": "meho", "enabled": True}]
        req = httpx.Request("GET", f"https://auth.evoila.test{path}")
        raise httpx.HTTPStatusError(
            "error", request=req, response=httpx.Response(status_code, request=req)
        )

    monkeypatch.setattr(connector, "_get_admin_list", fake_admin_list)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await connector.discover_topology(target, operator=_operator())
    finally:
        await connector.aclose()

    assert strict_flags and all(strict_flags)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_endpoint", ["/admin/realms", "/admin/realms/meho/identity-provider/instances"]
)
async def test_keycloak_discover_topology_fails_closed_on_non_list_body(
    bad_endpoint: str,
) -> None:
    async def fake_get_list(path: str) -> Any:
        if path == bad_endpoint:
            return {"error": "unexpected object"}
        return [{"realm": "meho", "enabled": True}]

    with pytest.raises(RuntimeError, match="was not a list"):
        await discover_keycloak_topology("kc-prod", fake_get_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_payload", [{"data": "not-a-list"}, {}, None])
async def test_proxmox_discover_topology_fails_closed_on_malformed_payload(
    bad_payload: Any,
) -> None:
    async def bad_get_json(_path: str) -> Any:
        return bad_payload

    with pytest.raises(RuntimeError, match="did not carry a list"):
        await discover_proxmox_topology("pve-01", bad_get_json)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 501])
async def test_proxmox_connector_discover_topology_fails_closed_on_http_errors(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    connector = ProxmoxConnector()
    target = SimpleNamespace(name="pve-01", host="pve01.lab.local")

    async def fail_get_json(
        _target: Any,
        path: str,
        *,
        operator: Operator | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del operator, params
        req = httpx.Request("GET", f"https://pve01.lab.local{path}")
        raise httpx.HTTPStatusError(
            "error", request=req, response=httpx.Response(status_code, request=req)
        )

    monkeypatch.setattr(connector, "_get_json", fail_get_json)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await connector.discover_topology(target, operator=_operator())
    finally:
        await connector.aclose()
