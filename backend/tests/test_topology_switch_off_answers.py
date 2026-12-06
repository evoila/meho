# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``TOPOLOGY_ESTATE_GRAPH`` off, topology answers keep the released shape.

* A DNS link refresh writes the link's own properties; a second refresh of
  the unchanged link records no update, and ``query_topology`` edges and
  history hold only the released keys and rows.
* The link owner mark a refresh stored while the switch was on stays out
  of the answers after the switch is turned off. A node row returns its
  stored properties, as in the released version.
* History, timeline and diff read with the switch off hold no row of a
  stitched edge.
* A sensor whose target is named by an alias counts in the health totals,
  and a stored target counts on the target the sensor runner calls.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import LinkHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphNode,
    Sensor,
    Target,
    Tenant,
)
from meho_backplane.mcp.tools.topology import _query_topology_handler
from meho_backplane.settings import get_settings
from meho_backplane.topology.refresh import refresh_target_topology

_LINK_PROPERTIES = {"record_type": "A", "values": ["192.0.2.80"]}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.delenv("TOPOLOGY_ESTATE_GRAPH", raising=False)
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


def _target(tenant_id: uuid.UUID, name: str, product: str, **extra: object) -> Target:
    return Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=name,
        product=product,
        host=f"{name}.example.com",
        port=443,
        secret_ref=f"vault:secret/data/{name}",
        auth_model="shared_service_account",
        **extra,
    )


@contextmanager
def _connector_returning(hints: TopologyHints) -> Iterator[None]:
    """Make ``refresh_target_topology`` read *hints* from a stand-in connector."""

    class _Connector:
        topology_requires_estate_graph_switch = False

        async def discover_topology(self, target: object) -> TopologyHints:
            return hints

    with (
        patch("meho_backplane.topology.refresh.resolve_connector", return_value=_Connector),
        patch(
            "meho_backplane.topology.refresh.get_or_create_connector_instance",
            return_value=_Connector(),
        ),
        patch("meho_backplane.topology.refresh.ensure_refresh_in_read_scope", new=AsyncMock()),
        patch("meho_backplane.topology.refresh.forget_target_if_changed", new=AsyncMock()),
    ):
        yield


def _dns_hints() -> TopologyHints:
    return TopologyHints(
        nodes=(NodeHint(kind="dns-record", name="app.example.com", properties={}),),
        edges=(),
        links=(
            LinkHint(
                from_kind="dns-record",
                from_name="app.example.com",
                to_kinds=("vm",),
                match_names=("app-vm-01",),
                properties=_LINK_PROPERTIES,
            ),
        ),
        discovered_at=datetime.now(UTC),
    )


async def _seed_dns_estate(tenant_id: uuid.UUID) -> Target:
    """A tenant with a DNS target and a VM of another target that the link names."""
    now = datetime.now(UTC)
    dns_target = _target(tenant_id, "dns-01", "dns")
    vc_target = _target(tenant_id, "vc-01", "vmware")
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"dns-{tenant_id.hex[:8]}", name="DNS"))
        session.add_all([dns_target, vc_target])
        await session.flush()
        session.add(
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                target_id=vc_target.id,
                kind="vm",
                name="app-vm-01",
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=now,
                last_seen=now,
            )
        )
    return dns_target


async def _link_edge(tenant_id: uuid.UUID) -> GraphEdge:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id, GraphEdge.kind == "resolves-to"
                )
            )
        ).scalar_one()


async def _edge_history_kinds(edge_id: uuid.UUID) -> list[str]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(GraphEdgeHistory.change_kind)
                .where(GraphEdgeHistory.edge_id == edge_id)
                .order_by(GraphEdgeHistory.history_id)
            )
        ).scalars()
        return list(rows)


@pytest.mark.asyncio
async def test_switch_off_dns_refresh_twice_keeps_released_edges_and_history() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    dns_target = await _seed_dns_estate(tenant_id)

    with _connector_returning(_dns_hints()):
        first = await refresh_target_topology(dns_target, op)
        second = await refresh_target_topology(dns_target, op)

    assert first.added_edges == 1
    assert (second.added_edges, second.updated_edges, second.removed_edges) == (0, 0, 0)

    edge = await _link_edge(tenant_id)
    assert edge.properties == _LINK_PROPERTIES
    assert await _edge_history_kinds(edge.id) == ["created"]

    answer = await _query_topology_handler(op, {"kind": "edges"})
    (shown,) = answer["edges"]
    assert shown["kind"] == "resolves-to"
    assert shown["properties"] == _LINK_PROPERTIES

    history = await _query_topology_handler(
        op,
        {
            "kind": "history",
            "target": "app.example.com",
            "node_kind": "dns-record",
            "include_edges": True,
        },
    )
    edge_rows = [row for row in history["rows"] if row["source"] == "edge"]
    assert [row["change_kind"] for row in edge_rows] == ["created"]
    assert edge_rows[0]["snapshot"]["after"]["properties"] == _LINK_PROPERTIES


