# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""PostgreSQL tests for the staged topology scope cut-over (#3749).

The cut-over changes the schema inside one transaction, so only
PostgreSQL can show it. Each test starts from a *legacy* graph built by
the real refresh path: two Kubernetes-shaped targets that both report a
``default`` namespace, merged into one row by the old
``(tenant_id, kind, name)`` key.

Coverage:

* **Staged manifest** -- staging writes only a manifest; the two
  ``default`` namespaces stage as distinct ``target:<uuid>`` identities.
* **Paused writes** -- a refresh that starts while staging asks a target
  waits until the manifest is saved, so its new row is not in the plan;
  the cut-over then refuses the changed snapshot.
* **Atomic cut-over** -- one transaction publishes the scoped rows, sets
  the merged row aside as ``legacy:<id>``, swaps the unique key, makes
  ``source_scope`` required and switches the writers. No path joins the
  two clusters through a shared namespace name.
* **Order** -- discovering the targets in the opposite order gives the
  same scoped graph.
* **Refusals** -- changed snapshot, unavailable target, deleted target,
  target added after staging, malformed scope, unresolved edge: nothing
  changes and the old graph stays readable.
* **Target changes wait** -- a target added while the cut-over runs
  lands only after the cut-over commits.
* **Interrupted cut-over** -- a crash after the old key was dropped rolls
  everything back; the same manifest then rolls forward.
* **Soft-delete** -- after the cut-over a refresh only soft-deletes rows
  in its own scope.
* **Rollback guard** -- a second cut-over, a new staging run and the
  ``0111`` downgrade all refuse once the graph is scoped.
* **Curated quarantine** -- a curated edge to the merged row stays, with
  its history, but leaves every graph answer, the edge listing included.
* **Old edge to another target** -- when a target stops reporting a
  shared row, its old edge to that row is deleted with a tombstone, so
  no path joins the two targets.
* **Switch off** -- a target whose discovery needs
  ``TOPOLOGY_ESTATE_GRAPH`` is not asked; its stored nodes and edges stay
  in its scope, keep their own times, and the cut-over goes through. Two
  such targets that shared a realm row each keep their path to it. A
  shared node counts for a target when the target's own node links to it;
  a node further away counts only for the target that reported it last.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from alembic import command

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.migrations import alembic_config
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphNode,
    GraphNodeHistory,
    Target,
)
from meho_backplane.operations._handler_resolve import reset_connector_instance_cache
from meho_backplane.settings import get_settings
from meho_backplane.topology.nodes import create_or_get_node
from meho_backplane.topology.query import (
    AmbiguousNodeError,
    find_dependencies,
    find_dependents,
    find_path,
    list_edges,
)
from meho_backplane.topology.refresh import refresh_target_topology
from meho_backplane.topology.scope_repair import (
    AlreadyScopedError,
    CutoverRefusedError,
    cut_over,
    load_manifest,
    stage_scope_repair,
)
from meho_backplane.topology.scope_repair import cutover as cutover_module
from meho_backplane.topology.scope_repair.store import MANIFEST
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")

# Return the schema to its pre-cut-over shape between tests. Test-only:
# production never restores the old key once scoped rows exist.
_RESET_SQL = (
    "DROP INDEX IF EXISTS graph_node_tenant_scope_kind_name_idx",
    "ALTER TABLE graph_node ALTER COLUMN source_scope DROP NOT NULL",
    "CREATE INDEX graph_node_tenant_scope_kind_name_idx "
    "ON graph_node (tenant_id, source_scope, kind, name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS graph_node_tenant_kind_name_idx "
    "ON graph_node (tenant_id, kind, name)",
    "UPDATE topology_identity_state SET mode = 'legacy', manifest_id = NULL",
    "TRUNCATE topology_scope_manifest",
    "DELETE FROM targets",
)


