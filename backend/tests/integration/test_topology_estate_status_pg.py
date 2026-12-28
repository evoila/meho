# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The estate status on PostgreSQL, over 10,000 nodes and a long audit log.

A console page polls the status, so it must not read the whole graph or the
whole audit log each time. The test runs every statement of one call under
``EXPLAIN (ANALYZE)`` and checks how the database finds the rows, and the
total time. No cache is needed while this holds.

Measured on PostgreSQL 16 with this data: 12 ms in the database, 60 ms for
the whole call. The full graph read it replaced took 640 ms.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from functools import partial
from typing import Any

import pytest
from sqlalchemy import event, text

from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.topology import estate_status
from meho_backplane.topology.visibility import EVERY_NODE
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

#: The tests here ask for the whole tenant. Who sees what is in test_ui_topology_read_scope.py.
read_topology_status = partial(estate_status.read_topology_status, visibility=EVERY_NODE)

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_REFRESH_INDEX = "audit_log_topology_refresh_idx"
_DB_TIME_LIMIT_MS = 500.0

#: 100,000 other calls and 90 days of hourly refreshes for each target.
_SEED_AUDIT = text(
    """
    INSERT INTO audit_log (id, occurred_at, operator_sub, method, path, status_code, payload,
                           tenant_id, target_id, event_class, sandbox_mode)
    SELECT gen_random_uuid(), now() - make_interval(secs => g), 'test-person',
           CASE WHEN refresh THEN 'REFRESH' ELSE 'DISPATCH' END,
           CASE WHEN refresh THEN 'topology.refresh' ELSE 'vmware.vm.list' END,
           200, jsonb_build_object('target_read', refresh), :tenant_id, t.id,
           'operation_execution', false
    FROM (
        SELECT g * 3600 AS g, (g % 12) + 1 AS n, true AS refresh, NULL::int AS one
        FROM generate_series(1, 2160) AS g
        UNION ALL
        SELECT g, (g % 12) + 1, false, (g % 12) + 1 FROM generate_series(1, 100000) AS g
    ) AS calls
    JOIN (
        SELECT id, row_number() OVER (ORDER BY name) AS n FROM targets
        WHERE tenant_id = :tenant_id
    ) AS t ON calls.one IS NULL OR calls.one = t.n
    """
)


@pytest.fixture
async def estate(pg_engine: None) -> AsyncIterator[fixture.Estate]:
    """Two tenants with the same names; only the first one has an audit log.

    Only one test may use it: the change of the unique index is one-way.
    """
    first = fixture.build_estate(_TENANT_A)
    async with get_sessionmaker()() as session, session.begin():
        await fixture.use_scoped_identity(session)
        await fixture.seed_estate(session, first)
        await fixture.seed_estate(session, fixture.build_estate(_TENANT_B))
        await session.execute(_SEED_AUDIT, {"tenant_id": _TENANT_A})
        await session.execute(text("ANALYZE"))
    yield first


@pytest.fixture
def statements(estate: fixture.Estate) -> Iterator[list[tuple[str, Any]]]:
    """Every SELECT that the engine runs, with its parameters."""
    seen: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, sql: str, params: Any, *_rest: Any) -> None:
        if sql.startswith("SELECT"):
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


async def test_status_of_10k_nodes_reads_a_bounded_part(
    estate: fixture.Estate, statements: list[tuple[str, Any]]
) -> None:
    live = [node["id"] for node in estate.nodes if node["last_seen"]]
    nodes = live[:100]
    status = await read_topology_status(
        _TENANT_A, node_ids=nodes, group_ids=["unassigned", estate.targets[0]["id"]]
    )
    ran = list(statements)
    # The second tenant has the same names. The first one's rows do not count.
    other = await read_topology_status(_TENANT_B, node_ids=nodes)
    assert (other.nodes, other.missing_nodes) == ([], nodes)
    assert (other.estate.health.critical, other.estate.sensors.total) == (80, 400)
    assert other.estate.discovery.never == other.estate.discovery.targets == 12

    health = status.estate.health
    assert health.nodes == len(live)
    assert (health.critical, health.warning, health.unknown, health.healthy) == (80, 80, 160, 79)
    assert health.impacted_critical + health.impacted_warning > 100
    assert status.estate.discovery.fresh == fixture.TARGET_COUNT
    assert len(status.nodes) == 100
    assert status.missing_nodes == status.missing_groups == []
    assert len(ran) <= 12

    total_ms = 0.0
    scans: list[dict[str, Any]] = []
    async with get_engine().connect() as conn:
        for sql, params in ran:
            result = await conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            raw = result.scalar_one()
            plan = (raw if isinstance(raw, list) else json.loads(raw))[0]
            total_ms += plan["Execution Time"]
            scans.extend(_scans(plan["Plan"]))

    by_table = {scan.get("Relation Name"): set() for scan in scans}
    for scan in scans:
        by_table[scan.get("Relation Name")].add(scan["Node Type"])
    assert "Seq Scan" not in by_table["graph_edge"], by_table
    assert "Seq Scan" not in by_table["audit_log"], by_table
    assert _REFRESH_INDEX in {scan.get("Index Name") for scan in scans}
    edges_read = sum(
        scan["Actual Rows"] * scan["Actual Loops"]
        for scan in scans
        if scan.get("Relation Name") == "graph_edge"
    )
    assert edges_read < fixture.EDGE_COUNT / 10
    assert total_ms < wallclock_limit(_DB_TIME_LIMIT_MS)
