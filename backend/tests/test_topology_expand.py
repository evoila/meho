# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Opening a group or a node of the topology graph (``topology/expand.py``)."""

from __future__ import annotations

import json
import random
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text, update
from sqlalchemy.exc import OperationalError

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode
from meho_backplane.settings import get_settings
from meho_backplane.topology import expand
from meho_backplane.topology.expand import (
    MAX_EXPAND_NODES,
    InvalidExpandCursorError,
    PlaceNotFoundError,
    TopologyExpansion,
    read_expansion,
)
from meho_backplane.topology.grouping import GroupedNode, load_topology_grouping
from tests.test_topology_grouping import _Estate, _save

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _id(number: int) -> uuid.UUID:
    """An id whose place in the order the test chooses."""
    return uuid.UUID(int=number)


def _names(page: TopologyExpansion) -> list[str]:
    return [node.name for node in page.nodes]


async def _retire(*node_ids: uuid.UUID) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(GraphNode).where(GraphNode.id.in_(node_ids)).values(last_seen=None)
        )


async def _add_node(
    tenant_id: uuid.UUID, target_id: uuid.UUID, node_id: uuid.UUID, name: str
) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            GraphNode(
                id=node_id,
                tenant_id=tenant_id,
                kind="vm",
                name=name,
                target_id=target_id,
                discovered_by="vmware",
                first_seen=_NOW,
                last_seen=_NOW,
            )
        )


# --- what is inside -------------------------------------------------------


async def test_a_group_opens_to_its_top_nodes_and_a_node_to_the_nodes_in_it() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    cluster = est.node("cluster-1", kind="cluster", target=vc)
    host = est.node("esxi-1", kind="host", target=vc)
    est.node("loose", target=vc)
    est.edge(host, "belongs-to", cluster)
    await _save(est)

    top = await read_expansion(est.tenant_id, group=vc)
    inside = await read_expansion(est.tenant_id, parent_id=cluster)

    assert {n.name: n.child_count for n in top.nodes} == {"cluster-1": 1, "loose": 0}
    assert (top.group, top.group_label, top.parent_id) == (vc, "vc-a", None)
    assert (top.returned_count, top.total_count, top.complete) == (2, 2, True)
    assert (top.limit_reason, top.next_cursor) == (None, None)
    assert _names(inside) == ["esxi-1"]
    assert (inside.group, inside.parent_id) == (vc, cluster)


async def test_a_node_that_cannot_be_nested_is_at_the_top_and_says_why() -> None:
    est = _Estate()
    vc, other = est.target("vc-a"), est.target("vc-b")
    one, two = (est.node(n, kind="cluster", target=vc) for n in ("one", "two"))
    abroad = est.node("abroad", kind="cluster", target=other)
    gone = est.node("gone", kind="cluster", target=vc, live=False)
    loop_a, loop_b = est.node("loop-a", target=vc), est.node("loop-b", target=vc)
    in_loop = est.node("under-loop", target=vc)
    itself = est.node("itself", target=vc)
    shared, lost, foreign = (est.node(n, target=vc) for n in ("shared", "lost", "foreign"))
    for start, end in (
        (shared, one),
        (shared, two),
        (lost, gone),
        (foreign, abroad),
        (loop_a, loop_b),
        (loop_b, loop_a),
        (in_loop, loop_a),
        (itself, itself),
    ):
        est.edge(start, "belongs-to", end)
    await _save(est)

    top = await read_expansion(est.tenant_id, group=vc)

    assert {n.name: n.parent_state for n in top.nodes} == {
        "one": "none",
        "two": "none",
        "shared": "many",
        "lost": "missing",
        "foreign": "one",
        "loop-a": "loop",
        "loop-b": "loop",
        "itself": "loop",
    }
    assert _names(await read_expansion(est.tenant_id, parent_id=loop_a)) == ["under-loop"]
    # The other group does not get the node, but the edge to it is shown.
    assert (await read_expansion(est.tenant_id, parent_id=abroad)).total_count == 0
    (edge,) = (await read_expansion(est.tenant_id, group=other)).edges
    assert (edge.from_node_id, edge.to_node_id, edge.crosses_boundary) == (foreign, abroad, True)
    # The edges that the nesting cannot show are all listed.
    assert top.edges_total_count == 6


