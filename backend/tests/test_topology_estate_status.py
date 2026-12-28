# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Estate status: health counts, discovery freshness, and what MEHO cannot say.

The rules under test are in :mod:`meho_backplane.topology.estate_status` and
:mod:`meho_backplane.topology.health`. The route on top of them is tested in
``test_ui_topology_status.py``, the timings on PostgreSQL in
``tests/integration/test_topology_estate_status_pg.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import AuditLog, GraphEdge, GraphNode, Sensor, Target, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.topology import estate_status
from meho_backplane.topology.estate_status import TopologyStatus
from meho_backplane.topology.explore import search_nodes
from meho_backplane.topology.health import load_estate_health
from meho_backplane.topology.scheduler import REFRESH_INTERVAL_SECONDS
from meho_backplane.topology.visibility import EVERY_NODE

#: The tests here ask for the whole tenant. Who sees what is in test_ui_topology_read_scope.py.
read_topology_status = partial(estate_status.read_topology_status, visibility=EVERY_NODE)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
_CYCLE = timedelta(seconds=REFRESH_INTERVAL_SECONDS)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _Graph:
    """Collects the rows of one tenant and writes them in one go."""

    def __init__(self, tenant_id: uuid.UUID = _TENANT_A) -> None:
        self.tenant_id = tenant_id
        self.rows: list[Any] = []

    def target(self, name: str, *, deleted: bool = False) -> uuid.UUID:
        target_id = uuid.uuid4()
        self.rows.append(
            Target(
                id=target_id,
                tenant_id=self.tenant_id,
                name=name,
                product="vmware",
                host=f"{name}.example.test",
                deleted_at=_NOW if deleted else None,
            )
        )
        return target_id

    def node(self, name: str, **values: Any) -> uuid.UUID:
        node_id = uuid.uuid4()
        fields: dict[str, Any] = {
            "kind": "vm",
            "source": "auto",
            "discovered_by": "test",
            "last_seen": _NOW,
        } | values
        self.rows.append(GraphNode(id=node_id, tenant_id=self.tenant_id, name=name, **fields))
        return node_id

    def edge(self, start: uuid.UUID, end: uuid.UUID, kind: str = "runs-on", **values: Any) -> None:
        fields: dict[str, Any] = {
            "source": "auto",
            "discovered_by": "test",
            "last_seen": _NOW,
        } | values
        self.rows.append(
            GraphEdge(
                tenant_id=self.tenant_id, from_node_id=start, to_node_id=end, kind=kind, **fields
            )
        )

    def sensor(self, node_id: uuid.UUID | None, state: str, **values: Any) -> None:
        fields: dict[str, Any] = {
            "target": {},
            "status": "active",
            "last_evaluated_at": _NOW,
            "state_since": _NOW,
        } | values
        self.rows.append(
            Sensor(
                tenant_id=self.tenant_id,
                name=f"sensor-{len(self.rows)}",
                connector_id="vmware-rest-9.x",
                op_id="vmware.host.get",
                graph_node_id=node_id,
                params={},
                assertion={"path": "$.status", "op": "eq", "value": "green"},
                cadence_kind="interval",
                interval_seconds=60,
                severity="critical",
                last_state=state,
                created_by_sub="test-person",
                **fields,
            )
        )

    def refresh(self, target_id: uuid.UUID, age: timedelta, **payload: Any) -> None:
        self.rows.append(
            AuditLog(
                tenant_id=self.tenant_id,
                target_id=target_id,
                occurred_at=_NOW - age,
                operator_sub="test-person",
                method="REFRESH",
                path="topology.refresh",
                status_code=200,
                payload=payload,
            )
        )

    async def save(self) -> None:
        slug = f"estate-{self.tenant_id.hex[:8]}"
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=self.tenant_id, slug=slug, name=slug))
            for model in (Target, GraphNode, GraphEdge, Sensor, AuditLog):
                await session.flush()
                session.add_all(row for row in self.rows if isinstance(row, model))


def _states(status: TopologyStatus) -> dict[str, int]:
    """The counts of the estate that are not zero."""
    return {k: v for k, v in status.estate.health.model_dump().items() if v}


