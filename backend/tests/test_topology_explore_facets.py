# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``query_topology`` ``search`` / ``inspect`` / ``impact`` through the MCP entry.

* ``impact`` that stops at ``depth`` while another dependent exists reports
  an incomplete answer that names the depth limit; the approval note says
  the count is up to that depth.
* ``impact`` answers and preview notes carry no sensor rows.
* ``inspect`` uses the live-node and scope filters of ``search`` and
  ``impact``; an ID that ``search`` returns with ``include_stale`` opens in
  ``inspect`` and ``impact`` with the same flag.
* An exact identity match makes ``search`` return only the matching nodes.
* ``inspect`` and ``impact`` refuse a missing, ``null`` or blank ``target``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    GraphNodeIdentity,
    Sensor,
    Target,
    Tenant,
)
from meho_backplane.mcp.handlers import handle_tools_call
from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE, eager_import_mcp_modules
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.settings import get_settings
from meho_backplane.topology.advisory import build_operation_topology_advisory


@pytest.fixture(autouse=True)
def _estate_graph_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    eager_import_mcp_modules()
    yield
    get_settings.cache_clear()


def _op(tenant_id: uuid.UUID, *, admin: bool = False) -> Operator:
    return Operator(
        sub="topology-test-operator",
        raw_jwt="test-jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        in_code_kind="person",
        scopes=frozenset({MCP_ADMIN_SCOPE}) if admin else frozenset(),
    )


async def _call(operator: Operator, arguments: dict[str, Any]) -> dict[str, Any]:
    """``query_topology`` through ``tools/call``; the structured answer."""
    result = await handle_tools_call(operator, {"name": "query_topology", "arguments": arguments})
    structured: dict[str, Any] = json.loads(result["content"][0]["text"])
    return structured


def _node(
    tenant_id: uuid.UUID,
    name: str,
    *,
    kind: str = "vm",
    live: bool = True,
    target_id: uuid.UUID | None = None,
    source_scope: str | None = None,
    properties: dict[str, Any] | None = None,
) -> GraphNode:
    now = datetime.now(UTC)
    return GraphNode(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        target_id=target_id,
        kind=kind,
        name=name,
        source="auto",
        source_scope=source_scope,
        properties=properties or {},
        discovered_by="vmware",
        first_seen=now,
        last_seen=now if live else None,
    )


def _edge(
    tenant_id: uuid.UUID,
    from_node: GraphNode,
    to_node: GraphNode,
    *,
    kind: str = "runs-on",
    source: str = "auto",
) -> GraphEdge:
    now = datetime.now(UTC)
    return GraphEdge(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        from_node_id=from_node.id,
        to_node_id=to_node.id,
        kind=kind,
        source=source,
        properties={},
        discovered_by="operator" if source == "curated" else "vmware",
        first_seen=now,
        last_seen=now,
    )


async def _seed(tenant_id: uuid.UUID, *rows: object) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"facet-{tenant_id.hex[:8]}", name="Facets"))
        await session.flush()
        for row in rows:
            session.add(row)
            await session.flush()


@pytest.mark.asyncio
async def test_impact_past_the_depth_limit_is_incomplete_and_names_hop_limit() -> None:
    tenant_id = uuid.uuid4()
    head = _node(tenant_id, "chain-head")
    middle = _node(tenant_id, "chain-middle")
    tail = _node(tenant_id, "chain-tail")
    await _seed(
        tenant_id,
        head,
        middle,
        tail,
        _edge(tenant_id, middle, head),
        _edge(tenant_id, tail, middle),
    )
    op = _op(tenant_id)

    shallow = await _call(op, {"kind": "impact", "target": "chain-head", "depth": 1})
    assert shallow["blast_radius_count"] == 1
    assert shallow["depth_limit_reached"] is True
    assert shallow["completeness"]["state"] == "incomplete"
    assert "hop_limit" in shallow["completeness"]["limits_hit"]

    deep = await _call(op, {"kind": "impact", "target": "chain-head", "depth": 2})
    assert deep["blast_radius_count"] == 2
    assert deep["depth_limit_reached"] is False
    assert deep["completeness"]["state"] == "complete"


