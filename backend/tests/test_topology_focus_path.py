# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shortest connection between two nodes (``topology/focus_path.py``)."""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, ServicePrincipalReadScope
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import NoTargetViewError, bound_target_view
from meho_backplane.topology import focus, focus_path
from meho_backplane.topology.focus import FocusNodeNotFoundError
from meho_backplane.topology.focus_path import FocusPath, read_path
from tests import test_topology_focus as focus_tests
from tests.test_topology_focus import _SUB, _operator, _scoped_estate, _stack
from tests.test_topology_grouping import _Estate, _save

_settings_env = focus_tests._settings_env
_console_view = focus_tests._console_view


def _names(answer: FocusPath) -> list[str]:
    return [node.name for node in answer.nodes]


def _said(answer: FocusPath) -> tuple[str, str | None, int | None]:
    return answer.status, answer.limit_reason, answer.total_hops


async def test_the_path_goes_from_the_first_node_to_the_second_whatever_way_the_edges_point() -> (
    None
):
    est, ids = await _stack()
    op = _operator(est.tenant_id)

    there = await read_path(op, ids["app"], ids["rack"])
    back = await read_path(op, ids["rack"], ids["app"])
    across = await read_path(op, ids["store"], ids["host"])

    assert _said(there) == ("found", None, 3)
    assert _names(there) == ["app", "vm", "host", "rack"]
    assert [edge.kind for edge in there.edges] == ["depends-on", "runs-on", "belongs-to"]
    assert [edge.relation_class for edge in there.edges] == ["unknown", "placement", "containment"]
    assert _names(back) == ["rack", "host", "vm", "app"]
    assert back.edges == there.edges[::-1]
    # Two things that one machine is on: the edges point away from the middle.
    assert _names(across) == ["store", "vm", "host"]
    assert {edge.from_node_id for edge in across.edges} == {ids["vm"]}
    assert (there.nodes[0].target_name, there.nodes[-1].target_name) == ("vc-a", None)
    assert (there.from_node, there.to_node) == (there.nodes[0], there.nodes[-1])
    # Each step says who depends on whom, also when the path goes the other way.
    assert there.edges[1].explanation == 'vm "vm" (vc-a) runs on host "host" (vc-a).'


async def test_a_node_is_connected_to_itself_without_an_edge() -> None:
    est, ids = await _stack()
    answer = await read_path(_operator(est.tenant_id), ids["vm"], ids["vm"])
    assert _said(answer) == ("found", None, 0)
    assert (_names(answer), answer.edges) == (["vm"], [])


async def test_random_graphs_give_the_true_distance_and_a_path_that_exists() -> None:
    rng = random.Random(478)
    est = _Estate()
    ids = [est.node(f"n-{i}") for i in range(40)]
    ends: dict[uuid.UUID, set[uuid.UUID]] = {}
    for _ in range(38):
        a, b = rng.choice(ids), rng.choice(ids)
        ends[est.edge(a, rng.choice(("runs-on", "same-as")), b)] = {a, b}
    await _save(est)

    def distances(start: uuid.UUID) -> dict[uuid.UUID, int]:
        found, frontier = {start: 0}, [start]
        while frontier:
            here = frontier.pop(0)
            for pair in ends.values():
                if here in pair:
                    for other in pair - found.keys():
                        found[other] = found[here] + 1
                        frontier.append(other)
        return found

    said = set()
    for number in range(120):
        start, goal = rng.choice(ids), rng.choice(ids)
        max_hops = number % 5 + 1
        true = distances(start).get(goal)
        answer = await read_path(_operator(est.tenant_id), start, goal, max_hops=max_hops)
        said.add(answer.status)
        if true is None:
            # The hop limit may come first; "found" would be wrong.
            assert answer.status in ("no_path", "limit_reached")
        elif true > max_hops:
            assert _said(answer) == ("limit_reached", "hop_limit", None)
        else:
            assert _said(answer) == ("found", None, true)
            walked = [node.id for node in answer.nodes]
            assert (walked[0], walked[-1], len(walked)) == (start, goal, true + 1)
            for edge, *pair in zip(answer.edges, walked, walked[1:], strict=False):
                assert ends[edge.id] == set(pair)
    assert said == {"found", "no_path", "limit_reached"}


