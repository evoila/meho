# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only the nodes that need a look (``topology/focus_unhealthy.py``)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ServicePrincipalReadScope
from meho_backplane.targets.caller_view import NoTargetViewError, bound_target_view
from meho_backplane.topology import focus, focus_unhealthy
from meho_backplane.topology.focus_unhealthy import (
    FocusUnhealthy,
    TopologyHealthUnavailableError,
    UnhealthyCounts,
    read_unhealthy,
)
from tests import test_topology_focus as focus_tests
from tests.test_topology_estate_status import _NOW, _TENANT_A, _TENANT_B, _Graph
from tests.test_topology_focus import _SUB, _operator

_settings_env = focus_tests._settings_env
_console_view = focus_tests._console_view


async def _read(kind: PrincipalKind = PrincipalKind.USER) -> FocusUnhealthy:
    return await read_unhealthy(_operator(_TENANT_A, kind), now=_NOW)


def _states(answer: FocusUnhealthy) -> dict[str, tuple[str, str | None]]:
    """Own status and impact of the nodes that need a look, in the order of the answer."""
    return {node.name: (node.status, node.impact) for node in answer.nodes if not node.context}


def _context(answer: FocusUnhealthy) -> list[str]:
    return [node.name for node in answer.nodes if node.context]


def _counts(**values: int) -> UnhealthyCounts:
    return UnhealthyCounts(**dict.fromkeys(UnhealthyCounts.model_fields, 0) | values)


async def _estate(tenant_id: uuid.UUID = _TENANT_A) -> dict[str, uuid.UUID]:
    """app -> vm -> host -> rack; the host is critical. The rest has no failure from it."""
    graph = _Graph(tenant_id)
    site = graph.target("site")
    ids = {
        name: graph.node(name, kind=kind, target_id=site)
        for name, kind in (
            ("app", "service"),
            ("vm", "vm"),
            ("host", "host"),
            ("store", "datastore"),
            ("quiet", "vm"),
            ("other-host", "host"),
        )
    }
    ids["rack"] = graph.node("rack", kind="rack", source="curated")
    graph.edge(ids["app"], ids["vm"], "depends-on")
    graph.edge(ids["vm"], ids["host"])
    graph.edge(ids["vm"], ids["store"], "mounts")
    graph.edge(ids["host"], ids["rack"], "belongs-to")
    graph.edge(ids["quiet"], ids["other-host"])
    graph.sensor(ids["host"], "critical")
    graph.sensor(ids["store"], "degraded")
    graph.sensor(ids["quiet"], "ok")
    ids["site"] = site
    await graph.save()
    return ids


async def test_only_failures_are_listed_with_what_they_are_on() -> None:
    await _estate()
    answer = await _read()

    # Own failures first, then the nodes that a failure reaches.
    assert list(_states(answer).items()) == [
        ("host", ("critical", None)),
        ("store", ("warning", None)),
        ("app", ("unmonitored", "critical")),
        ("vm", ("unmonitored", "critical")),
    ]
    # The rack has no failure. It is there because the host is in it.
    assert _context(answer) == ["rack"]
    names = {node.id: node.name for node in answer.nodes}
    assert {(names[e.from_node_id], e.kind, names[e.to_node_id]) for e in answer.edges} == {
        ("app", "depends-on", "vm"),
        ("vm", "runs-on", "host"),
        ("vm", "mounts", "store"),
        ("host", "belongs-to", "rack"),
    }
    assert answer.counts == _counts(critical=1, warning=1, impacted_critical=2, monitored=3)
    assert (answer.sensor_health, answer.complete, answer.limit_reason) == ("available", True, None)
    assert (answer.nodes[0].target_name, answer.nodes[-1].target_name) == ("site", None)


@pytest.mark.parametrize(
    ("states", "said", "counts"),
    [
        ([], "unavailable", _counts()),
        (["unknown", "skip"], "unavailable", _counts(monitored=2, no_answer=2)),
        (["ok", "unknown"], "partial", _counts(monitored=2, no_answer=1)),
        (["ok", "ok"], "available", _counts(monitored=2)),
    ],
)
async def test_a_list_without_failures_says_whether_the_sensors_can_tell(
    states: list[str], said: str, counts: UnhealthyCounts
) -> None:
    graph = _Graph()
    graph.node("bare")
    for number, state in enumerate(states):
        graph.sensor(graph.node(f"n-{number}"), state)
    await graph.save()

    answer = await _read()
    # A node that nobody can judge is listed. A healthy one and a bare one are not.
    silent = {f"n-{i}": ("unknown", None) for i, state in enumerate(states) if state != "ok"}
    assert (_states(answer), answer.edges, answer.complete) == (silent, [], True)
    assert (answer.sensor_health, answer.counts) == (said, counts)


async def test_late_and_paused_sensors_do_not_prove_that_all_is_well() -> None:
    graph = _Graph()
    graph.sensor(graph.node("late"), "ok", next_fire_at=_NOW - timedelta(days=1))
    graph.sensor(graph.node("paused"), "critical", status="paused")
    # Pinned to nodes that are not on the map, so they say nothing about it.
    graph.sensor(graph.node("gone", last_seen=None), "critical")
    graph.sensor(graph.node("old", source_scope=f"legacy:{uuid.uuid4()}"), "ok")
    await graph.save()

    answer = await _read()
    assert answer.sensor_health == "unavailable"
    assert _states(answer) == {"late": ("unknown", None), "paused": ("unknown", None)}
    assert answer.counts == _counts(monitored=2, no_answer=2)