@pytest.mark.asyncio
async def test_approval_note_says_the_count_is_up_to_the_depth_and_has_no_sensor_rows() -> None:
    tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()
    root = _node(tenant_id, "vc-chain", kind="target", target_id=target_id)
    chain = [_node(tenant_id, f"hop-{idx:02d}") for idx in range(10)]
    edges = [_edge(tenant_id, chain[0], root, kind="belongs-to")] + [
        _edge(tenant_id, chain[idx], chain[idx - 1]) for idx in range(1, 10)
    ]
    sensor = Sensor(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="hop-check",
        connector_id="vmware-rest-8.0",
        op_id="vmware.vm.get",
        target=None,
        graph_node_id=root.id,
        params={},
        assertion={"select": {"path": "$.ok"}, "compare": {"type": "equals", "value": True}},
        status="active",
        cadence_kind="interval",
        interval_seconds=60,
        severity="critical",
        last_state="critical",
        created_by_sub="topology-test-operator",
    )
    target = Target(
        id=target_id,
        tenant_id=tenant_id,
        name="vc-chain",
        product="vmware",
        host="vc-chain.example.com",
        port=443,
        secret_ref="vault:secret/data/vc-chain",
        auth_model="shared_service_account",
    )
    await _seed(tenant_id, target, root, *chain, *edges, sensor)

    note = await build_operation_topology_advisory(tenant_id, target_id=target_id)
    assert note is not None
    assert note["dependent_count"] == 8
    assert note["dependent_count_complete"] is False
    assert "up to 8 hops" in note["summary"]
    assert "more lie past 8 hops" in note["summary"]

    admin_impact = await _call(_op(tenant_id, admin=True), {"kind": "impact", "target": "vc-chain"})
    assert admin_impact["root"]["health"]["sensor_count"] == 1
    assert "sensors" not in admin_impact["root"]["health"]
    assert all("sensors" not in row["health"] for row in admin_impact["dependents"])
    assert all("sensors" not in row["health"] for row in admin_impact["unhealthy_upstream_causes"])


@pytest.mark.asyncio
async def test_inspect_leaves_out_a_legacy_neighbor_like_search_and_impact() -> None:
    tenant_id = uuid.uuid4()
    app = _node(tenant_id, "app-vm-07")
    legacy = _node(tenant_id, "old-host-07", kind="host", source_scope=f"legacy:{uuid.uuid4()}")
    live_host = _node(tenant_id, "host-07", kind="host")
    await _seed(
        tenant_id,
        app,
        legacy,
        live_host,
        _edge(tenant_id, app, legacy, source="curated", kind="depends-on"),
        _edge(tenant_id, app, live_host),
    )
    op = _op(tenant_id)

    inspected = await _call(op, {"kind": "inspect", "target": "app-vm-07"})
    names = {row["node"]["name"] for row in inspected["neighbors"]}
    assert names == {"host-07"}
    assert inspected["dependency_count"] == 1

    found = await _call(op, {"kind": "search", "q": "old-host-07"})
    assert found["total_matched"] == 0
    with pytest.raises(McpInvalidParamsError):
        await _call(op, {"kind": "impact", "target": "old-host-07", "node_kind": "host"})


@pytest.mark.asyncio
async def test_stale_id_from_search_opens_in_inspect_and_impact_with_include_stale() -> None:
    tenant_id = uuid.uuid4()
    stale = _node(tenant_id, "retired-vm-09", live=False)
    await _seed(tenant_id, stale)
    op = _op(tenant_id)

    found = await _call(op, {"kind": "search", "q": "retired-vm-09", "include_stale": True})
    node_id = next(row["id"] for row in found["nodes"] if row["name"] == "retired-vm-09")

    inspected = await _call(op, {"kind": "inspect", "target": node_id, "include_stale": True})
    assert inspected["node"]["id"] == node_id
    impact = await _call(op, {"kind": "impact", "target": node_id, "include_stale": True})
    assert impact["root"]["id"] == node_id

    for kind in ("inspect", "impact"):
        with pytest.raises(McpInvalidParamsError):
            await _call(op, {"kind": kind, "target": node_id})


@pytest.mark.asyncio
async def test_exact_identity_search_returns_only_the_matching_nodes() -> None:
    tenant_id = uuid.uuid4()
    owner = _node(tenant_id, "nic-owner-vm")
    # A node that only mentions the address in a free-text property.
    mention = _node(tenant_id, "notes-vm", properties={"note": "moved from 00:50:56:aa:bb:01"})
    other = _node(tenant_id, "unrelated-vm")
    identity = GraphNodeIdentity(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        node_id=owner.id,
        key_type="mac",
        key_value="00:50:56:aa:bb:01",
    )
    await _seed(tenant_id, owner, mention, other, identity)
    op = _op(tenant_id)

    found = await _call(op, {"kind": "search", "q": "00-50-56-AA-BB-01", "limit": 1})
    assert found["total_matched"] == 1
    assert [row["name"] for row in found["nodes"]] == ["nic-owner-vm"]

    by_text = await _call(op, {"kind": "search", "q": "moved from"})
    assert [row["name"] for row in by_text["nodes"]] == ["notes-vm"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["inspect", "impact"])
@pytest.mark.parametrize(
    "target_args",
    [{}, {"target": None}, {"target": ""}, {"target": "   "}],
    ids=["missing", "null", "empty", "blank"],
)
async def test_inspect_and_impact_refuse_a_missing_or_blank_target(
    kind: str,
    target_args: dict[str, Any],
) -> None:
    tenant_id = uuid.uuid4()
    await _seed(tenant_id, _node(tenant_id, "some-vm"))
    with pytest.raises(McpInvalidParamsError):
        await _call(_op(tenant_id), {"kind": kind, **target_args})
