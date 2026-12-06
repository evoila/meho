# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for agent-native topology features:

1. Sensor node-binding (``graph_node_id`` & ``graph_node`` name/identity resolution,
   cross-tenant isolation, and mutual-exclusion validation).
2. ``meho_topology_refresh`` MCP tool (happy path + unknown target + read-scope).
3. ``build_operation_topology_advisory`` (param anchor resolution, target fallback,
   blast-radius summary, high-risk & unhealthy upstream surfacing).
4. ``graph.py`` ``group_label`` stamping for client-side compound target boxes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.checks.schemas import SensorCreate
from meho_backplane.checks.service import (
    SensorGraphNodeNotFoundError,
    resolve_sensor_graph_node_id,
)
from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Sensor, Target, Tenant
from meho_backplane.mcp.server import McpInvalidParamsError, McpPermissionDeniedError
from meho_backplane.mcp.tools.topology_refresh import _refresh_handler
from meho_backplane.settings import get_settings
from meho_backplane.topology.advisory import build_operation_topology_advisory
from meho_backplane.topology.observe import upsert_observed_topology
from meho_backplane.topology.query import TopologyNodeListEntry
from meho_backplane.topology.refresh import RefreshResult
from meho_backplane.topology.refresh_read_scope import RefreshReadScopeDeniedError
from meho_backplane.ui.routes.topology.graph import _build_elements


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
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


def test_sensor_create_rejects_both_graph_node_id_and_graph_node() -> None:
    with pytest.raises(ValueError, match="not both"):
        SensorCreate.model_validate(
            {
                "name": "s1",
                "connector_id": "vmware-rest-8.0",
                "op_id": "vmware.vm.list",
                "graph_node_id": str(uuid.uuid4()),
                "graph_node": "ds-nvme-01",
                "assertion": {
                    "select": {"path": "$.ok"},
                    "compare": {"type": "equals", "value": True},
                },
                "cadence_kind": "interval",
                "interval_seconds": 60,
            }
        )