# --- no path, or a limit --------------------------------------------------


async def _two_stars(count: int) -> tuple[_Estate, dict[str, uuid.UUID]]:
    """Hosts ``left`` and ``right`` with *count* machines each, and one ``shared`` machine."""
    est = _Estate()
    ids = {name: est.node(name, kind="host") for name in ("left", "right")}
    for name, host in list(ids.items()):
        for number in range(count):
            est.edge(est.node(f"{name}-{number}"), "runs-on", host)
    # The last name of all: a list that is cut by name would not have it.
    ids["shared"] = est.node("zz-shared")
    est.edge(ids["shared"], "runs-on", ids["left"])
    est.edge(ids["shared"], "mounts", ids["right"])
    ids["alone"] = est.node("alone")
    await _save(est)
    return est, ids


async def test_no_path_and_each_limit_are_different_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est, ids = await _two_stars(4)
    op = _operator(est.tenant_id)

    nothing = await read_path(op, ids["left"], ids["alone"], max_hops=1)
    assert _said(nothing) == ("no_path", None, None)
    assert (nothing.from_node.name, nothing.to_node.name) == ("left", "alone")
    assert (nothing.nodes, nothing.edges) == ([], [])

    near = await read_path(op, ids["left"], ids["right"], max_hops=1)
    assert _said(near) == ("limit_reached", "hop_limit", None)
    assert _said(await read_path(op, ids["left"], ids["right"], max_hops=2)) == ("found", None, 2)

    monkeypatch.setattr(focus_path, "MAX_FRONTIER_NODES", 4)
    crowded = await read_path(op, ids["left"], ids["right"])
    assert _said(crowded) == ("limit_reached", "frontier_limit", None)
    assert (crowded.nodes, crowded.edges) == ([], [])
    # Exactly as many as the limit allows is not a cut.
    monkeypatch.setattr(focus_path, "MAX_FRONTIER_NODES", 5)
    assert _names(await read_path(op, ids["left"], ids["right"])) == ["left", "zz-shared", "right"]

    monkeypatch.setattr(focus, "FOCUS_TIME_BUDGET_MS", 0)
    slow = await read_path(op, ids["left"], ids["right"])
    assert _said(slow) == ("limit_reached", "time_limit", None)


async def test_a_node_with_too_many_neighbours_does_not_hide_a_path_or_its_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est, ids = await _two_stars(4)
    op = _operator(est.tenant_id)
    monkeypatch.setattr(focus_path, "MAX_FRONTIER_NODES", 2)

    # ``left`` has 5 machines, and the one that matters has the last name.
    assert _names(await read_path(op, ids["left"], ids["shared"])) == ["left", "zz-shared"]
    machine = next(node.id for node in est.nodes if node.name == "left-0")
    through = await read_path(op, machine, ids["shared"])
    assert _names(through) == ["left-0", "left", "zz-shared"]
    # One end is too crowded; the other one still proves that there is nothing.
    assert _said(await read_path(op, ids["left"], ids["alone"])) == ("no_path", None, None)


async def test_many_edges_to_one_node_count_once_for_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est = _Estate()
    a, b, c = (est.node(name) for name in "abc")
    for kind in ("runs-on", "mounts", "depends-on", "same-as"):
        est.edge(a, kind, b)
        est.edge(c, kind, b)
    est.edge(a, "depends-on", a)
    await _save(est)
    monkeypatch.setattr(focus_path, "MAX_FRONTIER_NODES", 1)

    answer = await read_path(_operator(est.tenant_id), a, c)
    assert _said(answer) == ("found", None, 2)
    assert (_names(answer), len(answer.edges)) == (["a", "b", "c"], 2)