async def test_own_failures_and_failures_from_others_are_counted_apart() -> None:
    graph = _Graph()
    site = graph.target("site")
    host = graph.node("host", kind="host", target_id=site)
    store = graph.node("store", kind="datastore", target_id=site)
    quiet, watched, failing = (graph.node(n, target_id=site) for n in ("quiet", "watched", "bad"))
    alone = graph.node("alone", source="curated")
    for vm in (quiet, watched, failing):
        graph.edge(vm, host)
        graph.edge(vm, store, "mounts")
    graph.sensor(host, "critical")
    graph.sensor(store, "degraded")
    graph.sensor(watched, "ok")
    graph.sensor(failing, "degraded")
    await graph.save()

    status = await read_topology_status(
        _TENANT_A,
        node_ids=[quiet, watched, failing, host, alone],
        group_ids=[site, "unassigned"],
        now=_NOW,
    )

    # Own status: five states that add up. ``bad`` has a failure of its own,
    # so the critical host does not make it "impacted" as well.
    assert _states(status) == {
        "nodes": 6,
        "critical": 1,
        "warning": 2,
        "healthy": 1,
        "unmonitored": 2,
        "impacted_critical": 2,
    }
    shown = {n.id: (n.status, n.impact, n.impact_from) for n in status.nodes}
    assert shown == {
        quiet: ("unmonitored", "critical", ["host", "store"]),
        watched: ("healthy", "critical", ["host", "store"]),
        failing: ("warning", "critical", ["host", "store"]),
        host: ("critical", None, []),
        alone: ("unmonitored", None, []),
    }
    by_group = {g.id: g for g in status.groups}
    assert by_group[site].health.nodes == 5
    assert by_group[site].health.impacted_critical == 2
    assert by_group["unassigned"].health.model_dump(exclude_defaults=True)["unmonitored"] == 1
    assert by_group["unassigned"].discovery.state == "not_applicable"


@pytest.mark.parametrize(
    ("sensors", "expected"),
    [
        ([], "unmonitored"),
        ([("ok", {})], "healthy"),
        ([("unknown", {})], "unknown"),
        ([("skip", {})], "unknown"),
        ([("ok", {"status": "paused"})], "unknown"),
        ([("critical", {"status": "paused"})], "unknown"),
        # Late: an old ``ok`` proves nothing, an old failure stays a failure.
        ([("ok", {"next_fire_at": _NOW - timedelta(minutes=10)})], "unknown"),
        ([("critical", {"next_fire_at": _NOW - timedelta(minutes=10)})], "critical"),
        # Due a moment ago is not late yet.
        ([("ok", {"next_fire_at": _NOW - timedelta(seconds=5)})], "healthy"),
        ([("ok", {}), ("unknown", {})], "unknown"),
        ([("unknown", {}), ("degraded", {})], "warning"),
        ([("ok", {}), ("skip", {}), ("ok", {"status": "paused"})], "healthy"),
    ],
)
async def test_unknown_is_not_unmonitored(
    sensors: list[tuple[str, dict[str, Any]]], expected: str
) -> None:
    graph = _Graph()
    node = graph.node("vm")
    for state, values in sensors:
        graph.sensor(node, state, **values)
    await graph.save()

    status = await read_topology_status(_TENANT_A, node_ids=[node], now=_NOW)

    assert status.nodes[0].status == expected
    assert _states(status) == {"nodes": 1, expected: 1}


async def test_sensors_without_a_usable_answer_are_counted() -> None:
    graph = _Graph()
    site = graph.target("site")
    node = graph.node("site", kind="target", target_id=site)
    gone = graph.node("gone", last_seen=None)
    graph.sensor(node, "unknown")
    graph.sensor(node, "ok", next_fire_at=_NOW - timedelta(hours=1))
    graph.sensor(node, "skip")
    graph.sensor(node, "ok", status="paused")
    graph.sensor(None, "ok", target={"name": "site"})  # belongs to the target's node
    graph.sensor(gone, "critical")
    graph.sensor(None, "critical", target={"name": "no-such-target"})
    graph.sensor(None, "critical", target={})
    await graph.save()

    status = await read_topology_status(_TENANT_A, now=_NOW)

    assert status.estate.sensors.model_dump() == {
        "total": 8,
        "no_answer": 1,
        "late": 1,
        "skipped": 1,
        "paused": 1,
        "not_on_map": 3,
    }
    # The failures on no live node are not hidden: ``not_on_map`` names them.
    assert _states(status) == {"nodes": 1, "unknown": 1}


async def test_a_failure_travels_four_hops_and_both_ways_over_same_as() -> None:
    graph = _Graph()
    chain = [graph.node(f"n{i}") for i in range(7)]
    for dependent, dependency in zip(chain[1:], chain, strict=False):
        graph.edge(dependent, dependency, "depends-on")
    twin_a, twin_b, above_b = graph.node("twin-a"), graph.node("twin-b"), graph.node("above-b")
    graph.edge(twin_a, twin_b, "same-as")
    graph.edge(above_b, twin_b)
    graph.sensor(chain[0], "critical")
    graph.sensor(twin_a, "degraded")
    graph.sensor(twin_b, "ok")
    await graph.save()

    status = await read_topology_status(
        _TENANT_A, node_ids=[*chain, twin_a, twin_b, above_b], now=_NOW
    )

    impact = [node.impact for node in status.nodes]
    assert impact[:7] == [None, *["critical"] * 4, None, None]
    assert impact[7:] == [None, "warning", "warning"]