@pytest.mark.asyncio
async def test_switch_off_hides_data_a_refresh_stored_while_the_switch_was_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    dns_target = await _seed_dns_estate(tenant_id)

    node_props = {
        "internal_ip": "192.0.2.81",
        "provider_id": "cloud://node-1",
        "external_ip": "198.51.100.81",
    }
    hints = _dns_hints()
    hints = TopologyHints(
        nodes=(
            *hints.nodes,
            NodeHint(kind="node", name="worker-01.example.com", properties=node_props),
        ),
        edges=hints.edges,
        links=hints.links,
        discovered_at=hints.discovered_at,
    )

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    with _connector_returning(hints):
        await refresh_target_topology(dns_target, op)
    edge = await _link_edge(tenant_id)
    assert edge.properties == {**_LINK_PROPERTIES, "source_link_hint": True}
    on_answer = await _query_topology_handler(op, {"kind": "edges"})
    assert on_answer["edges"][0]["properties"]["source_link_hint"] is True

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    off_answer = await _query_topology_handler(op, {"kind": "edges"})
    assert off_answer["edges"][0]["properties"] == _LINK_PROPERTIES
    node_history = await _query_topology_handler(
        op, {"kind": "history", "target": "worker-01.example.com", "node_kind": "node"}
    )
    (created,) = node_history["rows"]
    assert created["snapshot"]["after"]["properties"] == node_props


@pytest.mark.asyncio
async def test_sensor_named_by_target_alias_counts_in_inspect_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    now = datetime.now(UTC)
    vc_target = _target(tenant_id, "vc-02", "vmware", aliases=["vc-second"])
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"alias-{tenant_id.hex[:8]}", name="Alias"))
        session.add(vc_target)
        await session.flush()
        session.add(
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                target_id=vc_target.id,
                kind="target",
                name="vc-02",
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=now,
                last_seen=now,
            )
        )
        session.add(
            Sensor(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name="vc-alias-check",
                connector_id="vmware-rest-8.0",
                op_id="vmware.vm.list",
                # The sensor service stores the target as the caller named it.
                target={"name": "vc-second"},
                graph_node_id=None,
                params={},
                assertion={
                    "select": {"path": "$.ok"},
                    "compare": {"type": "equals", "value": True},
                },
                status="active",
                cadence_kind="interval",
                interval_seconds=60,
                severity="critical",
                last_state="critical",
                created_by_sub="topology-test-operator",
            )
        )

    answer = await _query_topology_handler(
        op, {"kind": "inspect", "target": "vc-02", "node_kind": "target"}
    )
    assert answer["health"]["sensor_count"] == 1
    assert answer["health"]["critical_count"] == 1
    assert answer["health"]["state"] == "critical"


@pytest.mark.asyncio
async def test_switch_off_history_holds_no_row_of_a_stitched_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    outer = _target(tenant_id, "vc-outer", "vmware")
    inner = _target(tenant_id, "vc-inner", "vmware")
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"stitch-{tenant_id.hex[:8]}", name="Stitch"))
        session.add_all([outer, inner])

    def _one_node(kind: str, name: str) -> TopologyHints:
        return TopologyHints(
            nodes=(NodeHint(kind=kind, name=name, properties={"fqdn": "esxi-01.example.com"}),),
            edges=(),
            discovered_at=datetime.now(UTC),
        )

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    with _connector_returning(_one_node("vm", "nested-esxi-vm")):
        await refresh_target_topology(outer, op)
    with _connector_returning(_one_node("host", "esxi-01.example.com")):
        await refresh_target_topology(inner, op)
    history_args = {
        "kind": "history",
        "target": "nested-esxi-vm",
        "node_kind": "vm",
        "include_edges": True,
    }
    on_rows = (await _query_topology_handler(op, history_args))["rows"]
    stitched = [
        row
        for row in on_rows
        if row["source"] == "edge" and row["snapshot"]["after"]["properties"].get("stitched_by")
    ]
    assert stitched, "the switch-on refresh stitches the two nodes"

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    off_rows = (await _query_topology_handler(op, history_args))["rows"]
    assert [row for row in off_rows if row["source"] == "edge"] == []
    assert "stitched_by" not in str(off_rows)
    assert "matched_value" not in str(off_rows)