async def test_opening_everything_gives_each_node_once_where_the_rules_put_it() -> None:
    rng = random.Random(475)
    est = _Estate()
    groups = [est.target("vc-a"), est.target("vc-b"), None]
    # Few edges in some of the lots and many in others: chains, loops, two parents.
    for lot in range(12):
        ids = [
            est.node(f"n-{lot}-{i}", target=rng.choice(groups), live=rng.random() > 0.1)
            for i in range(10)
        ]
        pairs = {(rng.choice(ids), rng.choice(ids)) for _ in range(2 + lot)}
        for start, end in pairs:
            est.edge(start, "belongs-to", end)
    await _save(est)
    async with get_sessionmaker()() as session:
        ruled = await load_topology_grouping(session, est.tenant_id)
    assert {n.parent_state for n in ruled.nodes.values()} == {
        "one",
        "none",
        "many",
        "loop",
        "missing",
    }

    found: dict[uuid.UUID, tuple[object, uuid.UUID | None, str]] = {}
    todo: list[dict[str, object]] = [{"group": group or "unassigned"} for group in groups]
    while todo:
        page = await read_expansion(est.tenant_id, **todo.pop())  # type: ignore[arg-type]
        assert page.complete
        for node in page.nodes:
            assert node.id not in found
            found[node.id] = (page.group, page.parent_id, node.parent_state)
            if node.child_count:
                todo.append({"parent_id": node.id})

    def shown_parent(node: GroupedNode) -> uuid.UUID | None:
        parent = ruled.nodes[node.parent_id] if node.parent_id else None
        return parent.id if parent and parent.target_id == node.target_id else None

    assert found == {
        node.id: (node.target_id or "unassigned", shown_parent(node), node.parent_state)
        for node in ruled.nodes.values()
    }


async def test_the_unassigned_group_and_a_target_without_nodes_are_empty_not_missing() -> None:
    est = _Estate()
    vc, empty, old = est.target("vc-a"), est.target("empty"), est.target("old", deleted=True)
    est.node("app-1", target=vc)
    est.node("app-old", target=old)
    await _save(est)

    for group in ("unassigned", empty):
        page = await read_expansion(est.tenant_id, group=group)  # type: ignore[arg-type]
        assert (page.nodes, page.edges, page.total_count, page.complete) == ([], [], 0, True)
    assert _names(await read_expansion(est.tenant_id, group=old)) == ["app-old"]


# --- pages ----------------------------------------------------------------


async def _numbered(count: int) -> tuple[_Estate, uuid.UUID]:
    """One target with nodes ``n-10``, ``n-20``, ... in the order of their ids."""
    est = _Estate()
    vc = est.target("vc-a")
    for number in range(10, count * 10 + 1, 10):
        est.node(f"n-{number}", target=vc, node_id=_id(number))
    await _save(est)
    return est, vc


async def test_the_pages_hold_every_node_once_in_the_order_of_the_ids() -> None:
    est, vc = await _numbered(5)
    pages = [await read_expansion(est.tenant_id, group=vc, limit=2)]
    while pages[-1].next_cursor:
        # Another page size does not matter to the cursor.
        cursor = pages[-1].next_cursor
        pages.append(await read_expansion(est.tenant_id, group=vc, limit=1, cursor=cursor))

    assert [_names(page) for page in pages] == [["n-10", "n-20"], ["n-30"], ["n-40"], ["n-50"]]
    assert [page.limit_reason for page in pages] == ["page_limit"] * 3 + [None]
    assert [page.complete for page in pages] == [False, False, False, True]
    assert {page.total_count for page in pages} == {5}


async def test_nodes_that_come_and_go_ahead_of_the_cursor_do_not_disturb_the_pages() -> None:
    est, vc = await _numbered(5)
    first = await read_expansion(est.tenant_id, group=vc, limit=2)
    await _add_node(est.tenant_id, vc, _id(35), "n-35")
    await _retire(_id(40))

    second = await read_expansion(est.tenant_id, group=vc, cursor=first.next_cursor)

    assert _names(second) == ["n-30", "n-35", "n-50"]
    assert (second.total_count, second.complete, second.limit_reason) == (5, True, None)


