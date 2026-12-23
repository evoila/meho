# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How the topology graph is grouped and nested (``topology/grouping.py``)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import pairwise

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.topology.grouping import (
    UNASSIGNED_LABEL,
    TopologyGroup,
    TopologyGrouping,
    load_topology_grouping,
)

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _Estate:
    """Rows of one tenant, saved together by :func:`_save`."""

    def __init__(self) -> None:
        self.tenant_id = uuid.uuid4()
        self.targets: list[Target] = []
        self.nodes: list[GraphNode] = []
        self.edges: list[GraphEdge] = []

    def target(self, name: str, *, deleted: bool = False) -> uuid.UUID:
        row = Target(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            name=name,
            product="vmware",
            host=f"{name}.example.com",
            port=443,
            auth_model="shared_service_account",
            deleted_at=_NOW if deleted else None,
        )
        self.targets.append(row)
        return row.id

    def node(
        self,
        name: str,
        *,
        kind: str = "vm",
        target: uuid.UUID | None = None,
        scope: str | None = None,
        source: str = "auto",
        live: bool = True,
        node_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        row = GraphNode(
            id=node_id or uuid.uuid4(),
            tenant_id=self.tenant_id,
            kind=kind,
            name=name,
            target_id=target,
            source=source,
            properties={},
            discovered_by="vmware",
            first_seen=_NOW,
            last_seen=_NOW if live else None,
            source_scope=scope,
        )
        self.nodes.append(row)
        return row.id

    def edge(
        self,
        from_id: uuid.UUID,
        kind: str,
        to_id: uuid.UUID,
        *,
        live: bool = True,
        discovered_by: str = "vmware",
        properties: dict[str, object] | None = None,
    ) -> uuid.UUID:
        row = GraphEdge(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            from_node_id=from_id,
            to_node_id=to_id,
            kind=kind,
            source="auto",
            properties=properties or {},
            discovered_by=discovered_by,
            first_seen=_NOW,
            last_seen=_NOW if live else None,
        )
        self.edges.append(row)
        return row.id


async def _save(*estates: _Estate) -> None:
    async with get_sessionmaker()() as session:
        for estate in estates:
            session.add(
                Tenant(id=estate.tenant_id, slug=f"t-{estate.tenant_id.hex[:8]}", name="Tenant")
            )
        await session.flush()
        for rows in ("targets", "nodes", "edges"):
            for estate in estates:
                session.add_all(getattr(estate, rows))
            await session.flush()
        await session.commit()


async def _load(tenant_id: uuid.UUID) -> TopologyGrouping:
    async with get_sessionmaker()() as session:
        return await load_topology_grouping(session, tenant_id)


def _group(grouping: TopologyGrouping, target_id: uuid.UUID | None) -> TopologyGroup:
    (found,) = [g for g in grouping.groups if g.target_id == target_id]
    return found


# --- groups ---------------------------------------------------------------


async def test_a_target_group_holds_its_global_target_node_and_its_scoped_nodes() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    root = est.node("vc-a", kind="target", target=vc, scope="global")
    vm = est.node("app-01", target=vc, scope=f"target:{vc}")
    unresolved = est.node("app-02", target=vc, scope=None)
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert [g.target_id for g in grouping.groups] == [vc]
    group = grouping.groups[0]
    assert group.label == "vc-a"
    assert group.target_node_ids == (root,)
    assert set(group.node_ids) == {root, vm, unresolved}


async def test_the_group_follows_target_id_when_the_scope_names_another_target() -> None:
    est = _Estate()
    owner, other = est.target("vc-a"), est.target("vc-b")
    vm = est.node("app-01", target=owner, scope=f"target:{other}")
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert grouping.nodes[vm].target_id == owner
    assert [g.target_id for g in grouping.groups] == [owner]


async def test_a_deleted_target_and_a_new_one_with_the_same_name_are_two_groups() -> None:
    est = _Estate()
    old, new = est.target("vc-a", deleted=True), est.target("vc-a")
    old_vm = est.node("app-old", target=old)
    new_vm = est.node("app-new", target=new)
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert [g.label for g in grouping.groups] == ["vc-a", "vc-a"]
    assert _group(grouping, old).node_ids == (old_vm,)
    assert _group(grouping, new).node_ids == (new_vm,)


async def test_nodes_without_a_target_are_in_the_unassigned_group_at_the_end() -> None:
    est = _Estate()
    # A real target may have the label of the group, or sort after it.
    named_alike, last = est.target(UNASSIGNED_LABEL), est.target("zz-last")
    est.node("app-01", target=named_alike)
    est.node("app-02", target=last)
    seeded = est.node("rack-7", kind="rack", source="curated", scope="global")
    # A curated node with the name of a target is not matched to it.
    alike = est.node("zz-last", kind="target", source="curated", scope="global")
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert [g.target_id for g in grouping.groups] == [named_alike, last, None]
    unassigned = grouping.groups[-1]
    assert unassigned.label == UNASSIGNED_LABEL
    assert set(unassigned.node_ids) == {seeded, alike}
    assert unassigned.target_node_ids == ()


async def test_a_curated_node_that_belongs_to_a_target_stays_in_that_group() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    vm = est.node("app-01", target=vc, source="curated")
    await _save(est)

    assert (await _load(est.tenant_id)).nodes[vm].target_id == vc


async def test_an_empty_graph_has_no_groups() -> None:
    est = _Estate()
    est.target("vc-without-nodes")
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert (grouping.groups, dict(grouping.nodes), grouping.edges) == ((), {}, ())
    assert grouping.asset_count == 0


async def test_legacy_and_gone_rows_are_left_out() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    vm = est.node("app-01", target=vc)
    legacy_id = uuid.uuid4()
    est.node("ns-old", kind="namespace", target=vc, scope=f"legacy:{legacy_id}", node_id=legacy_id)
    gone = est.node("app-gone", target=vc, live=False)
    est.edge(vm, "same-as", legacy_id)
    est.edge(vm, "runs-on", gone)
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert set(grouping.nodes) == {vm}
    assert grouping.edges == ()
    assert (grouping.asset_count, grouping.nodes[vm].host_ids) == (1, ())


# --- edges and parents ----------------------------------------------------


async def test_containment_gives_a_parent_and_placement_gives_a_host() -> None:
    est = _Estate()
    pod = est.node("web", kind="pod")
    namespace = est.node("shop", kind="namespace")
    worker = est.node("worker-1", kind="node")
    vault = est.node("shop-role", kind="vault-role")
    database = est.node("orders", kind="database")
    kinds = {
        est.edge(pod, "belongs-to", namespace): "containment",
        est.edge(pod, "runs-on", worker): "placement",
        est.edge(pod, "authenticates-via", vault): "dependency",
        est.edge(pod, "depends-on", database): "unknown",
    }
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert {e.id: e.relation_class for e in grouping.edges} == kinds
    node = grouping.nodes[pod]
    assert (node.parent_state, node.parent_id) == ("one", namespace)
    assert node.parent_ids == (namespace,)
    assert node.host_ids == (worker,)
    # The other end of an edge gets no parent and no host from it.
    for other in (namespace, worker, vault, database):
        assert grouping.nodes[other].parent_state == "none"
        assert grouping.nodes[other].host_ids == ()


async def test_more_than_one_parent_or_host_is_listed_and_none_is_picked() -> None:
    est = _Estate()
    app = est.node("app", kind="application")
    project, cluster = est.node("p", kind="project"), est.node("c", kind="cluster")
    host_a, host_b = est.node("h1", kind="host"), est.node("h2", kind="host")
    est.edge(app, "belongs-to", project)
    est.edge(app, "belongs-to", cluster)
    est.edge(app, "runs-on", host_a)
    est.edge(app, "runs-on", host_b)
    await _save(est)

    node = (await _load(est.tenant_id)).nodes[app]

    assert (node.parent_state, node.parent_id) == ("many", None)
    assert node.parent_ids == tuple(sorted((project, cluster)))
    assert node.host_ids == tuple(sorted((host_a, host_b)))


async def test_nodes_in_a_containment_loop_get_no_parent() -> None:
    est = _Estate()
    a, b, c = (est.node(name, kind="folder") for name in "abc")
    below = est.node("below", kind="folder")
    itself = est.node("itself", kind="folder")
    for child, parent in ((a, b), (b, c), (c, a), (below, a), (itself, itself)):
        est.edge(child, "belongs-to", parent)
    await _save(est)

    nodes = (await _load(est.tenant_id)).nodes

    for node_id in (a, b, c, itself):
        assert (nodes[node_id].parent_state, nodes[node_id].parent_id) == ("loop", None)
    assert nodes[a].parent_ids == (b,)
    # The node below the loop is not in it and keeps its real parent.
    assert (nodes[below].parent_state, nodes[below].parent_id) == ("one", a)


async def test_parent_links_come_to_an_end_when_a_loop_node_has_two_parents() -> None:
    est = _Estate()
    a, b, c = (est.node(name, kind="folder") for name in "abc")
    for child, parent in ((a, b), (b, a), (b, c)):
        est.edge(child, "belongs-to", parent)
    await _save(est)

    nodes = (await _load(est.tenant_id)).nodes

    assert (nodes[b].parent_state, nodes[b].parent_id) == ("many", None)
    assert nodes[a].parent_id == b


async def test_a_long_parent_chain_does_not_fail() -> None:
    est = _Estate()
    chain = [est.node(f"level-{i:04}", kind="folder") for i in range(1500)]
    for child, parent in pairwise(chain):
        est.edge(child, "belongs-to", parent)
        est.edge(child, "same-as", parent)
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert grouping.nodes[chain[0]].parent_id == chain[1]
    assert grouping.nodes[chain[-1]].parent_state == "none"
    assert grouping.asset_count == 1


async def test_a_parent_that_is_not_in_the_live_graph_is_reported_as_missing() -> None:
    est = _Estate()
    legacy_id = uuid.uuid4()
    est.node("old", kind="folder", scope=f"legacy:{legacy_id}", node_id=legacy_id)
    gone = est.node("gone", kind="folder", live=False)
    here = est.node("here", kind="folder")
    in_gone, in_legacy, in_both = (est.node(name) for name in ("vm-1", "vm-2", "vm-3"))
    est.edge(in_gone, "belongs-to", gone)
    est.edge(in_legacy, "belongs-to", legacy_id)
    est.edge(in_both, "belongs-to", gone)
    est.edge(in_both, "belongs-to", here)
    await _save(est)

    grouping = await _load(est.tenant_id)

    for node_id in (in_gone, in_legacy):
        node = grouping.nodes[node_id]
        assert (node.parent_state, node.parent_id, node.parent_ids) == ("missing", None, ())
    assert grouping.nodes[in_both].parent_id == here


async def test_gone_and_replaced_edges_do_not_count() -> None:
    est = _Estate()
    vm = est.node("app-01")
    right, wrong, old = (est.node(n, kind="folder") for n in ("right", "wrong", "old"))
    est.edge(vm, "belongs-to", right)
    est.edge(vm, "belongs-to", wrong, properties={"superseded_by": str(uuid.uuid4())})
    est.edge(vm, "belongs-to", old, live=False)
    est.edge(vm, "same-as", wrong, properties={"superseded_by": str(uuid.uuid4())})
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert [e.to_node_id for e in grouping.edges] == [right]
    assert grouping.nodes[vm].parent_id == right
    assert grouping.asset_count == 4


# --- one asset reported by several targets --------------------------------


async def test_one_asset_that_several_targets_report_counts_once() -> None:
    est = _Estate()
    vc, nsx, edr = est.target("vc-a"), est.target("nsx-a"), est.target("edr-a")
    host_vc = est.node("esx-1", kind="host", target=vc)
    host_nsx = est.node("esx-1-tn", kind="host", target=nsx)
    agent = est.node("esx-1-agent", kind="security-agent", target=edr)
    alone = est.node("esx-2", kind="host", target=vc)
    # Three reports in a circle: each pair is linked, in mixed directions.
    est.edge(host_vc, "same-as", host_nsx)
    est.edge(agent, "same-as", host_nsx)
    est.edge(host_vc, "same-as", agent)
    await _save(est)

    grouping = await _load(est.tenant_id)

    assert grouping.asset_count == 2
    shared = {host_vc, host_nsx, agent}
    assert {grouping.nodes[n].asset_id for n in shared} == {min(shared)}
    assert grouping.nodes[alone].asset_id == alone
    # Every report stays in the group of the target that made it.
    assert [grouping.nodes[n].target_id for n in (host_vc, host_nsx, agent)] == [vc, nsx, edr]
    assert _group(grouping, vc).asset_count == 2
    assert _group(grouping, nsx).asset_count == 1
    # A same-as edge is no parent.
    assert all(node.parent_state == "none" for node in grouping.nodes.values())


async def test_two_reports_of_one_asset_in_the_same_group_count_once() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    est.edge(est.node("a", target=vc), "same-as", est.node("b", target=vc))
    await _save(est)

    group = _group(await _load(est.tenant_id), vc)

    assert (len(group.node_ids), group.asset_count) == (2, 1)


@pytest.mark.parametrize(("switch", "assets"), [("true", 2), ("false", 3)])
async def test_stitched_edges_count_only_while_the_estate_graph_is_on(
    monkeypatch: pytest.MonkeyPatch, switch: str, assets: int
) -> None:
    est = _Estate()
    a, b, c, d = (est.node(name, kind="host") for name in "abcd")
    est.edge(a, "same-as", b, discovered_by="stitcher")
    est.edge(c, "same-as", d)
    await _save(est)
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", switch)
    get_settings.cache_clear()

    assert (await _load(est.tenant_id)).asset_count == assets


# --- other tenants and failed reads ---------------------------------------


async def test_a_second_tenant_with_the_same_names_is_never_mixed_in() -> None:
    mine, theirs = _Estate(), _Estate()
    ids: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = {}
    for est in (mine, theirs):
        vc = est.target("vc-a")
        vm = est.node("app-01", target=vc)
        folder = est.node("folder-1", kind="folder", target=vc)
        est.edge(vm, "belongs-to", folder)
        ids[est.tenant_id] = (vc, vm, folder)
    await _save(mine, theirs)

    for est in (mine, theirs):
        vc, vm, folder = ids[est.tenant_id]
        grouping = await _load(est.tenant_id)
        assert [g.target_id for g in grouping.groups] == [vc]
        assert set(grouping.nodes) == {vm, folder}
        assert [e.from_node_id for e in grouping.edges] == [vm]
    assert (await _load(uuid.uuid4())).groups == ()


async def test_rows_that_point_into_another_tenant_show_nothing_of_it() -> None:
    mine, theirs = _Estate(), _Estate()
    their_target = theirs.target("their-secret-name")
    their_node = theirs.node("their-vm", kind="folder", target=their_target)
    # Broken rows: the database does not check that both ends are one tenant's.
    vm = mine.node("app-01", target=their_target)
    mine.edge(vm, "belongs-to", their_node)
    mine.edge(vm, "same-as", their_node)
    theirs.edge(vm, "runs-on", their_node)
    await _save(mine, theirs)

    grouping = await _load(mine.tenant_id)

    assert [(g.target_id, g.label) for g in grouping.groups] == [(None, UNASSIGNED_LABEL)]
    assert grouping.edges == ()
    node = grouping.nodes[vm]
    assert (node.parent_state, node.parent_ids, node.host_ids) == ("missing", (), ())
    assert "their" not in repr(grouping)
    assert str(their_node) not in repr(grouping)
    assert str(their_target) not in repr(grouping)


@pytest.mark.parametrize("table", ["graph_node", "graph_edge", "targets"])
async def test_a_failed_read_raises_and_gives_no_partial_graph(table: str) -> None:
    est = _Estate()
    est.node("app-01")
    await _save(est)

    async with get_sessionmaker()() as session:
        await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))
        with pytest.raises(OperationalError):
            await load_topology_grouping(session, est.tenant_id)
        await session.rollback()
