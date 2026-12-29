# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who sees which history row and which status count, on PostgreSQL.

PostgreSQL stores a snapshot as ``jsonb`` and an id as ``uuid``, SQLite both as
text. So the visibility part of the history statements needs a check on both.
The routes and all the cases are in ``tests/test_ui_topology_read_scope.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphNode,
    GraphNodeHistory,
    Target,
    Tenant,
)
from meho_backplane.topology.estate_status import read_topology_status
from meho_backplane.topology.history import edge_snapshot, node_snapshot
from meho_backplane.topology.query import query_diff, query_history, query_timeline
from meho_backplane.topology.visibility import EVERY_NODE, NodeVisibility
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT = uuid.UUID("a3333333-3333-3333-3333-333333333333")
_OTHER_TENANT = uuid.UUID("b4444444-4444-4444-4444-444444444444")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_WINDOW = {"ts1": _NOW - timedelta(days=1), "ts2": _NOW + timedelta(days=1)}


def _operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="pg-read-scope-test",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


async def _seed() -> dict[str, uuid.UUID]:
    """Nodes on alpha, on beta and on no target, with an edge from each to the alpha one."""
    ids = {name: uuid.uuid4() for name in ("alpha", "beta", "on-alpha", "on-beta", "on-nothing")}
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT, slug="read-scope", name="Tenant"))
        session.add(Tenant(id=_OTHER_TENANT, slug="read-scope-other", name="Tenant"))
        await session.flush()
        session.add_all(
            Target(id=ids[name], tenant_id=_TENANT, name=name, product="vmware", host="h.test")
            for name in ("alpha", "beta")
        )
        await session.flush()
        nodes = [
            GraphNode(
                id=ids[name],
                tenant_id=_TENANT,
                kind="vm",
                name=name,
                target_id=target,
                source="auto",
                properties={},
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )
            for name, target in (
                ("on-alpha", ids["alpha"]),
                ("on-beta", ids["beta"]),
                ("on-nothing", None),
            )
        ]
        session.add_all(nodes)
        await session.flush()
        edges = [
            GraphEdge(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                from_node_id=node.id,
                to_node_id=ids["on-alpha"],
                kind="depends-on",
                source="auto",
                properties={},
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )
            for node in nodes[1:]
        ]
        session.add_all(edges)
        await session.flush()
        for node in nodes:
            session.add(
                GraphNodeHistory(
                    node_id=node.id,
                    tenant_id=_TENANT,
                    change_kind="created",
                    snapshot={"before": None, "after": node_snapshot(node)},
                    valid_from=_NOW,
                )
            )
        # A node of beta that is deleted for good, and a row without a target key.
        gone = {**node_snapshot(nodes[1]), "id": str(uuid.uuid4()), "name": "gone-from-beta"}
        for snapshot in ({"before": gone, "after": None}, {"before": {"name": "no-key"}}):
            session.add(
                GraphNodeHistory(
                    node_id=None,
                    tenant_id=_TENANT,
                    change_kind="removed",
                    snapshot=snapshot,
                    valid_from=_NOW,
                )
            )
        # Only the state that the row does not show is on alpha. Without ids, so
        # the diff keeps these rows apart from the others.
        on_alpha = {"kind": "vm", "name": "on-alpha", "target_id": str(ids["alpha"])}
        no_key = {"kind": "vm", "name": "other-state"}
        ends = {**edge_snapshot(edges[1]), "id": None}
        for kind, snapshot in (
            ("updated", {"before": on_alpha, "after": no_key}),
            ("removed", {"before": no_key, "after": on_alpha}),
        ):
            session.add(
                GraphNodeHistory(
                    node_id=None,
                    tenant_id=_TENANT,
                    change_kind=kind,
                    snapshot=snapshot,
                    valid_from=_NOW,
                )
            )
        session.add(
            GraphEdgeHistory(
                edge_id=None,
                tenant_id=_TENANT,
                change_kind="updated",
                snapshot={"before": ends, "after": {"kind": "depends-on"}},
                valid_from=_NOW,
            )
        )
        session.add_all(
            GraphEdgeHistory(
                edge_id=edge.id,
                tenant_id=_TENANT,
                change_kind="created",
                snapshot={"before": None, "after": edge_snapshot(edge)},
                valid_from=_NOW,
            )
            for edge in edges
        )
    return ids


@pytest.mark.asyncio
async def test_the_history_reads_and_the_status_keep_the_limit(pg_engine: None) -> None:
    ids = await _seed()
    operator = _operator(_TENANT)
    alpha = frozenset({ids["alpha"]})
    cases = [
        (
            EVERY_NODE,
            {"on-alpha", "on-beta", "on-nothing", "gone-from-beta", "no-key", "other-state"},
            3,
            3,
        ),
        (NodeVisibility(alpha, unassigned=True), {"on-alpha", "on-nothing"}, 1, 2),
        (NodeVisibility(alpha, unassigned=False), {"on-alpha"}, 0, 1),
        (NodeVisibility(frozenset(), unassigned=True), {"on-nothing"}, 0, 1),
        (NodeVisibility(frozenset(), unassigned=False), set(), 0, 0),
    ]
    for visibility, names, edges, live in cases:
        timeline = (await query_timeline(operator, visibility=visibility)).rows
        assert {row.summary.split()[-1] for row in timeline if row.source == "node"} == names
        assert sum(row.source == "edge" for row in timeline) == edges
        diff = (await query_diff(operator, visibility=visibility, **_WINDOW)).entries
        assert {entry.name for entry in diff if entry.source == "node"} == names
        assert sum(entry.source == "edge" for entry in diff) == edges
        status = await read_topology_status(_TENANT, visibility=visibility)
        assert status.estate.health.nodes == live
        other = await query_timeline(_operator(_OTHER_TENANT), visibility=visibility)
        assert other.rows == ()

    history = await query_history(
        operator,
        "on-alpha",
        visibility=NodeVisibility(alpha, unassigned=True),
        include_edges=True,
    )
    assert [row.source for row in history.rows].count("edge") == 1
