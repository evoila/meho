# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The path and the failures of an estate on PostgreSQL, with two tenants of 10,000 nodes.

SQLite has another planner and no statement timeout. So this module checks on
PostgreSQL that a path is a shortest one, that edges are read by index, that a
slow database is a limit and never "no path", and that a link by name does not
break the request when the search runs out of time.
"""

from __future__ import annotations

import json
import random
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from sqlalchemy import event, text

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology import focus
from meho_backplane.topology.estate_status import read_topology_status
from meho_backplane.topology.focus_path import read_path
from meho_backplane.topology.focus_unhealthy import (
    MAX_UNHEALTHY_NODES,
    TopologyHealthUnavailableError,
    read_unhealthy,
)
from meho_backplane.ui.routes.topology import path_queries
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_DB_TIME_LIMIT_MS = 500.0
_OP_A = Operator(
    sub="pg-path-test",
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


def _distances(estate: fixture.Estate, start: uuid.UUID) -> dict[uuid.UUID, int]:
    """The true number of hops from *start* over live rows, edges read both ways."""
    live = {node["id"] for node in estate.nodes if node["last_seen"]}
    near: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for edge in estate.edges:
        a, b = edge["from_node_id"], edge["to_node_id"]
        if {a, b} <= live and edge["last_seen"]:
            near[a].append(b)
            near[b].append(a)
    found, waiting = {start: 0}, deque([start])
    while waiting:
        here = waiting.popleft()
        for other in near[here]:
            if other not in found:
                found[other] = found[here] + 1
                waiting.append(other)
    return found


def _edge_scans(plan: dict[str, Any]) -> Iterator[str]:
    if plan.get("Relation Name") == "graph_edge":
        yield plan["Node Type"]
    for child in plan.get("Plans", []):
        yield from _edge_scans(child)


async def test_paths_and_failures_of_a_10k_estate(
    estate: fixture.Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_name = {node["name"]: node["id"] for node in estate.nodes}
    live = [node["id"] for node in estate.nodes if node["last_seen"]]
    statements: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, sql: str, params: Any, *_rest: Any) -> None:
        if "graph_edge" in sql and sql.startswith(("SELECT", "WITH")):
            statements.append((sql, params))

    # A path that is found has the true length, and "no path" is never a guess.
    rng = random.Random(478)
    said: dict[str, int] = defaultdict(int)
    starts = [by_name["vm-02-0003"], by_name["host-02-1"], by_name["cycle-ring-0"]]
    engine = get_engine().sync_engine
    event.listen(engine, "after_cursor_execute", _record)
    for start in [*starts, *rng.sample(live, 5)]:
        true = _distances(estate, start)
        for goal in [*rng.sample(live, 6), *rng.sample(sorted(true), 2)]:
            answer = await read_path(_OP_A, start, goal)
            said[answer.status] += 1
            if answer.status == "found":
                assert answer.total_hops == true[goal]
                assert (answer.nodes[0].id, answer.nodes[-1].id) == (start, goal)
            elif answer.status == "no_path":
                assert goal not in true
            else:
                assert answer.limit_reason in ("hop_limit", "frontier_limit")
    failures = await read_unhealthy(_OP_A)
    event.remove(engine, "after_cursor_execute", _record)
    assert said["found"] >= 16
    assert said["no_path"] >= 1

    # The failures are the ones that the status route counts.
    status = (await read_topology_status(_TENANT_A)).estate.health
    for name in ("critical", "warning", "impacted_critical", "impacted_warning"):
        assert getattr(failures.counts, name) == getattr(status, name)
    assert (failures.sensor_health, failures.complete) == ("partial", False)
    assert sum(not node.context for node in failures.nodes) == MAX_UNHEALTHY_NODES
    assert {node.id for node in failures.nodes} <= set(live)

    # Edges are read by index, also in the statement with the most parameters.
    statements.sort(key=lambda ran: len(ran[1]))
    async with get_engine().connect() as conn:
        for sql, params in [*statements[-5:], *rng.sample(statements, 10)]:
            result = await conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            raw = result.scalar_one()
            plan = (raw if isinstance(raw, list) else json.loads(raw))[0]
            assert plan["Execution Time"] < wallclock_limit(_DB_TIME_LIMIT_MS)
            assert "Seq Scan" not in set(_edge_scans(plan["Plan"])), sql[:200]

    # A database that does not answer in time is a limit, not "no path".
    start, goal = by_name["cycle-ring-0"], by_name["cycle-ring-3"]
    monkeypatch.setattr(focus, "FOCUS_TIME_BUDGET_MS", 300)
    monkeypatch.setattr(path_queries, "FOCUS_TIME_BUDGET_MS", 300)
    async with get_engine().connect() as blocker, blocker.begin():
        await blocker.execute(text("LOCK TABLE graph_edge IN ACCESS EXCLUSIVE MODE"))
        slow = await read_path(_OP_A, start, goal)
        # The request's own transaction still ends well after the timeout.
        async with get_sessionmaker()() as session, session.begin():
            by_link = await path_queries.fetch_path_subgraph(
                session, tenant_id=_TENANT_A, from_name="cycle-ring-0", to_name="cycle-ring-3"
            )
        # Health needs the edges too: it is "cannot say", never "all is well".
        with pytest.raises(TopologyHealthUnavailableError):
            await read_unhealthy(_OP_A)
    assert (slow.status, slow.limit_reason, slow.nodes) == ("limit_reached", "time_limit", [])
    assert (by_link.total_hops, by_link.limit_reason) == (None, "time_limit")
    monkeypatch.undo()
    assert (await read_path(_OP_A, start, goal)).total_hops == 3