@pytest.mark.asyncio
async def test_resolve_sensor_graph_node_and_advisory_end_to_end() -> None:
    now = datetime.now(UTC)
    tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    vc_target_id = uuid.uuid4()

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add_all(
            [
                Tenant(id=tenant_id, slug="agent-native-t1", name="T1"),
                Tenant(id=other_tenant_id, slug="agent-native-t2", name="T2"),
            ]
        )
        session.add(
            Target(
                id=vc_target_id,
                tenant_id=tenant_id,
                name="vc-lab-01",
                product="vmware",
                host="vc-lab.local",
                port=443,
                secret_ref="vault:secret/data/vc-lab",
                auth_model="shared_service_account",
                high_risk=True,
            )
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=vc_target_id,
            discovered_by="vmware",
            target_host="vc-lab.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(kind="target", name="vc-lab-01"),
                    NodeHint(
                        kind="datastore",
                        name="ds-nvme-01",
                        properties={"used_pct": 94.0},
                    ),
                    NodeHint(
                        kind="vm",
                        name="payments-01",
                        properties={"guest_ips": ["10.42.1.50"]},
                    ),
                ),
                edges=(
                    EdgeHint(
                        from_kind="datastore",
                        from_name="ds-nvme-01",
                        to_kind="target",
                        to_name="vc-lab-01",
                        kind="belongs-to",
                    ),
                    EdgeHint(
                        from_kind="vm",
                        from_name="payments-01",
                        to_kind="datastore",
                        to_name="ds-nvme-01",
                        kind="mounts",
                    ),
                ),
                discovered_at=now,
            ),
        )

        # 1. Resolve by friendly node name & by canonical IP
        ds_id = await resolve_sensor_graph_node_id(session, tenant_id, graph_node="ds-nvme-01")
        assert ds_id is not None
        vm_id = await resolve_sensor_graph_node_id(session, tenant_id, graph_node="10.42.1.50")
        assert vm_id is not None
        assert ds_id != vm_id

        # 2. Cross-tenant IDOR fails closed
        with pytest.raises(SensorGraphNodeNotFoundError):
            await resolve_sensor_graph_node_id(session, other_tenant_id, graph_node_id=ds_id)
        with pytest.raises(SensorGraphNodeNotFoundError):
            await resolve_sensor_graph_node_id(session, tenant_id, graph_node="no-such-node")

        # Pin a critical sensor onto ds-nvme-01
        session.add(
            Sensor(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name="ds-cap",
                connector_id="vmware-rest-8.0",
                op_id="vmware.datastore.get",
                target={"id": str(vc_target_id), "name": "vc-lab-01"},
                graph_node_id=ds_id,
                params={},
                assertion={
                    "select": {"path": "$.used_pct"},
                    "compare": {"type": "lt", "value": 90},
                },
                status="active",
                cadence_kind="interval",
                interval_seconds=60,
                severity="critical",
                last_state="critical",
                last_value=94.0,
                created_by_sub="topology-test-operator",
            )
        )

    # 3. Operation blast-radius advisory picks datastore anchor from params when allowed
    advisory = await build_operation_topology_advisory(
        tenant_id,
        target_name="vc-lab-01",
        params={"datastore": "ds-nvme-01"},
        allow_param_anchor=True,
    )
    assert advisory is not None
    assert advisory["anchor"]["name"] == "ds-nvme-01"
    assert advisory["anchor"]["target_name"] == "vc-lab-01"
    assert advisory["dependent_count"] == 1
    assert advisory["dependents_by_kind"] == {"vm": 1}
    assert "Affects 1 downstream asset(s)" in advisory["summary"]
    assert advisory["topology_url"] == "/ui/topology?view=graph&from=ds-nvme-01&from_kind=datastore"

    # Approval-modal mode (default allow_param_anchor=False) ignores agent-supplied params
    # so an agent cannot steer the approver's blast-radius banner.
    modal_adv = await build_operation_topology_advisory(
        tenant_id,
        target_name="vc-lab-01",
        params={"datastore": "ds-nvme-01"},
    )
    assert modal_adv is not None
    assert modal_adv["anchor"]["name"] == "vc-lab-01"
    assert modal_adv["anchor"]["kind"] == "target"

    # Cross-target isolation: a same-named resource on another target must never be resolved
    vc2_target_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(
            Target(
                id=vc2_target_id,
                tenant_id=tenant_id,
                name="vc-lab-02",
                product="vmware",
                host="vc-lab-02.local",
                port=443,
                secret_ref="vault:secret/data/vc-lab-02",
                auth_model="shared_service_account",
            )
        )
        await session.flush()
        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=vc2_target_id,
            discovered_by="vmware",
            target_host="vc-lab-02.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(NodeHint(kind="target", name="vc-lab-02"),),
                edges=(),
                discovered_at=now,
            ),
        )
    cross_adv = await build_operation_topology_advisory(
        tenant_id,
        target_name="vc-lab-02",
        params={"datastore": "ds-nvme-01"},
        allow_param_anchor=True,
    )
    assert cross_adv is not None
    # ds-nvme-01 only exists on vc-lab-01, so vc-lab-02 must fall back to vc-lab-02 root
    assert cross_adv["anchor"]["name"] == "vc-lab-02"
    assert cross_adv["dependent_count"] == 0

    # And falls back to target root when params carry no specific asset
    fallback_adv = await build_operation_topology_advisory(
        tenant_id,
        target_name="vc-lab-01",
        params={},
        allow_param_anchor=True,
    )
    assert fallback_adv is not None
    assert fallback_adv["anchor"]["name"] == "vc-lab-01"


@pytest.mark.asyncio
async def test_meho_topology_refresh_mcp_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE, all_tools_for, eager_import_mcp_modules

    eager_import_mcp_modules()
    tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()
    op = _op(tenant_id).model_copy(update={"scopes": frozenset({MCP_ADMIN_SCOPE})})

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug="mcp-refresh-t", name="MCP Refresh"))
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name="vc-refresh-01",
                product="vmware",
                host="vc-refresh.local",
                port=443,
                secret_ref="vault:secret/data/vc-refresh",
                auth_model="shared_service_account",
            )
        )

    # Off by default: hidden from tools/list and refused on direct call
    assert "meho_topology_refresh" not in {t.name for t in all_tools_for(op)}
    with pytest.raises(McpPermissionDeniedError):
        await _refresh_handler(op, {"target": "vc-refresh-01"})

    # Turn switch on: visible and callable
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    assert "meho_topology_refresh" in {t.name for t in all_tools_for(op)}

    fake_res = RefreshResult(
        target_id=target_id,
        added_nodes=5,
        added_edges=7,
        updated_nodes=1,
        updated_edges=0,
        removed_nodes=0,
        removed_edges=0,
        duration_ms=123.4,
    )
    with patch(
        "meho_backplane.mcp.tools.topology_refresh.refresh_target_topology",
        new=AsyncMock(return_value=fake_res),
    ):
        out = await _refresh_handler(op, {"target": "vc-refresh-01"})
    assert out["target"] == "vc-refresh-01"
    assert out["added_nodes"] == 5
    assert out["added_edges"] == 7

    with pytest.raises(McpInvalidParamsError):
        await _refresh_handler(op, {"target": "nonexistent-target"})

    with (
        patch(
            "meho_backplane.mcp.tools.topology_refresh.refresh_target_topology",
            new=AsyncMock(side_effect=RefreshReadScopeDeniedError("out of scope")),
        ),
        pytest.raises(McpPermissionDeniedError),
    ):
        await _refresh_handler(op, {"target": "vc-refresh-01"})


