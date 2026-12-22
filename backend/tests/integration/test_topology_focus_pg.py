# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The graph around one node on PostgreSQL, over two tenants of 10,000 nodes.

SQLite has one writer, another planner and no statement timeout. So this
module checks on PostgreSQL that the walk is right, that it reads edges by
index, that all its hops see one snapshot, and that a slow database gives
``time_limit`` and never "nothing there". The second tenant has the same names
in the same tables.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from sqlalchemy import event, text, update

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology import focus
from meho_backplane.topology.explore import _bfs_closure
from meho_backplane.topology.focus import MAX_FOCUS_NODES, FocusSide, read_focus
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_DB_TIME_LIMIT_MS = 500.0
_OP_A = Operator(
    sub="pg-focus-test",
    raw_jwt="header.payload.signature",
    tenant_id=_TENANT_A,
    tenant_role=TenantRole.OPERATOR,
)


@pytest.fixture(autouse=True)
def _console_view() -> Iterator[None]:
    with bound_target_view(WHOLE_TENANT):
        yield


@pytest.fixture
async def estate(pg_engine: None) -> AsyncIterator[fixture.Estate]:
    """Only one test may use it: the change of the unique index is one-way."""
    first = fixture.build_estate(_TENANT_A)
    async with get_sessionmaker()() as session, session.begin():
        await fixture.use_scoped_identity(session)
        await fixture.seed_estate(session, first)
        await fixture.seed_estate(session, fixture.build_estate(_TENANT_B))
        await session.execute(text("ANALYZE"))
    yield first


@pytest.fixture
def statements(estate: fixture.Estate) -> Iterator[list[tuple[str, Any]]]:
    """Every read of the edge table that the engine runs, with its parameters."""
    seen: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, sql: str, params: Any, *_rest: Any) -> None:
        if "graph_edge" in sql and sql.startswith(("SELECT", "WITH")):
            seen.append((sql, params))

    engine = get_engine().sync_engine
    event.listen(engine, "after_cursor_execute", _record)
    yield seen
    event.remove(engine, "after_cursor_execute", _record)


def _scans(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every step of *plan* that reads a table or an index."""
    if "Scan" in plan["Node Type"]:
        yield plan
    for child in plan.get("Plans", []):
        yield from _scans(child)


async def test_the_walk_over_a_10k_estate(
    estate: fixture.Estate,
    statements: list[tuple[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = {node["id"] for node in estate.nodes if node["last_seen"]}
    edges = [
        GraphEdge(from_node_id=e["from_node_id"], to_node_id=e["to_node_id"], kind=e["kind"])
        for e in estate.edges
        if {e["from_node_id"], e["to_node_id"]} <= live
    ]
    by_name = {node["name"]: node["id"] for node in estate.nodes}

    # A side that is not cut by size holds what analyze_impact would walk.
    roots = ("cycle-self-0", "cycle-pair-0", "cycle-ring-0", "dense-01-07", "stranded-01-0")
    roots += ("curated-000", "orphan-000", "cluster-01", "host-02-1", "vm-02-0003")
    checked = set()
    for name in roots:
        answer = await read_focus(
            _OP_A, by_name[name], mode="blast_radius", direction="both", hops=2
        )
        assert {node.id for node in answer.nodes} <= live
        for side, old_name in (("upstream", "dependencies"), ("downstream", "dependents")):
            found, more = _bfs_closure(by_name[name], edges, direction=old_name, max_depth=2)
            said: FocusSide = getattr(answer, side)
            reached = {
                node.id: getattr(node, side).hops for node in answer.nodes if getattr(node, side)
            }
            checked.add(said.limit_reason)
            hops = {node_id: hop for node_id, hop, _kind in found}
            if len(found) <= MAX_FOCUS_NODES:
                assert reached == hops
                assert said.limit_reason == ("hop_limit" if more else None)
            else:
                assert (len(reached), said.limit_reason) == (MAX_FOCUS_NODES, "node_limit")
                assert reached.items() <= hops.items()
    assert checked == {None, "hop_limit", "node_limit"}

    # The busiest shape there is reads its edges by index.
    statements.clear()
    await read_focus(_OP_A, by_name["host-02-1"], mode="blast_radius", direction="both", hops=3)
    ran = list(statements)
    assert 2 <= len(ran) <= 8
    async with get_engine().connect() as conn:
        for sql, params in ran:
            result = await conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            raw = result.scalar_one()
            plan = (raw if isinstance(raw, list) else json.loads(raw))[0]
            assert plan["Execution Time"] < wallclock_limit(_DB_TIME_LIMIT_MS)
            read = {(s.get("Relation Name"), s["Node Type"]) for s in _scans(plan["Plan"])}
            assert ("graph_edge", "Seq Scan") not in read, read

    # A refresh that commits between two hops does not mix in.
    ring = by_name["cycle-ring-0"]
    whole = await read_focus(_OP_A, ring, mode="dependencies", hops=3)
    real_read = focus._read

    async def _read_then_refresh(*args: Any) -> Any:
        rows = await real_read(*args)
        async with get_sessionmaker()() as other, other.begin():
            await other.execute(
                update(GraphNode)
                .where(GraphNode.id == by_name["cycle-ring-2"])
                .values(last_seen=None)
            )
        return rows

    monkeypatch.setattr(focus, "_read", _read_then_refresh)
    during = await read_focus(_OP_A, ring, mode="dependencies", hops=3)
    monkeypatch.undo()
    assert during == whole
    after = await read_focus(_OP_A, ring, mode="dependencies", hops=3)
    assert [node.name for node in after.nodes] == ["cycle-ring-0", "cycle-ring-1"]

    # A database that does not answer in time is a limit, not "nothing there".
    monkeypatch.setattr(focus, "FOCUS_TIME_BUDGET_MS", 300)
    async with get_engine().connect() as blocker, blocker.begin():
        await blocker.execute(text("LOCK TABLE graph_edge IN ACCESS EXCLUSIVE MODE"))
        slow = await read_focus(_OP_A, ring, mode="dependencies", direction="both")
    late = FocusSide(returned_count=0, complete=False, limit_reason="time_limit")
    assert (slow.upstream, slow.downstream) == (late, late)