async def test_concurrent_back_edges_between_hops_never_overwrite_steps_or_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under READ COMMITTED, a mid-walk edge to an earlier hop must not create a cycle."""
    est = _Estate()
    chain = [est.node(f"n{i}") for i in range(9)]
    for left, right in pairwise(chain):
        est.edge(left, "depends-on", right)
    await _save(est)

    real_read = focus_path._read
    calls = 0
    saw_back_edges = False
    now = datetime(2026, 12, 1, tzinfo=UTC)

    async def _inject_back_edges(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls, saw_back_edges
        calls += 1
        # Both frontiers have size 1, so min() advances start each step:
        # calls 1..3 walk n0->n1->n2->n3; on call 4 start expands n3 (known=[n3, n2]).
        if calls == 4:
            async with get_sessionmaker()() as other, other.begin():
                for target_id in (chain[0], chain[1]):
                    other.add(
                        GraphEdge(
                            id=uuid.uuid4(),
                            tenant_id=est.tenant_id,
                            from_node_id=chain[3],
                            to_node_id=target_id,
                            kind="depends-on",
                            source="auto",
                            properties={},
                            discovered_by="test",
                            first_seen=now,
                            last_seen=now,
                        )
                    )
        rows = await real_read(*args, **kwargs)
        if calls == 4 and rows is not None:
            saw_back_edges = {chain[0], chain[1]} <= {row.far_id for row in rows}
        return rows

    monkeypatch.setattr(focus_path, "_read", _inject_back_edges)
    answer = await read_path(_operator(est.tenant_id), chain[0], chain[8], max_hops=10)
    assert saw_back_edges
    assert _said(answer) == ("found", None, 8)
    assert _names(answer) == [f"n{i}" for i in range(9)]

    # Dead-end branch whose only new edges point back to earlier hops ends cleanly as no_path.
    monkeypatch.undo()
    dead = _Estate()
    branch = [dead.node(f"d{i}") for i in range(4)]
    for left, right in pairwise(branch):
        dead.edge(left, "depends-on", right)
    isolated = dead.node("isolated")
    await _save(dead)

    calls = 0
    saw_back_edges = False

    async def _inject_dead_end_revisit(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls, saw_back_edges
        calls += 1
        if calls == 4:
            async with get_sessionmaker()() as other, other.begin():
                for target_id in (branch[0], branch[1]):
                    other.add(
                        GraphEdge(
                            id=uuid.uuid4(),
                            tenant_id=dead.tenant_id,
                            from_node_id=branch[3],
                            to_node_id=target_id,
                            kind="depends-on",
                            source="auto",
                            properties={},
                            discovered_by="test",
                            first_seen=now,
                            last_seen=now,
                        )
                    )
        rows = await real_read(*args, **kwargs)
        if calls == 4 and rows is not None:
            saw_back_edges = {row.far_id for row in rows} == {branch[0], branch[1]}
        return rows

    monkeypatch.setattr(focus_path, "_read", _inject_dead_end_revisit)
    no_path = await read_path(_operator(dead.tenant_id), branch[0], isolated, max_hops=10)
    assert calls == 4
    assert saw_back_edges
    assert _said(no_path) == ("no_path", None, None)


# --- what is walked -------------------------------------------------------


async def test_only_edges_of_the_named_kinds_are_followed() -> None:
    est, ids = await _stack()
    op = _operator(est.tenant_id)
    both = await read_path(op, ids["vm"], ids["rack"], relations=["runs-on", "belongs-to"])
    assert _names(both) == ["vm", "host", "rack"]
    assert both.relations == ["belongs-to", "runs-on"]
    one = await read_path(op, ids["vm"], ids["rack"], relations=["runs-on"])
    assert _said(one) == ("no_path", None, None)


@pytest.mark.parametrize("asked", [{"max_hops": 0}, {"max_hops": 17}, {"relations": []}])
async def test_a_search_without_bounds_or_with_an_empty_filter_is_refused(
    asked: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="must"):
        await read_path(_operator(uuid.uuid4()), uuid.uuid4(), uuid.uuid4(), **asked)  # type: ignore[arg-type]


async def test_a_path_never_goes_over_a_row_that_is_not_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    est = _Estate()
    a, b = est.node("a"), est.node("b")
    gone = est.node("gone", live=False)
    legacy_id = uuid.uuid4()
    legacy = est.node("old", scope=f"legacy:{legacy_id}", node_id=legacy_id)
    for middle in (gone, legacy):
        est.edge(a, "depends-on", middle)
        est.edge(middle, "depends-on", b)
    est.edge(a, "depends-on", b, live=False)
    est.edge(a, "runs-on", b, properties={"superseded_by": str(uuid.uuid4())})
    await _save(est)
    op = _operator(est.tenant_id)

    assert _said(await read_path(op, a, b)) == ("no_path", None, None)
    for start, goal in ((a, gone), (gone, a), (a, legacy), (a, uuid.uuid4())):
        with pytest.raises(FocusNodeNotFoundError):
            await read_path(op, start, goal)

    stitched = _Estate()
    c, d = stitched.node("c"), stitched.node("d")
    stitched.edge(c, "same-as", d, discovered_by="stitcher")
    await _save(stitched)
    op = _operator(stitched.tenant_id)
    assert _names(await read_path(op, c, d)) == ["c", "d"]
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    assert _said(await read_path(op, c, d)) == ("no_path", None, None)


async def test_another_tenant_is_never_an_end_or_a_step_of_a_path() -> None:
    mine, theirs = _Estate(), _Estate()
    a, b = mine.node("a"), mine.node("b")
    foreign = theirs.node("foreign")
    # Rows that must not exist: they cross into the other tenant.
    mine.edge(a, "depends-on", foreign)
    mine.edge(foreign, "depends-on", b)
    theirs.edge(a, "depends-on", b)
    await _save(theirs, mine)

    assert _said(await read_path(_operator(mine.tenant_id), a, b)) == ("no_path", None, None)
    for tenant_id, start, goal in (
        (mine.tenant_id, a, foreign),
        (mine.tenant_id, foreign, a),
        (theirs.tenant_id, a, b),
    ):
        with pytest.raises(FocusNodeNotFoundError):
            await read_path(_operator(tenant_id), start, goal)


async def test_a_path_does_not_go_through_a_target_the_caller_may_not_see() -> None:
    est, ids, allowed, hidden = await _scoped_estate()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=est.tenant_id,
                principal_sub=_SUB,
                entries=[{"target_id": str(allowed)}, {"no_target": True}],
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )
        await session.execute(text("UPDATE graph_edge SET last_seen = NULL WHERE kind = 'runs-on'"))
        edge = _Estate()
        edge.tenant_id = est.tenant_id
        edge.edge(ids["hid_host"], "belongs-to", ids["vis_host"])
        session.add_all(edge.edges)
    person = _operator(est.tenant_id)
    service = _operator(est.tenant_id, PrincipalKind.SERVICE)

    assert _names(await read_path(person, ids["vis_vm"], ids["vis_host"])) == [
        "vis-vm",
        "hid-host",
        "vis-host",
    ]
    answer = await read_path(service, ids["vis_vm"], ids["vis_host"])
    assert _said(answer) == ("no_path", None, None)
    assert str(hidden) not in answer.model_dump_json()
    with pytest.raises(FocusNodeNotFoundError):
        await read_path(service, ids["vis_vm"], ids["hid_host"])

    with bound_target_view(None), pytest.raises(NoTargetViewError):  # type: ignore[arg-type]
        await read_path(person, ids["vis_vm"], ids["vis_host"])


async def test_stored_properties_never_leave() -> None:
    secret = "made-up-password-4781"
    est = _Estate()
    a, b = est.node("a"), est.node("b")
    est.edge(a, "runs-on", b, properties={"password": secret})
    for node in est.nodes:
        node.properties = {"password": secret}
    await _save(est)

    answer = await read_path(_operator(est.tenant_id), a, b)
    assert answer.status == "found"
    assert secret not in answer.model_dump_json()


@pytest.mark.parametrize("table", ["graph_edge", "graph_node", "targets"])
async def test_a_failed_read_is_an_error_and_not_no_path(table: str) -> None:
    est, ids = await _stack()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text(f"ALTER TABLE {table} RENAME TO hidden_{table}"))
    with pytest.raises(OperationalError):
        await read_path(_operator(est.tenant_id), ids["app"], ids["rack"])