def test_build_elements_stamps_group_label_from_target_nodes() -> None:
    tid = uuid.uuid4()
    t_node = TopologyNodeListEntry(
        id=uuid.uuid4(),
        kind="target",
        name="vc-outer",
        source="auto",
        target_id=tid,
        discovered_by="vmware",
        first_seen=datetime.now(UTC),
        last_seen=datetime.now(UTC),
        children_count=1,
    )
    vm_node = TopologyNodeListEntry(
        id=uuid.uuid4(),
        kind="vm",
        name="nested-esxi-01",
        source="auto",
        target_id=tid,
        discovered_by="vmware",
        first_seen=datetime.now(UTC),
        last_seen=datetime.now(UTC),
        children_count=0,
    )
    els = _build_elements([t_node, vm_node], [])
    assert all(e["data"]["group_label"] == "vc-outer" for e in els)  # type: ignore[index]


def test_review_regressions_identity_and_sensor_unbind() -> None:
    from meho_backplane.checks.sensor_edit import SensorUpdate
    from meho_backplane.topology.identity import normalize_identity

    # Unroutable IP literals must never fall through into fqdn
    for bad_ip in ("127.0.0.1", "0.0.0.0", "169.254.169.254", "224.0.0.1", "::1"):
        assert normalize_identity("fqdn", bad_ip) is None
        assert normalize_identity("hostname", bad_ip) is None
    # Generic SMBIOS placeholder serials must be filtered
    assert normalize_identity("serial", "To Be Filled By O.E.M.") is None
    assert normalize_identity("serial", "Default string") is None
    assert normalize_identity("serial", "ABC123XYZ") == ("serial", "abc123xyz")

    # Go CLI sends explicit nulls for unset nullable fields on pause/resume/edit.
    # Those nulls must NEVER count as field changes or silently clear graph_node_id.
    pause_patch = SensorUpdate.model_validate(
        {
            "status": "paused",
            "graph_node": None,
            "graph_node_id": None,
            "clear_graph_node": None,
        }
    )
    assert pause_patch.status == "paused"
    assert pause_patch.clear_graph_node is None

    rename_patch = SensorUpdate.model_validate(
        {
            "name": "renamed-sensor",
            "graph_node": None,
            "graph_node_id": None,
            "clear_graph_node": False,
        }
    )
    assert rename_patch.name == "renamed-sensor"

    # Explicit clear_graph_node=True unbinds and cannot be combined with status or node pin
    unbind = SensorUpdate.model_validate({"clear_graph_node": True})
    assert unbind.clear_graph_node is True
    with pytest.raises(ValueError, match="status cannot be changed together"):
        SensorUpdate.model_validate({"status": "paused", "clear_graph_node": True})
    with pytest.raises(ValueError, match="clear_graph_node"):
        SensorUpdate.model_validate({"clear_graph_node": True, "graph_node": "ds-nvme-01"})


@pytest.mark.asyncio
async def test_private_ip_alone_never_stitches_across_targets() -> None:
    """Two unrelated machines sharing only a private RFC1918 IP must not be auto-stitched."""
    now = datetime.now(UTC)
    tenant_id = uuid.uuid4()
    t1_id = uuid.uuid4()
    t2_id = uuid.uuid4()

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug="priv-ip-t", name="Priv IP"))
        session.add_all(
            [
                Target(
                    id=t1_id,
                    tenant_id=tenant_id,
                    name="vc-site-a",
                    product="vmware",
                    host="vc-a.local",
                    port=443,
                    secret_ref="vault:secret/data/vc-a",
                    auth_model="shared_service_account",
                ),
                Target(
                    id=t2_id,
                    tenant_id=tenant_id,
                    name="vc-site-b",
                    product="vmware",
                    host="vc-b.local",
                    port=443,
                    secret_ref="vault:secret/data/vc-b",
                    auth_model="shared_service_account",
                ),
            ]
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=t1_id,
            discovered_by="vmware",
            target_host="vc-a.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(NodeHint(kind="vm", name="vm-a", properties={"guest_ips": ["10.10.10.5"]}),),
                edges=(),
                discovered_at=now,
            ),
        )
        res = await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=t2_id,
            discovered_by="vmware",
            target_host="vc-b.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(
                        kind="host",
                        name="host-b",
                        properties={"management_ip": "10.10.10.5"},
                    ),
                ),
                edges=(),
                discovered_at=now,
            ),
        )
        assert res.stitched_edges == 0