async def test_dead_replaced_and_foreign_links_carry_no_failure() -> None:
    graph, other = _Graph(), _Graph(_TENANT_B)
    host = graph.node("host", kind="host")
    retired = graph.node("retired", kind="host", last_seen=None)
    legacy = graph.node("legacy", source_scope=f"legacy:{uuid.uuid4()}")
    vms = [graph.node(f"vm-{i}") for i in range(6)]
    graph.edge(vms[0], host, last_seen=None)
    graph.edge(vms[1], host, properties={"superseded_by": str(uuid.uuid4())})
    graph.edge(vms[2], host, "belongs-to")  # inside it, does not depend on it
    graph.edge(vms[3], retired)
    graph.edge(legacy, host)
    graph.edge(vms[4], legacy)
    graph.edge(vms[5], host, properties={"superseded_by": None})  # still in use
    graph.sensor(host, "critical")
    graph.sensor(retired, "critical")
    foreign = other.node("vm-of-b")
    await graph.save()
    await other.save()
    async with get_sessionmaker()() as session, session.begin():
        for tenant_id in (_TENANT_A, _TENANT_B):  # a row that crosses tenants
            session.add(
                GraphEdge(
                    tenant_id=tenant_id,
                    from_node_id=foreign,
                    to_node_id=host,
                    kind="mounts" if tenant_id == _TENANT_A else "runs-on",
                    source="auto",
                    discovered_by="test",
                    last_seen=_NOW,
                )
            )

    status = await read_topology_status(_TENANT_A, node_ids=[*vms, legacy, retired], now=_NOW)
    assert [n.impact for n in status.nodes] == [None] * 5 + ["critical"]
    assert status.missing_nodes == [legacy, retired]
    assert _states(status) == {
        "nodes": 7,
        "critical": 1,
        "unmonitored": 6,
        "impacted_critical": 1,
    }
    assert _states(await read_topology_status(_TENANT_B, now=_NOW)) == {
        "nodes": 1,
        "unmonitored": 1,
    }


async def test_every_view_reads_the_same_health() -> None:
    """The agent search and the status say the same, also about a retired host."""
    graph = _Graph()
    host, retired = graph.node("host"), graph.node("retired", last_seen=None)
    hit, spared = graph.node("hit"), graph.node("spared")
    graph.edge(hit, host)
    graph.edge(spared, retired)
    graph.sensor(host, "critical")
    graph.sensor(retired, "critical")
    await graph.save()

    async with get_sessionmaker()() as session:
        found = await search_nodes(session, _TENANT_A, health="critical")
    status = await read_topology_status(_TENANT_A, node_ids=[host, hit, spared], now=_NOW)

    assert {row["name"] for row in found["nodes"]} == {"host", "hit"}
    assert [(n.status, n.impact) for n in status.nodes] == [
        ("critical", None),
        ("unmonitored", "critical"),
        ("unmonitored", None),
    ]


async def test_at_most_five_sources_are_named_worst_first() -> None:
    graph = _Graph()
    vm = graph.node("vm")
    for i in range(8):
        store = graph.node(f"store-{i}", kind="datastore")
        graph.edge(vm, store, "mounts")
        graph.sensor(store, "critical" if i >= 6 else "degraded")
    await graph.save()

    status = await read_topology_status(_TENANT_A, node_ids=[vm], now=_NOW)

    assert status.nodes[0].impact == "critical"
    assert status.nodes[0].impact_from == ["store-6", "store-7", "store-0", "store-1", "store-2"]


async def test_discovery_states() -> None:
    graph = _Graph()
    targets = {
        name: graph.target(name, deleted=name == "removed")
        for name in ("fresh", "stale", "never", "skipped", "older-release", "removed", "spare")
    }
    # A read moved ``last_seen``, but nobody ever refreshed the target.
    graph.node("just-read", target_id=targets["never"])
    graph.refresh(targets["fresh"], 5 * _CYCLE, target_read=True)
    graph.refresh(targets["fresh"], _CYCLE, target_read=True)
    graph.refresh(targets["stale"], 3 * _CYCLE, target_read=True)
    graph.refresh(targets["skipped"], 2 * _CYCLE, target_read=True)
    graph.refresh(targets["skipped"], timedelta(0), target_read=False)
    graph.refresh(targets["older-release"], _CYCLE)
    graph.refresh(targets["removed"], _CYCLE, target_read=True)
    await graph.save()

    status = await read_topology_status(_TENANT_A, group_ids=list(targets.values()), now=_NOW)

    found = {g.id: g.discovery for g in status.groups}
    assert {name: found[tid].state for name, tid in targets.items()} == {
        "fresh": "fresh",
        "stale": "stale",
        "never": "never",
        "skipped": "skipped",
        "older-release": "fresh",
        "removed": "removed",
        "spare": "never",
    }
    assert found[targets["fresh"]].last_success_at == _NOW - _CYCLE
    assert found[targets["stale"]].last_success_at == _NOW - 3 * _CYCLE
    # The latest refresh asked the target nothing: that is a run, no success.
    assert found[targets["skipped"]].last_run_at == _NOW
    assert found[targets["skipped"]].last_success_at is None
    assert status.estate.discovery.model_dump() == {
        "targets": 6,
        "fresh": 2,
        "stale": 1,
        "never": 2,
        "skipped": 1,
        "oldest_success_at": _NOW - 3 * _CYCLE,
    }


