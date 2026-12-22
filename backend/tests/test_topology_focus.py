# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The graph around one node (``topology/focus.py``)."""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, ServicePrincipalReadScope
from meho_backplane.operations import _target_connector_limit
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import (
    WHOLE_TENANT,
    NoTargetViewError,
    TargetView,
    bound_target_view,
)
from meho_backplane.topology import focus
from meho_backplane.topology.explore import _bfs_closure
from meho_backplane.topology.focus import (
    FocusNodeNotFoundError,
    FocusSide,
    TopologyFocus,
    read_focus,
)
from tests.test_topology_grouping import _Estate, _save

_SUB = "made-up-focus-login"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _console_view() -> Iterator[None]:
    """A signed-in console page sees the whole tenant."""
    with bound_target_view(WHOLE_TENANT):
        yield


def _operator(tenant_id: uuid.UUID, kind: PrincipalKind = PrincipalKind.USER) -> Operator:
    return Operator(
        sub=_SUB,
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


_ALL = FocusSide(returned_count=0, complete=True, limit_reason=None)


def _hops(answer: TopologyFocus, side: str) -> dict[str, int]:
    """Name and hops of the nodes on *side*, in the order of the answer."""
    reached = ((node.name, getattr(node, side)) for node in answer.nodes)
    return {name: reach.hops for name, reach in reached if reach}


def _why(answer: TopologyFocus, side: str, node_id: uuid.UUID) -> str:
    (node,) = [node for node in answer.nodes if node.id == node_id]
    return str(getattr(node, side).explanation)


# --- sides ----------------------------------------------------------------


async def _stack() -> tuple[_Estate, dict[str, uuid.UUID]]:
    """app -> vm -> host -> rack, and the vm on a datastore."""
    est = _Estate()
    vc = est.target("vc-a")
    ids = {
        name: est.node(name, kind=kind, target=vc)
        for name, kind in (
            ("app", "service"),
            ("vm", "vm"),
            ("host", "host"),
            ("store", "datastore"),
        )
    }
    ids["rack"] = est.node("rack", kind="rack", source="curated")
    est.edge(ids["app"], "depends-on", ids["vm"])
    est.edge(ids["vm"], "runs-on", ids["host"])
    est.edge(ids["vm"], "mounts", ids["store"])
    est.edge(ids["host"], "belongs-to", ids["rack"])
    await _save(est)
    return est, ids


async def test_the_mode_picks_the_side_and_a_direction_overrides_it() -> None:
    est, ids = await _stack()

    async def ask(**asked: object) -> TopologyFocus:
        return await read_focus(_operator(est.tenant_id), ids["vm"], **asked)  # type: ignore[arg-type]

    causes = await ask(mode="dependencies")
    affected = await ask(mode="blast_radius")
    both = await ask(mode="blast_radius", direction="both")
    turned = await ask(mode="blast_radius", direction="upstream")

    assert _hops(causes, "upstream") == {"host": 1, "store": 1, "rack": 2}
    assert (causes.direction, causes.downstream) == ("upstream", None)
    assert _hops(affected, "downstream") == {"app": 1}
    assert (affected.direction, affected.upstream) == ("downstream", None)
    assert [node.name for node in both.nodes] == ["vm", "app", "host", "store", "rack"]
    assert both.upstream == FocusSide(returned_count=3, complete=True, limit_reason=None)
    assert both.downstream == FocusSide(returned_count=1, complete=True, limit_reason=None)
    assert turned.nodes == causes.nodes
    assert (turned.mode, turned.direction) == ("blast_radius", "upstream")


async def test_every_node_says_why_it_is_in_the_answer() -> None:
    est, ids = await _stack()

    causes = await read_focus(_operator(est.tenant_id), ids["app"], mode="dependencies", hops=3)
    affected = await read_focus(_operator(est.tenant_id), ids["rack"], mode="blast_radius", hops=3)

    chain = (
        'service "app" (vc-a) depends on vm "vm" (vc-a), which runs on host "host" (vc-a), '
        'which belongs to rack "rack".'
    )
    # The same chain, read the same way, from either end.
    assert _why(causes, "upstream", ids["rack"]) == chain
    assert _why(affected, "downstream", ids["app"]) == chain
    assert _why(causes, "upstream", ids["vm"]) == 'service "app" (vc-a) depends on vm "vm" (vc-a).'
    (root,) = [node for node in causes.nodes if node.id == causes.root_id]
    assert causes.nodes[0] == root
    assert (root.upstream, root.downstream) == (None, None)
    assert {edge.kind: edge.relation_class for edge in causes.edges} == {
        "depends-on": "unknown",
        "runs-on": "placement",
        "mounts": "unknown",
        "belongs-to": "containment",
    }


async def test_nodes_with_one_name_on_two_targets_are_never_mixed() -> None:
    est = _Estate()
    ids: dict[str, dict[str, uuid.UUID]] = {}
    for name in ("vc-a", "vc-b"):
        target = est.target(name)
        ids[name] = {
            kind: est.node("default", kind=kind, target=target, scope=f"target:{target}")
            for kind in ("host", "vm", "service")
        }
        est.edge(ids[name]["vm"], "runs-on", ids[name]["host"])
        est.edge(ids[name]["service"], "depends-on", ids[name]["vm"])
    async with get_sessionmaker()() as session, session.begin():
        # As after the scope cut-over: only then can two targets share a name.
        await session.execute(text("DROP INDEX graph_node_tenant_kind_name_idx"))
    await _save(est)

    for name, mine in ids.items():
        answer = await read_focus(
            _operator(est.tenant_id), mine["vm"], mode="blast_radius", direction="both", hops=3
        )
        assert {node.id for node in answer.nodes} == set(mine.values())
        assert {node.target_name for node in answer.nodes} == {name}
        assert _why(answer, "upstream", mine["host"]) == (
            f'vm "default" ({name}) runs on host "default" ({name}).'
        )


async def test_only_edges_of_the_named_kinds_are_followed() -> None:
    est, ids = await _stack()

    async def ask(*relations: str) -> TopologyFocus:
        return await read_focus(
            _operator(est.tenant_id), ids["vm"], mode="dependencies", hops=3, relations=relations
        )

    assert _hops(await ask("runs-on"), "upstream") == {"host": 1}
    two = await ask("runs-on", "belongs-to", "runs-on")
    assert _hops(two, "upstream") == {"host": 1, "rack": 2}
    assert two.relations == ["belongs-to", "runs-on"]
    # An edge kind nobody uses is a filter that finds nothing, not an error.
    nothing = await ask("no-such-kind")
    assert (nothing.upstream, nothing.edges) == (_ALL, [])


# --- loops, both sides, one thing twice -----------------------------------


async def test_a_loop_ends_the_walk_and_its_nodes_are_on_both_sides() -> None:
    est = _Estate()
    a, b, c = (est.node(name) for name in "abc")
    edges = {est.edge(a, "depends-on", b), est.edge(b, "depends-on", c)}
    edges.add(est.edge(c, "depends-on", a))
    await _save(est)

    answer = await read_focus(
        _operator(est.tenant_id), a, mode="blast_radius", direction="both", hops=3
    )

    assert answer.root_in_loop
    assert _hops(answer, "upstream") == {"b": 1, "c": 2}
    assert _hops(answer, "downstream") == {"c": 1, "b": 2}
    assert [node.id for node in answer.nodes].count(b) == 1
    assert {edge.id for edge in answer.edges} == edges
    assert answer.upstream and answer.upstream.complete
    assert answer.downstream and answer.downstream.complete
    assert _why(answer, "upstream", b) == 'vm "a" depends on vm "b".'
    assert _why(answer, "downstream", b) == ('vm "b" depends on vm "c", which depends on vm "a".')


async def test_a_node_that_depends_on_itself_is_in_a_loop_but_not_its_own_neighbour() -> None:
    est = _Estate()
    alone, other = est.node("alone"), est.node("other")
    est.edge(alone, "depends-on", alone)
    est.edge(other, "depends-on", other)
    est.edge(alone, "depends-on", other)
    await _save(est)

    answer = await read_focus(_operator(est.tenant_id), alone, mode="dependencies", hops=1)
    assert answer.root_in_loop
    assert _hops(answer, "upstream") == {"other": 1}
    assert len(answer.edges) == 3
    assert answer.upstream == FocusSide(returned_count=1, complete=True, limit_reason=None)

    # A loop somewhere else is not a loop of the root.
    est2 = _Estate()
    start, x, y = (est2.node(name) for name in ("start", "x", "y"))
    for from_id, to_id in ((start, x), (x, y), (y, x)):
        est2.edge(from_id, "depends-on", to_id)
    await _save(est2)
    answer = await read_focus(_operator(est2.tenant_id), start, mode="dependencies", hops=3)
    assert not answer.root_in_loop
    assert len(answer.edges) == 3


async def test_same_as_is_followed_both_ways_and_is_not_a_loop() -> None:
    est = _Estate()
    vc, nsx = est.target("vc-a"), est.target("nsx-a")
    seen_by_vc = est.node("esxi-1", kind="host", target=vc)
    seen_by_nsx = est.node("host-node-1", kind="host", target=nsx)
    segment = est.node("segment-1", kind="network", target=nsx)
    est.edge(seen_by_nsx, "same-as", seen_by_vc, discovered_by="stitcher")
    est.edge(seen_by_nsx, "routes-through", segment)
    await _save(est)

    answer = await read_focus(
        _operator(est.tenant_id), seen_by_vc, mode="dependencies", direction="both"
    )

    assert not answer.root_in_loop
    assert _hops(answer, "upstream") == {"host-node-1": 1, "segment-1": 2}
    assert _hops(answer, "downstream") == {"host-node-1": 1}
    assert _why(answer, "upstream", segment) == (
        'host "esxi-1" (vc-a) is the same thing as host "host-node-1" (nsx-a), '
        'which routes through network "segment-1" (nsx-a).'
    )
    filtered = await read_focus(
        _operator(est.tenant_id), seen_by_vc, mode="dependencies", relations=["routes-through"]
    )
    assert filtered.upstream == _ALL


async def test_same_as_duplicates_do_not_burn_the_edge_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est = _Estate()
    root = est.node("root")
    peer_a = est.node("peer-a")
    peer_b = est.node("peer-b")
    est.edge(root, "same-as", peer_a)
    est.edge(root, "same-as", peer_b)
    est.edge(peer_a, "same-as", peer_b)
    est.edge(peer_a, "same-as", peer_a)
    await _save(est)

    # Exactly 4 distinct edges: previously re-reading hop-1 same-as edges and
    # both directions of intra-frontier / self-loop same-as edges returned > 4 rows.
    monkeypatch.setattr(focus, "MAX_FOCUS_EDGES", 4)
    answer = await read_focus(_operator(est.tenant_id), root, mode="dependencies", hops=2)
    assert answer.upstream == FocusSide(returned_count=2, complete=True, limit_reason=None)
    assert len(answer.edges) == 4


async def test_random_graphs_give_what_the_walk_of_analyze_impact_gives() -> None:
    rng = random.Random(477)
    est = _Estate()
    ids = [est.node(f"n-{i}") for i in range(30)]
    kinds = ("runs-on", "same-as", "depends-on", "belongs-to")
    for from_id, to_id, kind in sorted(
        {(rng.choice(ids), rng.choice(ids), rng.choice(kinds)) for _ in range(45)}, key=str
    ):
        est.edge(from_id, kind, to_id)
    # The rows leave the session when they are saved, so copy them first.
    edges = [
        GraphEdge(from_node_id=e.from_node_id, to_node_id=e.to_node_id, kind=e.kind)
        for e in est.edges
    ]
    await _save(est)

    limits = set()
    for number, root in enumerate(ids):
        hops = number % 3 + 1
        answer = await read_focus(
            _operator(est.tenant_id), root, mode="blast_radius", direction="both", hops=hops
        )
        for side, old_name in (("upstream", "dependencies"), ("downstream", "dependents")):
            expected, more = _bfs_closure(root, edges, direction=old_name, max_depth=hops)
            reached = {n.id: getattr(n, side) for n in answer.nodes if getattr(n, side)}
            assert {i: reach.hops for i, reach in reached.items()} == {
                node_id: depth for node_id, depth, _kind in expected
            }
            assert getattr(answer, side) == FocusSide(
                returned_count=len(expected),
                complete=not more,
                limit_reason="hop_limit" if more else None,
            )
            limits.add(more)
    assert limits == {True, False}


# --- limits ---------------------------------------------------------------


async def test_nothing_there_and_a_limit_reached_do_not_look_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est, ids = await _stack()

    top = await read_focus(_operator(est.tenant_id), ids["rack"], mode="dependencies")
    assert top.upstream == _ALL
    near = await read_focus(_operator(est.tenant_id), ids["app"], mode="dependencies", hops=1)
    assert _hops(near, "upstream") == {"vm": 1}
    assert near.upstream == FocusSide(returned_count=1, complete=False, limit_reason="hop_limit")

    monkeypatch.setattr(focus, "FOCUS_TIME_BUDGET_MS", 0)
    slow = await read_focus(
        _operator(est.tenant_id), ids["app"], mode="dependencies", direction="both"
    )
    late = FocusSide(returned_count=0, complete=False, limit_reason="time_limit")
    assert (slow.upstream, slow.downstream) == (late, late)
    assert [node.name for node in slow.nodes] == ["app"]


async def test_upstream_timeout_skips_downstream_sql_even_when_deadline_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a PG statement timeout aborts the tx, downstream must issue zero SQL."""
    est, ids = await _stack()
    read_calls = 0
    sql_after_timeout: list[str] = []

    async def _timeout_first_hop(session: Any, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            orig_execute = session.execute

            async def _forbid_sql(stmt: Any, *a: Any, **kw: Any) -> Any:
                sql_after_timeout.append(str(stmt))
                return await orig_execute(stmt, *a, **kw)

            monkeypatch.setattr(session, "execute", _forbid_sql)
            return None
        raise AssertionError("downstream must not run SQL after upstream timed out")

    monkeypatch.setattr(focus, "_read", _timeout_first_hop)
    # Full 3000ms budget still remains in Python when upstream returns time_limit.
    answer = await read_focus(
        _operator(est.tenant_id), ids["vm"], mode="dependencies", direction="both"
    )

    late = FocusSide(returned_count=0, complete=False, limit_reason="time_limit")
    assert read_calls == 1
    assert sql_after_timeout == []
    assert (answer.upstream, answer.downstream) == (late, late)
    assert [node.name for node in answer.nodes] == ["vm"]


async def _star(count: int) -> tuple[_Estate, uuid.UUID]:
    """A host with *count* machines ``vm-000``, ``vm-001``, ... on it."""
    est = _Estate()
    host = est.node("host", kind="host")
    for number in range(count):
        est.edge(est.node(f"vm-{number:03}"), "runs-on", host)
    await _save(est)
    return est, host


async def test_the_node_limit_keeps_the_first_names_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est, host = await _star(4)
    monkeypatch.setattr(focus, "MAX_FOCUS_NODES", 3)
    cut = await read_focus(_operator(est.tenant_id), host, mode="blast_radius")
    monkeypatch.setattr(focus, "MAX_FOCUS_NODES", 4)
    whole = await read_focus(_operator(est.tenant_id), host, mode="blast_radius")

    assert list(_hops(cut, "downstream")) == ["vm-000", "vm-001", "vm-002"]
    assert cut.downstream == FocusSide(returned_count=3, complete=False, limit_reason="node_limit")
    listed = {node.id for node in cut.nodes}
    assert len(cut.edges) == 3
    assert all({edge.from_node_id, edge.to_node_id} <= listed for edge in cut.edges)
    # Exactly as many as the limit allows is not a cut.
    assert whole.downstream == FocusSide(returned_count=4, complete=True, limit_reason=None)


async def test_the_edge_limit_never_gives_a_node_without_its_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est, host = await _star(4)
    monkeypatch.setattr(focus, "MAX_FOCUS_EDGES", 3)
    cut = await read_focus(_operator(est.tenant_id), host, mode="blast_radius")
    monkeypatch.setattr(focus, "MAX_FOCUS_EDGES", 4)
    whole = await read_focus(_operator(est.tenant_id), host, mode="blast_radius")

    assert cut.downstream == FocusSide(returned_count=3, complete=False, limit_reason="edge_limit")
    via = {node.downstream.via_edge_id for node in cut.nodes if node.downstream}
    assert via == {edge.id for edge in cut.edges}
    assert whole.downstream == FocusSide(returned_count=4, complete=True, limit_reason=None)


async def test_one_full_side_does_not_cut_the_other_one(monkeypatch: pytest.MonkeyPatch) -> None:
    est = _Estate()
    host, rack = est.node("host", kind="host"), est.node("rack", kind="rack")
    est.edge(host, "belongs-to", rack)
    for number in range(5):
        est.edge(est.node(f"vm-{number}"), "runs-on", host)
    await _save(est)
    monkeypatch.setattr(focus, "MAX_FOCUS_NODES", 2)

    answer = await read_focus(_operator(est.tenant_id), host, mode="blast_radius", direction="both")

    assert answer.downstream == FocusSide(
        returned_count=2, complete=False, limit_reason="node_limit"
    )
    assert answer.upstream == FocusSide(returned_count=1, complete=True, limit_reason=None)


@pytest.mark.parametrize("asked", [{"hops": 0}, {"hops": 4}, {"relations": []}])
async def test_a_walk_without_bounds_or_with_an_empty_filter_is_refused(
    asked: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="must"):
        await read_focus(
            _operator(uuid.uuid4()),
            uuid.uuid4(),
            mode="blast_radius",
            **asked,  # type: ignore[arg-type]
        )


# --- what stays out -------------------------------------------------------


async def test_another_tenant_is_never_a_root_a_hop_or_a_label() -> None:
    mine, theirs = _Estate(), _Estate()
    vm, foreign = mine.node("vm"), theirs.node("foreign", kind="host")
    beyond = mine.node("beyond", kind="rack")
    their_target = theirs.target("their-target")
    odd = mine.node("odd", kind="host", target=their_target)
    # Rows that must not exist: they point into the other tenant.
    mine.edge(vm, "runs-on", foreign)
    theirs.edge(vm, "runs-on", beyond)
    mine.edge(vm, "runs-on", odd)
    await _save(theirs, mine)

    answer = await read_focus(_operator(mine.tenant_id), vm, mode="dependencies", direction="both")
    assert [node.name for node in answer.nodes] == ["vm", "odd"]
    assert (answer.nodes[1].target_id, answer.nodes[1].target_name) == (None, None)
    assert "their-target" not in answer.model_dump_json()
    assert str(their_target) not in answer.model_dump_json()

    for tenant_id, node_id in ((mine.tenant_id, foreign), (theirs.tenant_id, vm)):
        with pytest.raises(FocusNodeNotFoundError):
            await read_focus(_operator(tenant_id), node_id, mode="dependencies")


async def _scoped_estate() -> tuple[_Estate, dict[str, uuid.UUID], uuid.UUID, uuid.UUID]:
    """Two targets (allowed, hidden) + an unassigned node, linked across boundaries."""
    est = _Estate()
    allowed = est.target("allowed-1")
    hidden = est.target("hidden-1")
    ids = {
        "vis_vm": est.node("vis-vm", kind="vm", target=allowed),
        "vis_host": est.node("vis-host", kind="host", target=allowed),
        "hid_host": est.node("hid-host", kind="host", target=hidden),
        "hid_app": est.node("hid-app", kind="service", target=hidden),
        "loose": est.node("loose-rack", kind="rack", source="curated"),
    }
    est.edge(ids["vis_vm"], "runs-on", ids["vis_host"])
    est.edge(ids["vis_vm"], "depends-on", ids["hid_host"])
    est.edge(ids["hid_app"], "depends-on", ids["vis_vm"])
    est.edge(ids["vis_host"], "belongs-to", ids["loose"])
    await _save(est)
    return est, ids, allowed, hidden


async def test_restricted_target_view_hides_targets_edges_and_unassigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "allowed-1" else None

    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    est, ids, _allowed, hidden = await _scoped_estate()
    op = _operator(est.tenant_id)

    with connector_limit(frozenset({"allowed-1.0"})):
        # Hidden-target and unassigned anchors fail as 404 (identical to missing).
        for hidden_root in (ids["hid_host"], ids["hid_app"], ids["loose"]):
            with pytest.raises(FocusNodeNotFoundError):
                await read_focus(op, hidden_root, mode="dependencies", direction="both")

        # Edges from the visible target into hidden target / unassigned do not cross.
        answer = await read_focus(op, ids["vis_vm"], mode="dependencies", direction="both", hops=3)
        assert [node.name for node in answer.nodes] == ["vis-vm", "vis-host"]
        assert len(answer.edges) == 1
        raw = answer.model_dump_json()
        for secret_text in ("hid-host", "hid-app", "hidden-1", "loose-rack", str(hidden)):
            assert secret_text not in raw

    # A view that sees nothing hides every anchor.
    with (
        bound_target_view(TargetView("caller", sees_nothing=True)),
        pytest.raises(FocusNodeNotFoundError),
    ):
        await read_focus(op, ids["vis_vm"], mode="dependencies")

    # Unbound target view fails closed with NoTargetViewError.
    with bound_target_view(None), pytest.raises(NoTargetViewError):  # type: ignore[arg-type]
        await read_focus(op, ids["vis_vm"], mode="dependencies")


@pytest.mark.parametrize("with_no_target", [False, True])
async def test_service_principal_read_scope_hides_other_targets_and_controls_unassigned(
    with_no_target: bool,
) -> None:
    est, ids, allowed, hidden = await _scoped_estate()
    entries: list[dict[str, Any]] = [{"target_id": str(allowed)}]
    if with_no_target:
        entries.append({"no_target": True})
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=est.tenant_id,
                principal_sub=_SUB,
                entries=entries,
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )
    svc = _operator(est.tenant_id, PrincipalKind.SERVICE)

    # Hidden target anchor is always 404.
    with pytest.raises(FocusNodeNotFoundError):
        await read_focus(svc, ids["hid_host"], mode="dependencies", direction="both")

    answer = await read_focus(svc, ids["vis_vm"], mode="dependencies", direction="both", hops=3)
    raw = answer.model_dump_json()
    for secret_text in ("hid-host", "hid-app", "hidden-1", str(hidden)):
        assert secret_text not in raw

    if with_no_target:
        assert [node.name for node in answer.nodes] == ["vis-vm", "vis-host", "loose-rack"]
        loose_answer = await read_focus(svc, ids["loose"], mode="blast_radius", hops=2)
        assert [node.name for node in loose_answer.nodes] == ["loose-rack", "vis-host", "vis-vm"]
    else:
        assert [node.name for node in answer.nodes] == ["vis-vm", "vis-host"]
        assert "loose-rack" not in raw
        with pytest.raises(FocusNodeNotFoundError):
            await read_focus(svc, ids["loose"], mode="blast_radius")

    # A human user with the same sub is not bound by a service principal scope.
    human = await read_focus(
        _operator(est.tenant_id, PrincipalKind.USER),
        ids["vis_vm"],
        mode="dependencies",
        direction="both",
        hops=3,
    )
    assert {node.name for node in human.nodes} == {
        "vis-vm",
        "vis-host",
        "hid-host",
        "hid-app",
        "loose-rack",
    }


async def test_rows_that_are_not_live_are_not_walked(monkeypatch: pytest.MonkeyPatch) -> None:
    est = _Estate()
    vm = est.node("vm")
    gone = est.node("gone", kind="host", live=False)
    legacy_id = uuid.uuid4()
    legacy = est.node("old", kind="host", scope=f"legacy:{legacy_id}", node_id=legacy_id)
    old, replaced, stitched = (est.node(n, kind="host") for n in ("a-old", "replaced", "stitched"))
    est.edge(vm, "runs-on", gone)
    est.edge(vm, "runs-on", legacy)
    est.edge(vm, "runs-on", old, live=False)
    est.edge(vm, "runs-on", replaced, properties={"superseded_by": str(uuid.uuid4())})
    est.edge(vm, "runs-on", stitched, discovered_by="stitcher")
    await _save(est)

    answer = await read_focus(_operator(est.tenant_id), vm, mode="dependencies")
    assert _hops(answer, "upstream") == {"stitched": 1}
    for node_id in (gone, legacy, uuid.uuid4()):
        with pytest.raises(FocusNodeNotFoundError):
            await read_focus(_operator(est.tenant_id), node_id, mode="dependencies")

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    assert (await read_focus(_operator(est.tenant_id), vm, mode="dependencies")).upstream == _ALL


async def test_stored_properties_never_leave() -> None:
    secret = "made-up-password-4771"
    est = _Estate()
    vc = est.target("vc-a")
    vm, host = est.node("vm", target=vc), est.node("host", kind="host", target=vc)
    est.edge(vm, "runs-on", host, properties={"password": secret})
    est.targets[0].host = f"{secret}.example.com"
    for node in est.nodes:
        node.properties = {"password": secret}
    await _save(est)

    answer = await read_focus(_operator(est.tenant_id), vm, mode="dependencies", direction="both")

    assert _hops(answer, "upstream") == {"host": 1}
    assert secret not in answer.model_dump_json()


@pytest.mark.parametrize("table", ["graph_edge", "graph_node", "targets"])
async def test_a_failed_read_is_an_error_and_not_an_empty_answer(table: str) -> None:
    est, ids = await _stack()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text(f"ALTER TABLE {table} RENAME TO hidden_{table}"))

    with pytest.raises(OperationalError):
        await read_focus(_operator(est.tenant_id), ids["vm"], mode="blast_radius")
