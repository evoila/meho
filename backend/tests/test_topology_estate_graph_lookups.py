# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Estate graph lookups, health and approval counts with the switch on.

* Passive harvesting takes the target root's identity from the stored
  target row: a one-call ``fqdn`` override, also through ``call_operation``,
  leaves no identity and no edge.
* A stored target object counts on the target the sensor runner calls.
* The approval note counts the full walk; its lists hold examples.
* With ``include_stale=false`` a retired node is refused by name, by UUID
  and by identity alike.
* ``search`` and ``inspect`` find a node by its NSX id.
"""

from __future__ import annotations

import importlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    GraphNodeIdentity,
    Sensor,
    Target,
    Tenant,
)
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools.topology import _query_topology_handler
from meho_backplane.operations.meta_tools import apply_target_fqdn_override
from meho_backplane.settings import get_settings
from meho_backplane.topology.advisory import build_operation_topology_advisory
from meho_backplane.topology.declarative import get_declarative_rules, register_declarative_rule
from meho_backplane.topology.observe import harvest_read_operation, upsert_observed_topology

# The Kubernetes connector registers its ``k8s.node.list`` rule on import.
# The rule is kept here, as other tests of the same worker may clear the registry.
importlib.import_module("meho_backplane.connectors.kubernetes._topology")
_K8S_NODE_LIST_RULE = next(
    rule for rule in get_declarative_rules("kubernetes") if rule.op_id_prefix == "k8s.node.list"
)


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


def _target(tenant_id: uuid.UUID, name: str, product: str, **extra: Any) -> Target:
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


def _node(
    tenant_id: uuid.UUID,
    name: str,
    *,
    kind: str = "vm",
    target_id: uuid.UUID | None = None,
    live: bool = True,
) -> GraphNode:
    now = datetime.now(UTC)
    return GraphNode(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        target_id=target_id,
        kind=kind,
        name=name,
        source="auto",
        properties={},
        discovered_by="vmware",
        first_seen=now,
        last_seen=now if live else None,
    )


def _edge(tenant_id: uuid.UUID, from_id: uuid.UUID, to_id: uuid.UUID) -> GraphEdge:
    now = datetime.now(UTC)
    return GraphEdge(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        from_node_id=from_id,
        to_node_id=to_id,
        kind="runs-on",
        source="auto",
        properties={},
        discovered_by="vmware",
        first_seen=now,
        last_seen=now,
    )


def _sensor(
    tenant_id: uuid.UUID,
    name: str,
    *,
    target: dict[str, Any] | None = None,
    graph_node_id: uuid.UUID | None = None,
) -> Sensor:
    return Sensor(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=name,
        connector_id="vmware-rest-8.0",
        op_id="vmware.vm.list",
        target=target,
        graph_node_id=graph_node_id,
        params={},
        assertion={"select": {"path": "$.ok"}, "compare": {"type": "equals", "value": True}},
        status="active",
        cadence_kind="interval",
        interval_seconds=60,
        severity="critical",
        last_state="critical",
        created_by_sub="topology-test-operator",
    )


async def _add_tenant(tenant_id: uuid.UUID, *rows: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"look-{tenant_id.hex[:8]}", name="Lookups"))
        await session.flush()
        for row in rows:
            session.add(row)
            await session.flush()


@pytest.mark.asyncio
async def test_fqdn_override_of_one_call_leaves_no_identity_and_no_edge() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    k8s = _target(tenant_id, "k8s-01", "kubernetes")
    db = _target(tenant_id, "db-01", "postgres")
    await _add_tenant(tenant_id, k8s, db)
    async with get_sessionmaker()() as session, session.begin():
        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=db.id,
            discovered_by="postgres",
            target_host="db-01.example.com",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(NodeHint(kind="target", name="db-01", properties={}),),
                edges=(),
                discovered_at=datetime.now(UTC),
            ),
        )

    register_declarative_rule(_K8S_NODE_LIST_RULE)
    async with get_sessionmaker()() as session:
        call_target = (
            await session.execute(select(Target).where(Target.id == k8s.id))
        ).scalar_one()
    # The call names the registered target and overrides its address once.
    apply_target_fqdn_override(call_target, {"name": "k8s-01", "fqdn": "db-01.example.com"})
    assert call_target.fqdn == "db-01.example.com"
    harvested = await harvest_read_operation(
        operator=op,
        target=call_target,
        op_id="k8s.node.list",
        payload={"rows": [{"name": "worker-01", "internal_ip": "192.0.2.31"}]},
        audit_id=uuid.uuid4(),
    )
    assert harvested is not None
    assert harvested.added_nodes >= 1

    root = await _query_topology_handler(
        op, {"kind": "inspect", "target": "k8s-01", "node_kind": "target"}
    )
    assert root["identities"] == [{"key_type": "fqdn", "key_value": "k8s-01.example.com"}]
    async with get_sessionmaker()() as session:
        stitched = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id, GraphEdge.discovered_by == "stitcher"
                )
            )
        ).all()
    assert stitched == []


async def _node_list_handler(
    operator: Operator, target: object, params: dict[str, object]
) -> dict[str, object]:
    del operator, target, params
    return {"rows": [{"name": "worker-01", "internal_ip": "192.0.2.31"}]}


@pytest.mark.asyncio
async def test_fqdn_override_through_call_operation_leaves_no_identity_and_no_edge() -> None:
    from unittest.mock import AsyncMock

    from meho_backplane.connectors.base import Connector
    from meho_backplane.connectors.registry import _REGISTRY_V2, register_connector_v2
    from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
    from meho_backplane.operations.meta_tools import call_operation
    from meho_backplane.operations.typed_register import register_typed_operation
    from meho_backplane.topology import declarative

    product_slug = f"nodes{uuid.uuid4().hex[:8]}"
    product = product_slug
    op_id = f"{product}.node.list"

    class _NodeListConnector(Connector):
        product = product_slug
        impl_id = product_slug
        version = "1.0"
        supported_version_range = ">=1.0"

        async def fingerprint(self, target: Target, operator: Operator | None = None) -> Any:
            raise NotImplementedError

        async def probe(self, target: Target) -> Any:
            raise NotImplementedError

    register_connector_v2(product=product, version="1.0", impl_id=product, cls=_NodeListConnector)
    rule = _K8S_NODE_LIST_RULE.model_copy(update={"product": product, "op_id_prefix": op_id})
    register_declarative_rule(rule)
    embed = AsyncMock()
    embed.encode_one = AsyncMock(return_value=[0.0] * 384)
    embed.encode_many = AsyncMock(return_value=[[0.0] * 384])

    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    cluster = _target(tenant_id, "k8s-02", product, version="1.0")
    db = _target(tenant_id, "db-02", "postgres")
    await _add_tenant(tenant_id, cluster, db)
    try:
        await register_typed_operation(
            product=product,
            version="1.0",
            impl_id=product,
            op_id=op_id,
            handler=_node_list_handler,
            summary="List cluster nodes.",
            description="Safe read for the address override test.",
            parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
            when_to_use=None,
            safety_level="safe",
            embedding_service=embed,
        )
        async with get_sessionmaker()() as session, session.begin():
            await upsert_observed_topology(
                session,
                tenant_id=tenant_id,
                target_id=db.id,
                discovered_by="postgres",
                target_host="db-02.example.com",
                audit_id=uuid.uuid4(),
                hints=TopologyHints(
                    nodes=(NodeHint(kind="target", name="db-02", properties={}),),
                    edges=(),
                    discovered_at=datetime.now(UTC),
                ),
            )

        # The call names the registered target and overrides its address once.
        result = await call_operation(
            op,
            {
                "connector_id": f"{product}-1.0",
                "op_id": op_id,
                "target": {"name": "k8s-02", "fqdn": "db-02.example.com"},
                "params": {},
            },
        )
    finally:
        _CONNECTOR_INSTANCE_CACHE.pop(_NodeListConnector, None)
        _REGISTRY_V2.pop((product, "1.0", product), None)
        declarative._DECLARATIVE_RULES.remove(rule)
    assert result["status"] == "ok"

    root = await _query_topology_handler(
        op, {"kind": "inspect", "target": "k8s-02", "node_kind": "target"}
    )
    assert root["identities"] == [{"key_type": "fqdn", "key_value": "k8s-02.example.com"}]
    worker = await _query_topology_handler(op, {"kind": "inspect", "target": "worker-01"})
    assert worker["node"]["name"] == "worker-01"
    async with get_sessionmaker()() as session:
        stitched = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id, GraphEdge.discovered_by == "stitcher"
                )
            )
        ).all()
    assert stitched == []


@pytest.mark.asyncio
async def test_health_counts_a_stored_target_on_the_target_the_runner_calls() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    target_a = _target(tenant_id, "vc-a", "vmware")
    target_b = _target(tenant_id, "vc-b", "vmware")
    await _add_tenant(
        tenant_id,
        target_a,
        target_b,
        _node(tenant_id, "vc-a", kind="target", target_id=target_a.id),
        _node(tenant_id, "vc-b", kind="target", target_id=target_b.id),
        # The runner calls the target the name gives; the id of B never picks it.
        _sensor(tenant_id, "vc-mixed-check", target={"name": "vc-a", "id": str(target_b.id)}),
    )

    on_a = await _query_topology_handler(
        op, {"kind": "inspect", "target": "vc-a", "node_kind": "target"}
    )
    on_b = await _query_topology_handler(
        op, {"kind": "inspect", "target": "vc-b", "node_kind": "target"}
    )
    assert on_a["health"]["sensor_count"] == 1
    assert on_a["health"]["state"] == "critical"
    assert on_b["health"]["sensor_count"] == 0


@pytest.mark.asyncio
async def test_approval_note_counts_before_it_cuts_and_names_what_it_counts() -> None:
    tenant_id = uuid.uuid4()
    ops_target = _target(tenant_id, "vc-ops", "vmware")
    prod_target = _target(tenant_id, "vc-prod", "vmware", high_risk=True)
    root = _node(tenant_id, "vc-ops", kind="target", target_id=ops_target.id)
    upstream = [_node(tenant_id, f"esxi-{idx:02d}.example.com", kind="host") for idx in range(2)]
    dependents = [
        _node(tenant_id, f"prod-vm-{idx:03d}", target_id=prod_target.id) for idx in range(51)
    ]
    await _add_tenant(
        tenant_id,
        ops_target,
        prod_target,
        root,
        *upstream,
        *dependents,
        *(_edge(tenant_id, root.id, up.id) for up in upstream),
        *(_edge(tenant_id, dep.id, root.id) for dep in dependents),
        *(
            _sensor(tenant_id, f"esxi-check-{idx}", graph_node_id=up.id)
            for idx, up in enumerate(upstream)
        ),
    )

    advisory = await build_operation_topology_advisory(tenant_id, target_id=ops_target.id)

    assert advisory is not None
    assert len(advisory["high_risk_dependents"]) == 10
    assert (
        "51 high-risk dependents "
        "(prod-vm-000 on vc-prod, prod-vm-001 on vc-prod, prod-vm-002 on vc-prod)"
    ) in advisory["summary"]
    assert "2 unhealthy upstream nodes" in advisory["summary"]


@pytest.mark.asyncio
async def test_approval_note_counts_same_named_dependents_of_two_systems_apart() -> None:
    tenant_id = uuid.uuid4()
    ops_target = _target(tenant_id, "vc-ops", "vmware")
    prod_a = _target(tenant_id, "vc-prod-a", "vmware", high_risk=True)
    prod_b = _target(tenant_id, "vc-prod-b", "vmware", high_risk=True)
    root = _node(tenant_id, "vc-ops", kind="target", target_id=ops_target.id)
    on_a = _node(tenant_id, "app-01", kind="vm", target_id=prod_a.id)
    on_b = _node(tenant_id, "app-01", kind="host", target_id=prod_b.id)
    await _add_tenant(
        tenant_id,
        ops_target,
        prod_a,
        prod_b,
        root,
        on_a,
        on_b,
        _edge(tenant_id, on_a.id, root.id),
        _edge(tenant_id, on_b.id, root.id),
    )

    advisory = await build_operation_topology_advisory(tenant_id, target_id=ops_target.id)

    assert advisory is not None
    assert sorted(advisory["high_risk_dependents"]) == [
        "app-01 on vc-prod-a",
        "app-01 on vc-prod-b",
    ]
    assert (
        "2 high-risk dependents (app-01 on vc-prod-a, app-01 on vc-prod-b)" in (advisory["summary"])
    )


@pytest.mark.asyncio
async def test_retired_node_is_refused_by_name_uuid_and_identity() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    retired = _node(tenant_id, "retired-vm-01", live=False)
    await _add_tenant(
        tenant_id,
        retired,
        GraphNodeIdentity(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            node_id=retired.id,
            key_type="ip",
            key_value="192.0.2.44",
            last_seen=None,
        ),
    )

    for lookup in ("retired-vm-01", str(retired.id), "192.0.2.44"):
        for kind in ("inspect", "impact"):
            with pytest.raises(McpInvalidParamsError):
                await _query_topology_handler(op, {"kind": kind, "target": lookup})
        stale = await _query_topology_handler(
            op, {"kind": "inspect", "target": lookup, "include_stale": True}
        )
        assert stale["node"]["id"] == str(retired.id)


@pytest.mark.asyncio
async def test_a_retired_node_of_the_same_name_leaves_inspect_and_impact_unambiguous() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    live = _node(tenant_id, "dup-01", kind="vm")
    retired = _node(tenant_id, "dup-01", kind="host", live=False)
    await _add_tenant(tenant_id, live, retired)

    opened = await _query_topology_handler(op, {"kind": "inspect", "target": "dup-01"})
    assert opened["node"]["id"] == str(live.id)
    impact = await _query_topology_handler(op, {"kind": "impact", "target": "dup-01"})
    assert impact["root"]["id"] == str(live.id)
    with pytest.raises(McpInvalidParamsError, match="ambiguous"):
        await _query_topology_handler(
            op, {"kind": "inspect", "target": "dup-01", "include_stale": True}
        )


@pytest.mark.asyncio
async def test_search_filters_an_identity_match_before_it_wins() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    lab = _target(tenant_id, "vc-lab", "vmware")
    live = _node(tenant_id, "gw-192.0.2.45", kind="vm", target_id=lab.id)
    retired = _node(tenant_id, "old-host-01", kind="host", target_id=lab.id, live=False)
    await _add_tenant(
        tenant_id,
        lab,
        live,
        retired,
        GraphNodeIdentity(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            node_id=retired.id,
            key_type="ip",
            key_value="192.0.2.45",
            last_seen=None,
        ),
    )

    found = await _query_topology_handler(op, {"kind": "search", "q": "192.0.2.45"})
    assert [row["id"] for row in found["nodes"]] == [str(live.id)]
    stale = await _query_topology_handler(
        op, {"kind": "search", "q": "192.0.2.45", "include_stale": True}
    )
    assert [row["id"] for row in stale["nodes"]] == [str(retired.id)]


@pytest.mark.asyncio
async def test_search_and_inspect_find_a_node_by_its_nsx_id() -> None:
    tenant_id = uuid.uuid4()
    op = _op(tenant_id)
    nsx_id = "5f1c2d3e-0000-4a5b-8c9d-0123456789ab"
    segment = _node(tenant_id, "web-segment", kind="segment")
    await _add_tenant(
        tenant_id,
        segment,
        GraphNodeIdentity(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            node_id=segment.id,
            key_type="nsx-id",
            key_value=nsx_id,
            last_seen=datetime.now(UTC),
        ),
    )

    found = await _query_topology_handler(op, {"kind": "search", "q": nsx_id})
    assert [row["id"] for row in found["nodes"]] == [str(segment.id)]
    opened = await _query_topology_handler(op, {"kind": "inspect", "target": nsx_id})
    assert opened["node"]["id"] == str(segment.id)