async def test_old_observations() -> None:
    graph = _Graph()
    seen = graph.node("seen")
    old = graph.node("old", last_seen=_NOW - 3 * _CYCLE)
    stated = graph.node("stated", source="curated", last_seen=_NOW - 300 * _CYCLE)
    await graph.save()

    status = await read_topology_status(_TENANT_A, node_ids=[seen, old, stated], now=_NOW)

    assert [n.freshness for n in status.nodes] == ["observed", "old_observation", "asserted"]
    assert status.estate.health.old_observations == 1


async def test_a_second_tenant_sees_nothing_of_the_first() -> None:
    """Same names, and rows that point into the other tenant."""
    a, b = _Graph(), _Graph(_TENANT_B)
    site_a, site_b = a.target("site"), b.target("site")
    node_a = a.node("site", kind="target", target_id=site_a)
    node_b = b.node("site", kind="target", target_id=site_b)
    a.sensor(None, "critical", target={"name": "site"})
    a.refresh(site_a, timedelta(0), target_read=True)
    b.refresh(site_a, timedelta(0), target_read=True)  # not a refresh of B's target
    strayed = b.node("strayed", target_id=site_a)
    await a.save()
    await b.save()

    status = await read_topology_status(
        _TENANT_B,
        node_ids=[node_a, node_b, strayed],
        group_ids=[site_a, site_b, "unassigned"],
        now=_NOW,
    )

    assert _states(status) == {"nodes": 2, "unmonitored": 2}
    assert status.estate.sensors.total == 0
    assert status.missing_nodes == [node_a]
    assert status.missing_groups == [site_a]
    assert [(g.id, g.health.nodes, g.discovery.state) for g in status.groups] == [
        (site_b, 1, "never"),
        ("unassigned", 1, "not_applicable"),
    ]
    assert status.estate.discovery.targets == 1
    first = await read_topology_status(_TENANT_A, node_ids=[node_a], now=_NOW)
    assert first.nodes[0].status == "critical"


async def test_an_empty_tenant_and_ids_named_twice() -> None:
    graph = _Graph()
    node = graph.node("vm")
    await graph.save()
    unknown = uuid.uuid4()

    status = await read_topology_status(
        _TENANT_A,
        node_ids=[node, unknown, node, unknown],
        group_ids=[unknown, unknown],
        now=_NOW,
    )
    assert [n.id for n in status.nodes] == [node]
    assert (status.missing_nodes, status.missing_groups) == ([unknown], [unknown])

    empty = await read_topology_status(_TENANT_B, group_ids=["unassigned"])
    assert _states(empty) == {}
    assert empty.groups[0].health.nodes == 0
    assert empty.estate.discovery.oldest_success_at is None


@pytest.mark.parametrize(
    "step", ["_count_live_nodes", "load_estate_health", "_load_live_nodes", "_load_discovery"]
)
async def test_a_failed_read_raises(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """No step may turn an error into zero counts."""
    graph = _Graph()
    graph.sensor(graph.node("vm"), "critical")
    await graph.save()

    async def _fail(*_args: object, **_kwargs: object) -> None:
        raise SQLAlchemyError("connection lost")

    monkeypatch.setattr(estate_status, step, _fail)
    with pytest.raises(SQLAlchemyError):
        await read_topology_status(_TENANT_A)


async def test_the_walk_reads_only_near_failing_nodes() -> None:
    """300 healthy links cost no row and no extra statement."""
    graph = _Graph()
    host = graph.node("host")
    vm = graph.node("vm")
    graph.edge(vm, host)
    graph.sensor(host, "critical")
    for i in range(300):
        graph.edge(graph.node(f"far-{i}"), vm if i == 0 else graph.node(f"base-{i}"))
    await graph.save()

    edge_reads: list[str] = []

    def _record(_conn: Any, _cursor: Any, sql: str, *_rest: Any) -> None:
        if "FROM graph_edge" in sql:
            edge_reads.append(sql)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        async with get_sessionmaker()() as session:
            health = await load_estate_health(session, _TENANT_A)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert len(health.by_node) == 3  # host, vm, far-0
    assert len(edge_reads) == 3  # host, then vm, then far-0 with nothing above it