class _FakeCluster(Connector):
    """Kubernetes-shaped populator; answers per target id from :attr:`answers`.

    :attr:`during_discovery` runs a hook before a target answers, to
    model something else happening while staging asks that target.
    """

    product = "fakek8s"
    answers: ClassVar[dict[uuid.UUID, TopologyHints | Exception]] = {}
    during_discovery: ClassVar[dict[uuid.UUID, Callable[[], Awaitable[None]]]] = {}

    async def fingerprint(self, target: Any) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def execute(
        self, target: Any, op_id: str, params: dict[str, Any]
    ) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def discover_topology(self, target: Any) -> TopologyHints:
        hook = type(self).during_discovery.get(target.id)
        if hook is not None:
            await hook()
        answer = type(self).answers[target.id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _cluster(name: str, *namespaces: str, dangling: bool = False) -> TopologyHints:
    nodes = [NodeHint(kind="target", name=name)]
    edges = []
    for ns in namespaces:
        nodes.append(NodeHint(kind="namespace", name=ns, properties={"status": "Active"}))
        edges.append(
            EdgeHint(
                from_kind="namespace",
                from_name=ns,
                to_kind="target",
                to_name=name,
                kind="belongs-to",
            )
        )
    if dangling:
        edges.append(
            EdgeHint(
                from_kind="namespace",
                from_name="ghost",
                to_kind="target",
                to_name=name,
                kind="belongs-to",
            )
        )
    return TopologyHints(discovered_at=datetime.now(UTC), nodes=tuple(nodes), edges=tuple(edges))


def _operator() -> Operator:
    return Operator(
        sub="op-scope",
        name=None,
        email=None,
        raw_jwt="",
        tenant_id=TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


async def _run_sql(*statements: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        for statement in statements:
            await session.execute(sa.text(statement))


async def _scalar(statement: str) -> Any:
    async with get_sessionmaker()() as session:
        return (await session.execute(sa.text(statement))).scalar()


@pytest.fixture(autouse=True)
def _fake_registry() -> Iterator[None]:
    clear_registry()
    reset_connector_instance_cache()
    register_connector_v2(product="fakek8s", version="", impl_id="", cls=_FakeCluster)
    _FakeCluster.answers = {}
    _FakeCluster.during_discovery = {}
    yield
    clear_registry()
    reset_connector_instance_cache()


@pytest.fixture
async def scope_db(pg_engine: None) -> AsyncIterator[None]:
    """A legacy-mode schema with an empty graph, before and after each test."""
    await _run_sql(*_RESET_SQL)
    try:
        yield
    finally:
        await _run_sql(
            "TRUNCATE graph_edge, graph_edge_history, graph_node_identity, "
            "graph_node, graph_node_history CASCADE"
        )
        await _run_sql(*_RESET_SQL)


async def _add_target(name: str, target_id: uuid.UUID | None = None) -> Target:
    target = Target(
        id=target_id or uuid.uuid4(),
        tenant_id=TENANT,
        name=name,
        aliases=[],
        product="fakek8s",
        host=f"{name}.example.test",
    )
    async with get_sessionmaker()() as session:
        session.add(target)
        await session.commit()
        await session.refresh(target)
    return target


async def _refresh(target: Target, hints: TopologyHints) -> None:
    _FakeCluster.answers[target.id] = hints
    await refresh_target_topology(target, _operator())


async def _legacy_graph(
    *, a_id: uuid.UUID | None = None, b_id: uuid.UUID | None = None
) -> tuple[Target, Target]:
    """Two clusters that both report ``default``; the old key merges it into one row."""
    a = await _add_target("cluster-a", a_id)
    b = await _add_target("cluster-b", b_id)
    await _refresh(a, _cluster("cluster-a", "default", "only-a"))
    await _refresh(b, _cluster("cluster-b", "default", "only-b"))
    return a, b


async def _nodes() -> list[GraphNode]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(sa.select(GraphNode))).scalars().all())


async def _index_exists(name: str) -> bool:
    return bool(await _scalar(f"SELECT to_regclass('{name}') IS NOT NULL"))


async def _mode() -> str:
    return str(await _scalar("SELECT mode FROM topology_identity_state WHERE id = 1"))


async def _set_manifest(manifest_id: uuid.UUID, **values: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            sa.update(MANIFEST).where(MANIFEST.c.id == manifest_id).values(**values)
        )


async def test_stage_writes_only_a_manifest_with_distinct_scoped_identities(scope_db: None) -> None:
    a, b = await _legacy_graph()
    before = {(n.id, n.kind, n.name, n.source_scope, n.last_seen) for n in await _nodes()}
    assert sum(1 for n in before if n[2] == "default") == 1, "legacy key merges default"

    manifest = await stage_scope_repair()

    assert {(n.id, n.kind, n.name, n.source_scope, n.last_seen) for n in await _nodes()} == before
    assert manifest.status == "staged"
    scoped_defaults = {
        n.scope for n in manifest.plan.nodes if n.name == "default" and n.action == "publish"
    }
    assert scoped_defaults == {f"target:{a.id}", f"target:{b.id}"}
    merged = next(n for n in manifest.plan.nodes if n.name == "default" and n.old_node_id)
    assert (merged.action, merged.reason) == ("legacy", "claimed_by_several_targets")
    assert {t.target_id for t in manifest.plan.targets if t.available} == {a.id, b.id}
    async with get_sessionmaker()() as session:
        stored = await load_manifest(session, manifest.id)
    assert stored is not None and stored.plan == manifest.plan


async def test_refresh_during_staging_waits_and_stays_out_of_the_manifest(scope_db: None) -> None:
    # Targets are asked in id order: a first, then b. While b is being
    # asked, a refresh of a tries to add a namespace.
    a, b = await _legacy_graph(a_id=uuid.UUID(int=1), b_id=uuid.UUID(int=2))
    refresh: list[asyncio.Task[None]] = []
    finished_during_staging: list[bool] = []

    async def _refresh_a_meanwhile() -> None:
        refresh.append(
            asyncio.create_task(_refresh(a, _cluster("cluster-a", "default", "only-a", "fresh")))
        )
        await asyncio.sleep(1.0)
        finished_during_staging.append(refresh[0].done())

    _FakeCluster.during_discovery[b.id] = _refresh_a_meanwhile
    manifest = await stage_scope_repair()

    assert finished_during_staging == [False], "graph writes wait while staging runs"
    assert manifest.status == "staged"
    assert all(n.name != "fresh" for n in manifest.plan.nodes)
    await asyncio.wait_for(refresh[0], timeout=30)
    assert any(n.name == "fresh" for n in await _nodes()), "the refresh ran after staging"
    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(manifest.id)
    assert excinfo.value.reason == "snapshot_changed"
    assert await _mode() == "legacy"


async def test_cutover_publishes_the_scoped_graph_in_one_step(scope_db: None) -> None:
    a, b = await _legacy_graph()
    merged = next(n for n in await _nodes() if n.name == "default")
    manifest = await stage_scope_repair()

    result = await cut_over(manifest.id)

    assert result.nodes["legacy"] == 1
    assert await _mode() == "scoped"
    assert not await _index_exists("graph_node_tenant_kind_name_idx")
    assert await _scalar(
        "SELECT indisunique FROM pg_index WHERE indexrelid = "
        "'graph_node_tenant_scope_kind_name_idx'::regclass"
    )
    assert (
        await _scalar(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'graph_node' AND column_name = 'source_scope'"
        )
        == "NO"
    )
    nodes = {(n.source_scope, n.kind, n.name): n for n in await _nodes()}
    assert (f"target:{a.id}", "namespace", "default") in nodes
    assert (f"target:{b.id}", "namespace", "default") in nodes
    assert (f"target:{a.id}", "namespace", "only-a") in nodes
    set_aside = nodes[(f"legacy:{merged.id}", "namespace", "default")]
    assert set_aside.id == merged.id and set_aside.last_seen is None
    assert nodes[("global", "target", "cluster-a")].target_id == a.id
    async with get_sessionmaker()() as session:
        stored = await load_manifest(session, manifest.id)
    assert stored is not None and stored.status == "cut_over"

    # No path joins the two clusters through the shared namespace name.
    assert (
        await find_path(_operator(), "cluster-a", "cluster-b", from_kind="target", to_kind="target")
        is None
    )
    closure = await find_dependents(_operator(), "cluster-a", kind="target")
    assert {(n.name, n.source_scope) for n in closure if n.kind == "namespace"} == {
        ("default", f"target:{a.id}"),
        ("only-a", f"target:{a.id}"),
    }
    with pytest.raises(AmbiguousNodeError) as excinfo:
        await find_dependencies(_operator(), "default", kind="namespace")
    assert excinfo.value.scopes == sorted([f"target:{a.id}", f"target:{b.id}"])


async def test_reversed_discovery_order_gives_the_same_scoped_graph(scope_db: None) -> None:
    low, high = uuid.UUID(int=1), uuid.UUID(int=2)

    async def _scoped_shape(a_id: uuid.UUID, b_id: uuid.UUID) -> set[tuple[Any, ...]]:
        a, b = await _legacy_graph(a_id=a_id, b_id=b_id)
        await cut_over((await stage_scope_repair()).id)
        names = {f"target:{a.id}": "A", f"target:{b.id}": "B"}
        nodes = {
            n.id: (names.get(n.source_scope or "", n.source_scope), n.kind, n.name)
            for n in await _nodes()
            if not (n.source_scope or "").startswith("legacy:")
        }
        async with get_sessionmaker()() as session:
            edges = (await session.execute(sa.select(GraphEdge))).scalars().all()
        return {("node", *v) for v in nodes.values()} | {
            ("edge", nodes[e.from_node_id], nodes[e.to_node_id], e.kind, e.last_seen is not None)
            for e in edges
            if e.from_node_id in nodes and e.to_node_id in nodes
        }

    first = await _scoped_shape(low, high)
    await _run_sql(
        "TRUNCATE graph_edge, graph_edge_history, graph_node_identity, "
        "graph_node, graph_node_history CASCADE"
    )
    await _run_sql(*_RESET_SQL)
    second = await _scoped_shape(high, low)

    assert first == second
    assert ("node", "A", "namespace", "default") in first
    assert ("node", "B", "namespace", "default") in first


async def test_cutover_refuses_a_changed_snapshot_and_keeps_the_old_graph(scope_db: None) -> None:
    a, _b = await _legacy_graph()
    manifest = await stage_scope_repair()
    await _refresh(a, _cluster("cluster-a", "default", "only-a", "new-ns"))

    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(manifest.id)

    assert excinfo.value.reason == "snapshot_changed"
    assert await _mode() == "legacy"
    assert await _index_exists("graph_node_tenant_kind_name_idx")
    assert all(n.source_scope in (None, "global") for n in await _nodes())
    async with get_sessionmaker()() as session:
        stored = await load_manifest(session, manifest.id)
    assert stored is not None and (stored.status, stored.refusal_reason) == (
        "refused",
        "snapshot_changed",
    )
    closure = await find_dependents(_operator(), "cluster-a", kind="target")
    assert {n.name for n in closure} >= {"cluster-a", "default", "only-a", "new-ns"}


async def test_cutover_refuses_an_unavailable_or_deleted_target(scope_db: None) -> None:
    _a, b = await _legacy_graph()
    _FakeCluster.answers[b.id] = TimeoutError("cluster unreachable")
    incomplete = await stage_scope_repair()
    assert incomplete.status == "incomplete"
    assert [p.code for p in incomplete.plan.problems] == ["target_unavailable"]
    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(incomplete.id)
    assert excinfo.value.reason == "manifest_incomplete"

    _FakeCluster.answers[b.id] = _cluster("cluster-b", "default", "only-b")
    staged = await stage_scope_repair()
    await _run_sql(f"UPDATE targets SET deleted_at = now() WHERE id = '{b.id}'")
    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(staged.id)
    assert excinfo.value.reason == "target_unavailable"
    assert await _mode() == "legacy"
    assert await _index_exists("graph_node_tenant_kind_name_idx")


async def test_cutover_refuses_a_target_added_after_staging(scope_db: None) -> None:
    # The new target has no rows yet, so the graph fingerprint cannot
    # see it. The target set itself must be compared.
    await _legacy_graph()
    staged = await stage_scope_repair()
    c = await _add_target("cluster-c")
    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(staged.id)
    assert excinfo.value.reason == "target_added"
    assert excinfo.value.detail == str(c.id)
    assert await _mode() == "legacy"
    assert await _index_exists("graph_node_tenant_kind_name_idx")
    async with get_sessionmaker()() as session:
        stored = await load_manifest(session, staged.id)
    assert stored is not None and (stored.status, stored.refusal_reason) == (
        "refused",
        "target_added",
    )

    # Staging again asks the new target and the cut-over goes through.
    _FakeCluster.answers[c.id] = _cluster("cluster-c", "default")
    again = await stage_scope_repair()
    assert {t.target_id for t in again.plan.targets} >= {c.id}
    await cut_over(again.id)
    assert await _mode() == "scoped"
    nodes = {(n.source_scope, n.name) for n in await _nodes()}
    assert (f"target:{c.id}", "default") in nodes


async def test_target_added_during_cutover_waits_until_it_commits(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _legacy_graph()
    manifest = await stage_scope_repair()
    finalise = cutover_module._finalise_schema
    insert: list[asyncio.Task[Target]] = []
    finished_during_cutover: list[bool] = []

    async def _add_target_meanwhile(session: Any) -> None:
        insert.append(asyncio.create_task(_add_target("cluster-c")))
        await asyncio.sleep(1.0)
        finished_during_cutover.append(insert[0].done())
        await finalise(session)

    monkeypatch.setattr(cutover_module, "_finalise_schema", _add_target_meanwhile)
    await cut_over(manifest.id)

    assert finished_during_cutover == [False], "target writes wait while the cut-over runs"
    assert await _mode() == "scoped"
    c = await asyncio.wait_for(insert[0], timeout=30)
    assert await _scalar(f"SELECT deleted_at IS NULL FROM targets WHERE id = '{c.id}'") is True
    # The late target is not in the scoped graph until its own refresh.
    assert all(n.name != "cluster-c" for n in await _nodes())


async def test_cutover_refuses_a_malformed_scope(scope_db: None) -> None:
    await _legacy_graph()
    manifest = await stage_scope_repair()
    body = manifest.plan.model_dump(mode="json")
    body["nodes"][0]["scope"] = "target:not-a-uuid"
    await _set_manifest(manifest.id, body=body)

    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(manifest.id)

    assert excinfo.value.reason == "malformed_scope"
    assert await _mode() == "legacy"
    assert all(n.source_scope in (None, "global") for n in await _nodes())


async def test_cutover_refuses_an_unresolved_edge(scope_db: None) -> None:
    a, _b = await _legacy_graph()
    _FakeCluster.answers[a.id] = _cluster("cluster-a", "default", "only-a", dangling=True)
    manifest = await stage_scope_repair()
    assert manifest.status == "incomplete"
    assert [p.code for p in manifest.plan.problems] == ["unresolved_edge"]
    await _set_manifest(manifest.id, status="staged")

    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(manifest.id)

    assert excinfo.value.reason == "unresolved_edge"
    assert await _mode() == "legacy"
    assert await _index_exists("graph_node_tenant_kind_name_idx")


async def test_interrupted_cutover_rolls_back_then_rolls_forward(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _legacy_graph()
    before = {(n.id, n.source_scope, n.last_seen) for n in await _nodes()}
    manifest = await stage_scope_repair()

    async def _crash(session: Any) -> None:
        raise RuntimeError("connection lost mid cut-over")

    monkeypatch.setattr(cutover_module, "_finalise_schema", _crash)
    with pytest.raises(RuntimeError, match="connection lost"):
        await cut_over(manifest.id)

    assert {(n.id, n.source_scope, n.last_seen) for n in await _nodes()} == before
    assert await _mode() == "legacy"
    assert await _index_exists("graph_node_tenant_kind_name_idx")
    async with get_sessionmaker()() as session:
        stored = await load_manifest(session, manifest.id)
    assert stored is not None and stored.status == "staged"

    monkeypatch.undo()
    await cut_over(manifest.id)
    assert await _mode() == "scoped"


async def _seed(kind: str, name: str) -> GraphNode:
    async with get_sessionmaker()() as session:
        return (await create_or_get_node(session, _operator(), kind=kind, name=name)).node


async def test_soft_delete_after_cutover_stays_inside_the_target_scope(scope_db: None) -> None:
    a, b = await _legacy_graph()
    # A soft-deleted row a target still reports comes back at the cut-over;
    # one no target reports any more stays retired, set aside as legacy.
    await _run_sql("UPDATE graph_node SET last_seen = NULL WHERE name IN ('only-a', 'only-b')")
    _FakeCluster.answers[b.id] = _cluster("cluster-b", "default")
    await cut_over((await stage_scope_repair()).id)
    nodes = {(n.source_scope or "", n.name): n for n in await _nodes()}
    assert nodes[(f"target:{a.id}", "only-a")].last_seen is not None
    (only_b,) = [n for (scope, name), n in nodes.items() if name == "only-b"]
    assert only_b.source_scope == f"legacy:{only_b.id}" and only_b.last_seen is None

    await _refresh(a, _cluster("cluster-a", "only-a", "fresh"))

    nodes = {(n.source_scope or "", n.name): n for n in await _nodes()}
    assert nodes[(f"target:{a.id}", "default")].last_seen is None
    assert nodes[(f"target:{b.id}", "default")].last_seen is not None
    assert nodes[(f"target:{a.id}", "fresh")].source_scope_provenance == "refresh"
    assert (await _seed("vm", "jump-host")).source_scope == "global"
    with pytest.raises(AmbiguousNodeError):
        await _seed("namespace", "default")


async def test_rollback_guards_refuse_once_scoped(scope_db: None, async_pg_url: str) -> None:
    await _legacy_graph()
    manifest = await stage_scope_repair()
    await cut_over(manifest.id)

    with pytest.raises(CutoverRefusedError) as excinfo:
        await cut_over(manifest.id)
    assert excinfo.value.reason == "already_scoped"
    with pytest.raises(AlreadyScopedError):
        await stage_scope_repair()

    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_pg_url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0111"):
        await asyncio.to_thread(command.downgrade, cfg, "0110")
    assert await _mode() == "scoped"


async def test_curated_edge_to_a_merged_row_is_quarantined_with_history(scope_db: None) -> None:
    await _legacy_graph()
    merged = next(n for n in await _nodes() if n.name == "default")
    seed = await _seed("vault-role", "ops")
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            GraphEdge(
                id=uuid.uuid4(),
                tenant_id=TENANT,
                from_node_id=seed.id,
                to_node_id=merged.id,
                kind="authenticates-via",
                source="curated",
                properties={"note": "operator link"},
                discovered_by="op-scope",
                last_seen=datetime.now(UTC),
            )
        )
    manifest = await stage_scope_repair()
    quarantined = [e for e in manifest.plan.edges if e.action == "quarantine"]
    assert {e.source for e in quarantined} == {"auto", "curated"}
    async with get_sessionmaker()() as session:
        assert len(await list_edges(session, TENANT, source="curated")) == 1

    await cut_over(manifest.id)

    async with get_sessionmaker()() as session:
        curated = (
            await session.execute(sa.select(GraphEdge).where(GraphEdge.source == "curated"))
        ).scalar_one()
        history = (
            (
                await session.execute(
                    sa.select(GraphNodeHistory)
                    .where(GraphNodeHistory.node_id == merged.id)
                    .order_by(GraphNodeHistory.history_id)
                )
            )
            .scalars()
            .all()
        )
    assert curated.last_seen is not None and curated.to_node_id == merged.id
    assert history[-1].snapshot["after"]["source_scope"] == f"legacy:{merged.id}"
    assert len(history) >= 2, "the pre-cut-over history is kept"
    closure = await find_dependencies(_operator(), "ops", kind="vault-role")
    assert [n.name for n in closure] == ["ops"], "the legacy row is not a hop"
    async with get_sessionmaker()() as session:
        assert await list_edges(session, TENANT, source="curated") == []
        assert await list_edges(session, TENANT, from_ref="ops") == []


async def test_old_edge_to_a_target_that_stopped_reporting_the_row_is_removed(
    scope_db: None,
) -> None:
    a, b = await _legacy_graph()
    merged = next(n for n in await _nodes() if n.name == "default")
    cluster_b = next(n for n in await _nodes() if n.name == "cluster-b")
    async with get_sessionmaker()() as session:
        old_edge = (
            await session.execute(
                sa.select(GraphEdge).where(
                    GraphEdge.from_node_id == merged.id, GraphEdge.to_node_id == cluster_b.id
                )
            )
        ).scalar_one()
    _FakeCluster.answers[b.id] = _cluster("cluster-b", "only-b")

    manifest = await stage_scope_repair()
    decisions = {e.old_edge_id: (e.action, e.reason) for e in manifest.plan.edges}
    assert decisions[old_edge.id] == ("quarantine", "not_rediscovered")
    await cut_over(manifest.id)

    nodes = {(n.source_scope, n.name): n for n in await _nodes()}
    assert nodes[(f"target:{a.id}", "default")].id == merged.id, "one claimant adopts the row"
    async with get_sessionmaker()() as session:
        assert (await session.get(GraphEdge, old_edge.id)) is None
        tombstones = (
            (
                await session.execute(
                    sa.select(GraphEdgeHistory).where(
                        GraphEdgeHistory.snapshot["before"]["id"].as_string() == str(old_edge.id),
                        GraphEdgeHistory.change_kind == "removed",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(tombstones) == 1, "the deleted edge keeps a history tombstone"
    for src, dst in (("cluster-a", "cluster-b"), ("cluster-b", "cluster-a")):
        assert await find_path(_operator(), src, dst, from_kind="target", to_kind="target") is None
    closure = await find_dependents(_operator(), "cluster-b", kind="target")
    assert {n.name for n in closure} == {"cluster-b", "only-b"}


class _SwitchedCluster(_FakeCluster):
    """A populator that needs ``TOPOLOGY_ESTATE_GRAPH``, like Keycloak and Proxmox."""

    product = "fakeswitched"
    topology_requires_estate_graph_switch = True


async def test_switch_off_cutover_keeps_the_stored_nodes_of_a_switched_target(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_connector_v2(product="fakeswitched", version="", impl_id="", cls=_SwitchedCluster)
    target = Target(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        name="switched-a",
        aliases=[],
        product="fakeswitched",
        host="switched-a.example.test",
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(target)
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    await _refresh(target, _cluster("switched-a", "realm-users"))

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    # With the switch off the target is never asked.
    _FakeCluster.answers[target.id] = RuntimeError("discovery must not run")
    manifest = await stage_scope_repair()
    assert manifest.status == "staged"
    result = await cut_over(manifest.id)

    assert result.nodes.get("legacy", 0) == 0
    nodes = {(n.source_scope, n.kind, n.name): n for n in await _nodes()}
    kept = nodes[(f"target:{target.id}", "namespace", "realm-users")]
    assert kept.last_seen is not None
    closure = await find_dependents(_operator(), "switched-a", kind="target")
    assert {n.name for n in closure} == {"switched-a", "realm-users"}


async def _switched_target(name: str) -> Target:
    target = Target(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        name=name,
        aliases=[],
        product="fakeswitched",
        host=f"{name}.example.test",
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(target)
    return target


async def test_switch_off_cutover_keeps_both_paths_to_a_realm_two_targets_shared(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two switched targets reported a realm of the same name: each keeps its path."""
    register_connector_v2(product="fakeswitched", version="", impl_id="", cls=_SwitchedCluster)
    first = await _switched_target("switched-1")
    second = await _switched_target("switched-2")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    await _refresh(first, _cluster("switched-1", "realm-shared"))
    await _refresh(second, _cluster("switched-2", "realm-shared"))

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    for target in (first, second):
        _FakeCluster.answers[target.id] = RuntimeError("discovery must not run")
    manifest = await stage_scope_repair()
    assert manifest.status == "staged"
    await cut_over(manifest.id)

    for target in (first, second):
        closure = await find_dependents(_operator(), target.name, kind="target")
        assert {(n.name, n.source_scope) for n in closure if n.kind == "namespace"} == {
            ("realm-shared", f"target:{target.id}")
        }


async def test_switch_off_cutover_keeps_the_times_of_the_stored_rows(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored node and edge keep their own last_seen; the target was not asked."""
    register_connector_v2(product="fakeswitched", version="", impl_id="", cls=_SwitchedCluster)
    target = await _switched_target("switched-old")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    await _refresh(target, _cluster("switched-old", "realm-old"))
    week_ago = datetime.now(UTC) - timedelta(days=7)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            sa.update(GraphNode).where(GraphNode.tenant_id == TENANT).values(last_seen=week_ago)
        )
        await session.execute(
            sa.update(GraphEdge).where(GraphEdge.tenant_id == TENANT).values(last_seen=week_ago)
        )

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    _FakeCluster.answers[target.id] = RuntimeError("discovery must not run")
    await cut_over((await stage_scope_repair()).id)

    nodes = {(n.kind, n.name): n for n in await _nodes()}
    assert nodes[("namespace", "realm-old")].last_seen == week_ago
    assert nodes[("target", "switched-old")].last_seen == week_ago
    async with get_sessionmaker()() as session:
        (edge,) = (await session.execute(sa.select(GraphEdge))).scalars()
    assert edge.last_seen == week_ago


def _with(name: str, nodes: list[tuple[str, str]], edges: list[tuple[str, ...]]) -> TopologyHints:
    """A switched target's answer: its own node, *nodes*, and the *edges* between them."""
    return TopologyHints(
        discovered_at=datetime.now(UTC),
        nodes=(NodeHint(kind="target", name=name), *(NodeHint(kind=k, name=n) for k, n in nodes)),
        edges=tuple(
            EdgeHint(from_kind=a, from_name=b, to_kind=c, to_name=d, kind=kind)
            for a, b, c, d, kind in edges
        ),
    )


def _realm(name: str, *, provider: bool) -> TopologyHints:
    nodes = [("namespace", "apps")]
    edges = [("namespace", "apps", "target", name, "belongs-to")]
    if provider:
        nodes.append(("service", "google"))
        edges.append(("service", "google", "namespace", "apps", "belongs-to"))
    return _with(name, nodes, edges)


async def _cut_over_switched(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, TopologyHints]]
) -> dict[str, Target]:
    """Refresh switched targets in order with the switch on, then cut over with it off."""
    register_connector_v2(product="fakeswitched", version="", impl_id="", cls=_SwitchedCluster)
    targets = {name: await _switched_target(name) for name, _ in answers}
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    for name, hints in answers:
        await _refresh(targets[name], hints)
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    for target in targets.values():
        _FakeCluster.answers[target.id] = RuntimeError("discovery must not run")
    await cut_over((await stage_scope_repair()).id)
    return targets


async def _scoped_names(target: Target) -> set[tuple[str, str]]:
    return {
        (n.kind, n.name)
        for n in await _nodes()
        if n.source_scope == f"target:{target.id}" and n.last_seen is not None
    }


async def test_switch_off_cutover_gives_no_target_a_node_only_another_reported(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two targets share a realm; only the first has the provider; the second refreshed last."""
    targets = await _cut_over_switched(
        monkeypatch,
        [
            ("realm-1", _realm("realm-1", provider=True)),
            ("realm-2", _realm("realm-2", provider=False)),
        ],
    )

    assert await _scoped_names(targets["realm-1"]) == {("namespace", "apps"), ("service", "google")}
    assert await _scoped_names(targets["realm-2"]) == {("namespace", "apps")}


async def test_switch_off_cutover_gives_no_target_the_vms_of_another_on_a_shared_host(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Proxmox-like targets report a host of the same name; each keeps its own VMs."""

    def host(name: str, vm: str) -> TopologyHints:
        return _with(
            name,
            [("host", "pve"), ("vm", vm)],
            [("host", "pve", "target", name, "belongs-to"), ("vm", vm, "host", "pve", "runs-on")],
        )

    targets = await _cut_over_switched(
        monkeypatch, [("pve-1", host("pve-1", "vm-1")), ("pve-2", host("pve-2", "vm-2"))]
    )

    assert await _scoped_names(targets["pve-1"]) == {("host", "pve"), ("vm", "vm-1")}
    assert await _scoped_names(targets["pve-2"]) == {("host", "pve"), ("vm", "vm-2")}


async def test_switch_off_cutover_keeps_a_shared_node_further_away_only_for_the_last_target(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins what happens: both targets report the realm and the provider; the second is last.

    The stored rows cannot show that the first target reported the provider:
    the provider row carries the second target's id, and its one edge goes to
    the shared realm, not to the first target's own node. So the provider is
    kept only for the second target, and the first target loses it at the
    cut-over. The first target keeps its path to the realm.
    """
    targets = await _cut_over_switched(
        monkeypatch,
        [("both-1", _realm("both-1", provider=True)), ("both-2", _realm("both-2", provider=True))],
    )

    assert await _scoped_names(targets["both-1"]) == {("namespace", "apps")}
    assert await _scoped_names(targets["both-2"]) == {("namespace", "apps"), ("service", "google")}


async def _scoped_edges(target: Target) -> set[tuple[str, str, str]]:
    """The live edges between two live nodes of *target*'s scope, by node name."""
    nodes = {
        n.id: n.name
        for n in await _nodes()
        if n.source_scope == f"target:{target.id}" and n.last_seen is not None
    }
    async with get_sessionmaker()() as session:
        edges = (await session.execute(sa.select(GraphEdge))).scalars().all()
    return {
        (nodes[e.from_node_id], e.kind, nodes[e.to_node_id])
        for e in edges
        if e.last_seen is not None and e.from_node_id in nodes and e.to_node_id in nodes
    }


async def test_switch_off_cutover_keeps_an_edge_between_shared_nodes_only_for_the_last_target(
    scope_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins what happens: both targets report a host that mounts its datastore; the second is last.

    The host and the datastore are shared rows that carry the second target's
    id. Both link to each target's own node, so both targets keep them. The
    edge between them touches no node of the first target, so the stored rows
    cannot show that the first target reported it: only the second target
    keeps the ``mounts`` edge.
    """

    def host(name: str) -> TopologyHints:
        return _with(
            name,
            [("host", "pve"), ("datastore", "pve:local")],
            [
                ("host", "pve", "target", name, "belongs-to"),
                ("datastore", "pve:local", "target", name, "belongs-to"),
                ("host", "pve", "datastore", "pve:local", "mounts"),
            ],
        )

    targets = await _cut_over_switched(
        monkeypatch, [("pve-1", host("pve-1")), ("pve-2", host("pve-2"))]
    )

    shared = {("host", "pve"), ("datastore", "pve:local")}
    assert await _scoped_names(targets["pve-1"]) == shared
    assert await _scoped_names(targets["pve-2"]) == shared
    assert ("pve", "mounts", "pve:local") not in await _scoped_edges(targets["pve-1"])
    assert ("pve", "mounts", "pve:local") in await _scoped_edges(targets["pve-2"])