@pytest.mark.parametrize("change", ["came", "went", "swapped", "last one went"])
async def test_a_change_behind_the_cursor_is_reported_on_every_later_page(change: str) -> None:
    est, vc = await _numbered(5)
    first = await read_expansion(est.tenant_id, group=vc, limit=2)
    if change in ("came", "swapped"):
        await _add_node(est.tenant_id, vc, _id(15), "n-15")
    if change in ("went", "swapped"):
        await _retire(_id(10))
    if change == "last one went":
        await _retire(_id(20))

    second = await read_expansion(est.tenant_id, group=vc, limit=2, cursor=first.next_cursor)
    last = await read_expansion(est.tenant_id, group=vc, limit=2, cursor=second.next_cursor)

    assert (_names(second), _names(last)) == (["n-30", "n-40"], ["n-50"])
    assert (last.next_cursor, last.complete, last.limit_reason) == (None, False, "changed")


async def test_when_the_rest_went_away_the_last_page_is_empty_and_complete() -> None:
    est, vc = await _numbered(3)
    first = await read_expansion(est.tenant_id, group=vc, limit=2)
    await _retire(_id(30))

    last = await read_expansion(est.tenant_id, group=vc, cursor=first.next_cursor)

    assert (last.nodes, last.edges, last.total_count, last.complete) == ([], [], 2, True)


async def test_the_page_size_has_a_ceiling() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    for number in range(1, MAX_EXPAND_NODES + 2):
        est.node(f"n-{number}", target=vc)
    await _save(est)

    assert (await read_expansion(est.tenant_id, group=vc)).returned_count == 150
    page = await read_expansion(est.tenant_id, group=vc, limit=MAX_EXPAND_NODES)
    assert (page.returned_count, page.total_count, page.complete) == (250, 251, False)
    for limit in (0, -1, MAX_EXPAND_NODES + 1):
        with pytest.raises(ValueError, match="limit"):
            await read_expansion(est.tenant_id, group=vc, limit=limit)


# --- the cursor -----------------------------------------------------------


async def test_a_changed_or_foreign_cursor_is_refused() -> None:
    est, vc = await _numbered(4)
    other = _Estate()
    theirs = other.target("vc-a")
    other.node("app-1", target=theirs)
    await _save(other)
    cursor = (await read_expansion(est.tenant_id, group=vc, limit=2)).next_cursor
    assert cursor is not None
    assert str(_id(20)) not in cursor

    box = Fernet(get_settings().ui_session_encryption_key.get_secret_value())
    held = json.loads(box.decrypt(cursor))
    forged = {
        "cut short": cursor[:-8],
        "one letter": cursor[:40] + ("A" if cursor[40] != "A" else "B") + cursor[41:],
        "not a cursor": "n-20",
        "empty": "",
        "not ascii": "ü" * 40,
        "another key": Fernet(Fernet.generate_key()).encrypt(json.dumps(held).encode()).decode(),
        "another use": box.encrypt(json.dumps(held | {"use": "run"}).encode()).decode(),
        "another tenant": box.encrypt(
            json.dumps(held | {"tenant": str(other.tenant_id)}).encode()
        ).decode(),
    }
    for what, token in forged.items():
        with pytest.raises(InvalidExpandCursorError):
            await read_expansion(est.tenant_id, group=vc, cursor=token)
            pytest.fail(what)

    # The real cursor, but for another place or by another tenant.
    for tenant_id, opened in (
        (est.tenant_id, {"group": "unassigned"}),
        (est.tenant_id, {"parent_id": _id(10)}),
        (est.tenant_id, {"parent_id": vc}),
        (other.tenant_id, {"group": theirs}),
        (other.tenant_id, {"group": vc}),
    ):
        with pytest.raises(InvalidExpandCursorError):
            await read_expansion(tenant_id, cursor=cursor, **opened)  # type: ignore[arg-type]


# --- edges ----------------------------------------------------------------