async def test_the_worst_comes_first_and_a_reached_node_names_the_cause() -> None:
    graph = _Graph()
    ids = {name: graph.node(name) for name in ("a-silent", "vm", "app", "host", "store", "rack")}
    graph.edge(ids["vm"], ids["host"])
    graph.edge(ids["app"], ids["store"], "mounts")
    graph.edge(ids["host"], ids["rack"], "belongs-to")
    for name, state in (("host", "critical"), ("store", "degraded"), ("a-silent", "unknown")):
        graph.sensor(ids[name], state)
    graph.sensor(ids["vm"], "unknown")  # silent itself, and a failure reaches it
    await graph.save()

    answer = await _read()
    assert list(_states(answer).items()) == [
        ("host", ("critical", None)),
        ("store", ("warning", None)),
        ("vm", ("unknown", "critical")),
        ("app", ("unmonitored", "warning")),
        ("a-silent", ("unknown", None)),
    ]
    assert {node.name: node.impact_from for node in answer.nodes} == {
        "host": [],
        "store": [],
        "vm": ["host"],
        "app": ["store"],
        "a-silent": [],
        "rack": [],
    }


async def test_a_health_read_that_fails_is_never_an_empty_list() -> None:
    await _estate()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text("ALTER TABLE sensor RENAME TO hidden_sensor"))
    with pytest.raises(TopologyHealthUnavailableError):
        await _read()
    with bound_target_view(None), pytest.raises(NoTargetViewError):  # type: ignore[arg-type]
        await _read()


# --- limits ---------------------------------------------------------------


async def test_the_node_limit_keeps_the_worst_and_the_counts_stay_exact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _estate()
    monkeypatch.setattr(focus_unhealthy, "MAX_UNHEALTHY_NODES", 3)
    cut = await _read()
    monkeypatch.setattr(focus_unhealthy, "MAX_UNHEALTHY_NODES", 4)
    whole = await _read()

    assert list(_states(cut)) == ["host", "store", "app"]
    assert (cut.complete, cut.limit_reason) == (False, "node_limit")
    assert cut.counts == whole.counts
    # The machine is over the limit, but the app is on it: context, with its state.
    assert _context(cut) == ["rack", "vm"]
    assert [(n.status, n.impact) for n in cut.nodes if n.name == "vm"] == [
        ("unmonitored", "critical")
    ]
    assert (whole.complete, whole.limit_reason) == (True, None)


async def test_the_edge_limit_and_the_time_limit_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    await _estate()
    monkeypatch.setattr(focus, "MAX_FOCUS_EDGES", 3)
    cut = await _read()
    assert (cut.complete, cut.limit_reason, len(cut.edges)) == (False, "edge_limit", 3)
    # Edges between two listed nodes come first, so the rack is what is left out.
    assert _context(cut) == []
    monkeypatch.setattr(focus, "MAX_FOCUS_EDGES", 4)
    assert (await _read()).complete

    async def _late(*_args: Any) -> None:
        return None

    monkeypatch.setattr(focus, "_read", _late)
    slow = await _read()
    assert (slow.complete, slow.limit_reason, slow.edges) == (False, "time_limit", [])
    assert list(_states(slow)) == ["host", "store", "app", "vm"]


# --- who sees what --------------------------------------------------------


async def test_another_tenant_adds_no_node_no_count_and_no_failure() -> None:
    theirs = await _estate(_TENANT_B)
    graph = _Graph(_TENANT_A)
    vm = graph.node("vm")
    # A row that must not exist: my machine on their critical host.
    graph.edge(vm, theirs["host"])
    graph.sensor(theirs["host"], "critical")
    graph.sensor(vm, "ok")
    await graph.save()

    answer = await _read()
    assert (answer.nodes, answer.edges) == ([], [])
    assert answer.counts == _counts(monitored=1)
    other = await read_unhealthy(_operator(_TENANT_B), now=_NOW)
    assert other.counts.critical == 1
    assert "vm" in _states(other)


async def test_a_failure_the_caller_may_not_see_leaves_no_trace() -> None:
    graph = _Graph()
    mine, hidden = graph.target("mine"), graph.target("hidden")
    app = graph.node("app", target_id=mine)
    vm = graph.node("vm", target_id=mine)
    far = graph.node("far", target_id=mine)
    middle = graph.node("hidden-middle", target_id=hidden)
    bad = graph.node("hidden-host", kind="host", target_id=hidden)
    graph.edge(app, bad, "depends-on")
    # A failure of mine that comes back to me only through the hidden target.
    graph.edge(vm, middle)
    graph.edge(middle, far)
    graph.sensor(bad, "critical")
    graph.sensor(far, "degraded")
    await graph.save()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=_TENANT_A,
                principal_sub=_SUB,
                entries=[{"target_id": str(mine)}],
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )

    person = await _read()
    assert set(_states(person)) == {"hidden-host", "far", "app", "hidden-middle", "vm"}
    service = await _read(PrincipalKind.SERVICE)
    assert _states(service) == {"far": ("warning", None)}
    assert service.counts == _counts(warning=1, monitored=1)
    assert "hidden" not in service.model_dump_json()
    assert str(hidden) not in service.model_dump_json()


async def test_stored_properties_and_sensor_values_never_leave() -> None:
    secret = "made-up-password-4782"
    graph = _Graph()
    vm = graph.node("vm", properties={"password": secret})
    host = graph.node("host", kind="host", properties={"password": secret})
    graph.edge(vm, host, properties={"password": secret})
    graph.sensor(host, "critical", last_value=secret)
    await graph.save()

    answer = await _read()
    assert list(_states(answer)) == ["host", "vm"]
    assert secret not in answer.model_dump_json()