@pytest.mark.asyncio
async def test_observe_scrubs_secret_properties_before_persisting() -> None:
    """Defense in depth: secret-shaped properties must be hidden before hitting graph_node."""
    from sqlalchemy import select

    from meho_backplane.db.models import GraphNode

    now = datetime.now(UTC)
    tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()
    secret_val = "ghp_1234567890abcdef1234567890abcdef1234"

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug="secret-scrub-t", name="Secret Scrub"))
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name="vc-scrub-01",
                product="vmware",
                host="vc-scrub.local",
                port=443,
                secret_ref="vault:secret/data/vc-scrub",
                auth_model="shared_service_account",
            )
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=target_id,
            discovered_by="vmware",
            target_host="vc-scrub.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(
                        kind="vm",
                        name="app-01",
                        properties={
                            "api_token": secret_val,
                            "power_state": "POWERED_ON",
                        },
                    ),
                ),
                edges=(),
                discovered_at=now,
            ),
        )

    async with maker() as session:
        node = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.name == "app-01",
                )
            )
        ).scalar_one()
        assert secret_val not in str(node.properties)
        assert node.properties["power_state"] == "POWERED_ON"


@pytest.mark.asyncio
async def test_query_topology_estate_graph_switch_and_bounded_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Estate-graph facets stay hidden when switch is off and spill to a handle when large."""
    from meho_backplane.mcp.registry import eager_import_mcp_modules, get_tool, tool_for_settings
    from meho_backplane.mcp.tools.topology import _query_topology_handler

    eager_import_mcp_modules()
    tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()
    op = _op(tenant_id)

    qt_entry = get_tool("query_topology")
    sc_entry = get_tool("meho_sensor_create")
    assert qt_entry is not None and sc_entry is not None

    # Switch OFF by default: no estate-graph facets or sensor graph_node inputs
    qt_off = tool_for_settings(qt_entry[0], op)
    assert "search" not in qt_off.inputSchema["properties"]["kind"]["enum"]
    assert "q" not in qt_off.inputSchema["properties"]
    sc_off = tool_for_settings(sc_entry[0], op)
    assert "graph_node" not in sc_off.inputSchema["properties"]
    assert "graph_node_id" not in sc_off.inputSchema["properties"]
    with pytest.raises(McpInvalidParamsError):
        await _query_topology_handler(op, {"kind": "search"})

    # Switch ON: facets exposed and large search spills behind a stored result handle
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    qt_on = tool_for_settings(qt_entry[0], op)
    assert {"search", "inspect", "impact"} <= set(qt_on.inputSchema["properties"]["kind"]["enum"])
    sc_on = tool_for_settings(sc_entry[0], op)
    assert "graph_node" in sc_on.inputSchema["properties"]
    assert "graph_node_id" in sc_on.inputSchema["properties"]

    now = datetime.now(UTC)
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug="bounded-topo-t", name="Bounded Topo"))
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name="vc-big-01",
                product="vmware",
                host="vc-big.local",
                port=443,
                secret_ref="vault:secret/data/vc-big",
                auth_model="shared_service_account",
            )
        )
        await session.flush()
        big_nodes = tuple(
            NodeHint(
                kind="vm",
                name=f"worker-vm-{idx:03d}",
                properties={"cluster": "prod-cluster", "notes": "x" * 120},
            )
            for idx in range(75)
        )
        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=target_id,
            discovered_by="vmware",
            target_host="vc-big.local",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(nodes=big_nodes, edges=(), discovered_at=now),
        )

    search_out = await _query_topology_handler(op, {"kind": "search", "limit": 100})
    assert search_out["kind"] == "search"
    assert "handle" in search_out
    assert "nodes" not in search_out
    assert "completeness" in search_out
    assert "data_notice" in search_out

    inspect_out = await _query_topology_handler(op, {"kind": "inspect", "target": "worker-vm-001"})
    assert inspect_out["kind"] == "inspect"
    assert inspect_out["node"]["name"] == "worker-vm-001"
    assert "completeness" in inspect_out

    impact_out = await _query_topology_handler(op, {"kind": "impact", "target": "worker-vm-001"})
    assert impact_out["kind"] == "impact"
    assert impact_out["root"]["name"] == "worker-vm-001"
    assert "completeness" in impact_out