async def test_edges_say_whether_they_leave_the_opened_node() -> None:
    est = _Estate()
    vc, k8s = est.target("vc-a"), est.target("k8s-a")
    cluster = est.node("cluster-1", kind="cluster", target=vc)
    vm_1 = est.node("vm-1", target=vc, node_id=_id(1))
    vm_2 = est.node("vm-2", target=vc, node_id=_id(2))
    host = est.node("esxi-1", kind="host", target=vc)
    space = est.node("default", kind="namespace", target=k8s)
    pod = est.node("web-0", kind="pod", target=k8s)
    est.edge(pod, "belongs-to", space)
    for vm in (vm_1, vm_2):
        est.edge(vm, "belongs-to", cluster)
    peer = est.edge(vm_1, "replicates-to", vm_2)
    placed = est.edge(vm_1, "runs-on", host)
    used = est.edge(pod, "depends-on", vm_1)
    managed = est.edge(vm_1, "managed-by", cluster)
    est.edge(space, "depends-on", host)  # Not an edge of a listed node.
    await _save(est)

    page = await read_expansion(est.tenant_id, parent_id=cluster)

    # Only the "belongs-to" that the nesting shows is left out.
    assert {e.id: (e.crosses_boundary, e.relation_class) for e in page.edges} == {
        peer: (False, "unknown"),
        placed: (True, "placement"),
        used: (True, "unknown"),
        managed: (True, "unknown"),
    }
    assert [e.id for e in page.edges] == sorted(e.id for e in page.edges)
    assert (page.edges_returned_count, page.edges_total_count, page.edges_complete) == (4, 4, True)
    assert {n.id: (n.name, n.group, n.parent_id) for n in page.other_nodes} == {
        host: ("esxi-1", vc, None),
        pod: ("web-0", k8s, space),
        cluster: ("cluster-1", vc, None),
    }

    # On a page of its own, the edge to the next page's node is still there.
    first = await read_expansion(est.tenant_id, parent_id=cluster, limit=1)
    assert {e.id for e in first.edges} == {peer, placed, used, managed}
    assert not next(e for e in first.edges if e.id == peer).crosses_boundary
    assert vm_2 in {n.id for n in first.other_nodes}


async def test_an_edge_to_a_node_deeper_inside_does_not_cross_the_boundary() -> None:
    est = _Estate()
    vc, other = est.target("vc-a"), est.target("vc-b")
    site, cluster, host = (est.node(n, kind=n, target=vc) for n in ("site", "cluster", "host"))
    vm, loose = est.node("vm", target=vc), est.node("loose", target=vc)
    abroad = est.node("abroad", target=other)
    est.edge(cluster, "belongs-to", site)
    est.edge(host, "belongs-to", cluster)
    est.edge(vm, "belongs-to", site)
    deeper = est.edge(vm, "runs-on", host)
    beside = est.edge(loose, "runs-on", host)
    away = est.edge(vm, "depends-on", abroad)
    await _save(est)

    in_group = await read_expansion(est.tenant_id, group=vc)
    in_site = await read_expansion(est.tenant_id, parent_id=site)
    in_cluster = await read_expansion(est.tenant_id, parent_id=cluster)

    def crossing(page: TopologyExpansion) -> dict[uuid.UUID, bool]:
        return {edge.id: edge.crosses_boundary for edge in page.edges}

    assert crossing(in_group) == {beside: False}
    assert crossing(in_site) == {deeper: False, away: True}
    assert crossing(in_cluster) == {deeper: True, beside: True}


async def test_rows_that_are_not_live_are_in_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    est = _Estate()
    vc = est.target("vc-a")
    vm, host = est.node("vm-1", target=vc), est.node("esxi-1", kind="host", target=vc)
    gone = est.node("gone", target=vc, live=False)
    old = uuid.uuid4()
    est.node("old", target=vc, scope=f"legacy:{old}", node_id=old)
    est.edge(vm, "runs-on", gone)
    est.edge(vm, "runs-on", old)
    est.edge(vm, "mounts", host, live=False)
    est.edge(vm, "routes-via", host, properties={"superseded_by": str(uuid.uuid4())})
    kept = est.edge(vm, "runs-on", host, properties={"superseded_by": None})
    stitched = est.edge(vm, "same-as", host, discovered_by="stitcher")
    await _save(est)

    page = await read_expansion(est.tenant_id, group=vc)
    assert sorted(_names(page)) == ["esxi-1", "vm-1"]
    assert ({e.id for e in page.edges}, page.edges_total_count) == ({kept, stitched}, 2)
    for node_id in (gone, old):
        with pytest.raises(PlaceNotFoundError):
            await read_expansion(est.tenant_id, parent_id=node_id)

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    page = await read_expansion(est.tenant_id, group=vc)
    assert [e.id for e in page.edges] == [kept]


