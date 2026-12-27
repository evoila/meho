# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The estate overview on PostgreSQL, over 10,000 nodes and 30,000 edges per tenant.

The database counts the nodes, so the numbers must be the ones that the
shared grouping rules give when they load the whole graph.

Measured on PostgreSQL 16 with this data: 32 ms for a call, of which 25 ms is
database time. Loading the graph with ``load_topology_grouping`` takes about
490 ms. Partial indexes for live nodes and edges saved about 5 ms, so there
are none.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import event, text

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology.grouping import load_topology_grouping
from meho_backplane.topology.overview import TopologyOverview, read_topology_overview
from meho_backplane.topology.structure import Estate, read_estate
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_TIME_LIMIT_S = 1.0


@pytest.fixture
async def estate(pg_engine: None) -> AsyncIterator[fixture.Estate]:
    """Two tenants with the same names.

    Only one test may use it: the change of the unique index is one-way.
    """
    first = fixture.build_estate(_TENANT_A)
    async with get_sessionmaker()() as session, session.begin():
        await fixture.use_scoped_identity(session)
        await fixture.seed_estate(session, first)
        await fixture.seed_estate(session, fixture.build_estate(_TENANT_B))
        await session.execute(text("ANALYZE"))
    yield first


def _operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="made-up-login",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


async def _read(tenant_id: uuid.UUID) -> TopologyOverview:
    with bound_target_view(WHOLE_TENANT):
        return await read_topology_overview(_operator(tenant_id))


async def _read_estate(tenant_id: uuid.UUID) -> Estate:
    with bound_target_view(WHOLE_TENANT):
        return await read_estate(_operator(tenant_id))


async def test_overview_of_10k_nodes_is_exact_and_fast(estate: fixture.Estate) -> None:
    statements: list[str] = []

    def _record(_conn: object, _cursor: object, sql: str, *_rest: object) -> None:
        statements.append(sql)

    engine = get_engine().sync_engine
    event.listen(engine, "after_cursor_execute", _record)
    try:
        overview = await _read(_TENANT_A)
        assert len(statements) == 4  # the snapshot, targets, nodes, edges
        assert "REPEATABLE READ" in statements[0]
    finally:
        event.remove(engine, "after_cursor_execute", _record)

    async with get_sessionmaker()() as session:
        shared = await load_topology_grouping(session, _TENANT_A)
    live = sum(node["last_seen"] is not None for node in estate.nodes)
    assert overview.totals.nodes == len(shared.nodes) == live > 9_000
    assert overview.totals.assets == shared.asset_count < live
    assert overview.totals.targets == fixture.TARGET_COUNT
    assert {
        (None if g.id == "unassigned" else g.id): (g.name, g.node_count, g.asset_count)
        for g in overview.groups.items
    } == {g.target_id: (g.label, len(g.node_ids), g.asset_count) for g in shared.groups}

    between: Counter[frozenset[uuid.UUID | None]] = Counter()
    for edge in shared.edges:
        ends = frozenset(shared.nodes[n].target_id for n in (edge.from_node_id, edge.to_node_id))
        if len(ends) == 2:
            between[ends] += 1
    assert {
        frozenset(None if end == "unassigned" else end for end in (link.a, link.b)): link.link_count
        for link in overview.links.items
    } == between
    assert overview.groups.complete and overview.links.complete

    other = await _read(_TENANT_B)
    assert other.totals == overview.totals
    ids, other_ids = ({g.id for g in o.groups.items} for o in (overview, other))
    assert ids & other_ids == {"unassigned"}

    started = time.perf_counter()
    await _read(_TENANT_A)
    assert time.perf_counter() - started < wallclock_limit(_TIME_LIMIT_S)

    # The estate page asks for the structure mark again and again.
    first = await _read_estate(_TENANT_A)
    started = time.perf_counter()
    again = await _read_estate(_TENANT_A)
    assert time.perf_counter() - started < wallclock_limit(_TIME_LIMIT_S)
    assert first.structure == again.structure != (await _read_estate(_TENANT_B)).structure
    assert first.overview.totals == overview.totals
    async with get_sessionmaker()() as session, session.begin():
        gone = text("UPDATE graph_edge SET last_seen = NULL WHERE id = :id")
        inside = next(
            edge
            for edge in shared.edges
            if shared.nodes[edge.from_node_id].target_id == shared.nodes[edge.to_node_id].target_id
        )
        await session.execute(gone, {"id": inside.id})
    assert (await _read_estate(_TENANT_A)).structure != first.structure