async def test_left_out_edges_are_counted_and_the_last_page_still_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(expand, "MAX_EXPAND_EDGES", 3)
    est = _Estate()
    vc, other = est.target("vc-a"), est.target("vc-b")
    host = est.node("esxi-1", kind="host", target=vc, node_id=_id(1))
    est.node("lonely", target=vc, node_id=_id(2))
    parents = [est.node(f"p-{i}", target=other) for i in range(2)]
    edges = [est.edge(host, "belongs-to", parent) for parent in parents]
    edges += [est.edge(est.node(f"vm-{i}", target=other), "runs-on", host) for i in range(4)]
    await _save(est)

    first = await read_expansion(est.tenant_id, group=vc, limit=1)
    last = await read_expansion(est.tenant_id, group=vc, limit=1, cursor=first.next_cursor)
    both = await read_expansion(est.tenant_id, group=vc)

    assert [e.id for e in first.edges] == sorted(edges)[:3]
    assert (first.edges_returned_count, first.edges_total_count) == (3, 6)
    assert (first.edges_complete, first.limit_reason) == (False, "page_limit")
    assert (last.edges_complete, last.edges_total_count) == (True, 0)
    for page in (last, both):
        assert (page.next_cursor, page.complete, page.limit_reason) == (None, False, "edge_limit")


# --- tenants, secrets, errors ---------------------------------------------


async def test_a_second_tenant_sees_nothing_of_the_first() -> None:
    est, other = _Estate(), _Estate()
    vc, theirs = est.target("vc-a"), other.target("vc-a")
    mine = est.node("app-1", target=vc)
    hidden = other.node("hidden-app", target=theirs)
    # Broken rows: each tenant has an edge, and a node, that points at the other.
    est.edge(mine, "depends-on", hidden)
    est.edge(mine, "belongs-to", hidden)
    other.edge(mine, "depends-on", hidden)
    other.node("stray", target=vc)
    await _save(est, other)

    page = await read_expansion(est.tenant_id, group=vc)
    assert (_names(page), page.nodes[0].parent_state) == (["app-1"], "missing")
    assert (page.edges, page.other_nodes, page.edges_total_count) == ([], [], 0)
    unassigned = await read_expansion(other.tenant_id, group="unassigned")
    assert _names(unassigned) == ["stray"]
    for opened in ({"group": vc}, {"parent_id": mine}, {"group": uuid.uuid4()}):
        with pytest.raises(PlaceNotFoundError):
            await read_expansion(other.tenant_id, **opened)  # type: ignore[arg-type]


async def test_only_the_listed_fields_leave_and_no_stored_property() -> None:
    secret = "made-up-password-4750"
    est = _Estate()
    vc = est.target("vc-a")
    est.targets[0].host = f"{secret}.example.test"
    est.targets[0].secret_ref = f"kv/{secret}"
    vm, host = est.node("vm-1", target=vc), est.node("esxi-1", kind="host", target=vc)
    outside = est.node("rack-1", kind="rack", source="curated")
    for node in est.nodes:
        node.properties = {"password": secret}
        node.discovered_by = secret
    est.edge(vm, "runs-on", host, properties={"token": secret}, discovered_by=secret)
    est.edge(host, "depends-on", outside, properties={"note": secret})
    await _save(est)

    page = await read_expansion(est.tenant_id, group=vc, limit=2)

    body = page.model_dump(mode="json")
    assert secret not in json.dumps(body)
    assert set(body["nodes"][0]) == {"id", "kind", "name", "parent_state", "child_count"}
    assert set(body["other_nodes"][0]) == {"id", "kind", "name", "group", "parent_id"}
    assert set(body["edges"][0]) == {
        "id",
        "from_node_id",
        "to_node_id",
        "kind",
        "relation_class",
        "crosses_boundary",
    }


@pytest.mark.parametrize("table", ["graph_node", "graph_edge", "targets"])
async def test_a_failed_read_raises(table: str) -> None:
    est, vc = await _numbered(1)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))
    with pytest.raises(OperationalError):
        await read_expansion(est.tenant_id, group=vc)


async def test_exactly_one_place_must_be_named() -> None:
    for opened in ({}, {"group": "unassigned", "parent_id": uuid.uuid4()}):
        with pytest.raises(ValueError, match="exactly one"):
            await read_expansion(uuid.uuid4(), **opened)  # type: ignore[arg-type]
