# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who sees what on the timeline, history, diff, status and focus routes.

The sessions hold real signed access tokens. The seed and the sign-in are those
of ``test_ui_topology_table_scope.py``, which tests the table and the drawer.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import re
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphNode,
    GraphNodeHistory,
    Sensor,
    Target,
)
from meho_backplane.targets.caller_view import TargetView
from meho_backplane.topology import query
from meho_backplane.topology import visibility as visibility_module
from meho_backplane.topology.history import edge_snapshot, node_snapshot
from meho_backplane.ui.auth import middleware
from meho_backplane.ui.routes.topology import status as status_route
from meho_backplane.ui.routes.topology import temporal as temporal_route
from tests import test_ui_operator_read_floor as floor_tests
from tests import test_ui_topology_table_scope as table_tests
from tests.test_ui_topology_table_scope import (
    _ALPHA,
    _EVERY_NAME,
    _HTMX,
    _NOW,
    _SECRET,
    _SERVICE,
    _TENANT_A,
    _TENANT_B,
    _add_failing_dependency,
    _assert_hidden,
    _delete_targets,
    _get,
    _Ids,
    _node,
    _scope,
)

_bff_env = table_tests._bff_env
only_alpha_in_view = table_tests.only_alpha_in_view

#: The app keeps no state between calls, and building it takes seconds.
_one_app = functools.cache(floor_tests._build_app)


@pytest.fixture(autouse=True)
def _build_the_app_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(floor_tests, "_build_app", _one_app)


_TIMELINE = "/ui/topology/timeline"
_DIFF = "/ui/topology/diff"
_HISTORY = "/ui/topology/history"
_STATUS = "/ui/topology/api/status"
_FOCUS = "/ui/topology/api/focus"
_WINDOW = {"ts1": "2026-11-01T00:00", "ts2": "2026-12-31T00:00"}
_NO_TARGET: dict[str, object] = {"no_target": True}
_EVERY_TARGET: dict[str, object] = {"target_name_pattern": "*"}
#: Nodes that are deleted for good. Only their history is left.
_GONE = ["alpha-gone", "beta-gone"]


def _node_row(
    node: GraphNode, minute: int, *, before: dict[str, Any] | None = None, gone: bool = False
) -> GraphNodeHistory:
    state = node_snapshot(node)
    return GraphNodeHistory(
        node_id=None if gone else node.id,
        tenant_id=node.tenant_id,
        change_kind="removed" if gone else ("updated" if before else "created"),
        snapshot={"before": state, "after": None} if gone else {"before": before, "after": state},
        valid_from=_NOW + timedelta(minutes=minute),
    )


async def _seed_history(ids: _Ids) -> None:
    """One "created" row for each node and edge, and the rows that are hard to judge.

    ``alpha-vm`` came from beta. ``beta-node`` was on alpha before. Of the two
    nodes in :data:`_GONE` only the "removed" row is left.
    """
    async with get_sessionmaker()() as session, session.begin():
        nodes = {node.name: node for node in await session.scalars(sa.select(GraphNode))}
        on_beta = {**node_snapshot(nodes["alpha-vm"]), "target_id": str(ids["beta"])}
        on_alpha = {**node_snapshot(nodes["beta-node"]), "target_id": str(ids["alpha"])}
        session.add_all(_node_row(node, 1) for node in nodes.values())
        session.add(_node_row(nodes["alpha-vm"], 2, before={**on_beta, "name": "name-on-beta"}))
        session.add(
            GraphNodeHistory(
                node_id=ids["beta-node"],
                tenant_id=_TENANT_A,
                change_kind="updated",
                snapshot={"before": on_alpha, "after": on_alpha},
                valid_from=_NOW + timedelta(minutes=3),
            )
        )
        for name in _GONE:
            gone = _node(name, ids[name.split("-")[0]], kind="vm", tenant=_TENANT_A)
            ids[name] = gone.id
            session.add(_node_row(gone, 4, gone=True))
        # A row that does not say which target it is about.
        session.add(
            GraphNodeHistory(
                node_id=ids["alpha-host"],
                tenant_id=_TENANT_A,
                change_kind="updated",
                snapshot={"before": None, "after": {"kind": "vm", "name": "no-target-key"}},
                valid_from=_NOW + timedelta(minutes=5),
            )
        )
        for edge in await session.scalars(sa.select(GraphEdge)):
            session.add(
                GraphEdgeHistory(
                    edge_id=edge.id,
                    tenant_id=edge.tenant_id,
                    change_kind="created",
                    snapshot={"before": None, "after": edge_snapshot(edge)},
                    valid_from=_NOW + timedelta(minutes=1),
                )
            )
            ids[f"edge of {edge.from_node_id}"] = edge.id


@pytest.fixture
def ids(_bff_env: None) -> _Ids:
    found = asyncio.run(table_tests._seed())
    asyncio.run(table_tests._lose_the_target_of_the_stray_node())
    asyncio.run(_seed_history(found))
    return found


def _changes(response: httpx.Response) -> list[str]:
    """What each row of the timeline or of the diff says, without the edges, sorted."""
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    found = re.findall(r'<span class="text-muted">(.*?)</span>', response.text)
    return sorted(row for row in found if "depends-on" not in row)


def _edge_count(response: httpx.Response) -> int:
    return len(re.findall(r'<span class="text-muted">[a-z]+ (?:edge )?depends-on<', response.text))


def _history(name: str, **params: str) -> httpx.Response:
    return _get(f"{_HISTORY}/{name}", login=_SERVICE, **params)


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_the_timeline_has_only_rows_of_visible_nodes(
    ids: _Ids, headers: dict[str, str] | None
) -> None:
    everything = _get(_TIMELINE, headers=headers)
    assert len(_changes(everything)) == 10 and _edge_count(everything) == 4

    _scope(_ALPHA)
    limited = _get(_TIMELINE, login=_SERVICE, headers=headers)
    assert _changes(limited) == [
        "created host alpha-host",
        "created vm alpha-vm",
        "removed vm alpha-gone",
        "updated vm alpha-vm",
    ]
    assert 'title="2026-12-01 00:02:00 UTC"' in limited.text
    # Only the edge between the two alpha nodes. The others name a hidden node.
    assert _edge_count(limited) == 1
    _assert_hidden(limited, ids, "beta-node", "rack-node", "stray-node", "beta-gone")
    for name in ("beta-node", "rack-node", "stray-node"):
        assert str(ids[f"edge of {ids[name]}"]) not in limited.text
    assert _SECRET not in limited.text


def test_the_diff_has_only_changes_of_visible_nodes(ids: _Ids) -> None:
    everything = _get(_DIFF, **_WINDOW)
    assert len(_changes(everything)) == 7 and _edge_count(everything) == 4

    _scope(_ALPHA)
    limited = _get(_DIFF, login=_SERVICE, **_WINDOW)
    assert _changes(limited) == [
        "created node host alpha-host",
        "created node vm alpha-vm",
        "removed node vm alpha-gone",
    ]
    assert _edge_count(limited) == 1 and "Changes (4)" in limited.text
    _assert_hidden(limited, ids, "beta-node", "rack-node", "stray-node", "beta-gone")
    # The kind of a hidden node finds nothing, like a kind that no node has.
    for kind in ("datastore", "no-such-kind"):
        assert _changes(_get(_DIFF, login=_SERVICE, kind=kind, **_WINDOW)) == []


def test_a_no_target_entry_adds_only_rows_without_a_target(ids: _Ids) -> None:
    _scope(_ALPHA, _NO_TARGET)
    for url, params in ((_TIMELINE, {}), (_DIFF, _WINDOW)):
        limited = _get(url, login=_SERVICE, **params)
        assert any("rack-node" in row for row in _changes(limited))
        assert _edge_count(limited) == 2
        _assert_hidden(limited, ids, "beta-node", "stray-node", "beta-gone")
        assert "no-target-key" not in limited.text


async def _add_rows(ids: _Ids, target: str, count: int, *, minute: int) -> None:
    async with get_sessionmaker()() as session, session.begin():
        nodes = [
            _node(f"{target}-{number:03}", ids[target], kind="vm", tenant=_TENANT_A)
            for number in range(count)
        ]
        session.add_all(nodes)
        await session.flush()
        session.add_all(_node_row(node, minute) for node in nodes)


def test_a_timeline_page_is_full_and_leads_to_every_visible_row(ids: _Ids) -> None:
    """Hidden rows that are newer must not use up a page or end the list."""
    asyncio.run(_add_rows(ids, "alpha", 60, minute=10))
    asyncio.run(_add_rows(ids, "beta", 60, minute=20))
    _scope(_ALPHA)
    first = _get(_TIMELINE, login=_SERVICE)
    (cursor,) = re.findall(r'data-next-cursor="(.*?)"', first.text)
    second = _get(_TIMELINE, login=_SERVICE, headers=_HTMX, cursor=cursor)
    assert "timeline-load-more" not in second.text
    assert len(_changes(first)) == 50 and "beta" not in first.text + second.text
    names = {row for row in _changes(first) + _changes(second) if "created vm alpha-0" in row}
    assert len(names) == 60


def test_hidden_changes_do_not_use_up_the_diff(ids: _Ids, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "_DIFF_HARD_CAP", 5)
    monkeypatch.setattr(query, "_DIFF_FETCH_RESOURCE_CAP", 6)
    asyncio.run(_add_rows(ids, "beta", 10, minute=0))  # The oldest: they come first.
    assert 'data-truncated="true"' in _get(_DIFF, **_WINDOW).text
    _scope(_ALPHA)
    limited = _get(_DIFF, login=_SERVICE, **_WINDOW)
    assert "Changes (4)" in limited.text and "data-truncated" not in limited.text


async def _set_target(name: str, **values: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(sa.update(Target).where(Target.name == name).values(**values))


def test_a_hidden_target_in_the_timeline_filter_looks_like_an_unknown_one(ids: _Ids) -> None:
    asyncio.run(_set_target("alpha", aliases=["shared", "first"]))
    asyncio.run(_set_target("beta", aliases=["shared", "second"]))

    def _filtered(target: str, login: str | None = _SERVICE) -> httpx.Response:
        return _get(_TIMELINE, login=login, target=target)

    assert "beta" in _filtered("bet", login=None).text  # A person gets the near miss.
    _scope(_ALPHA)
    unknown = _filtered("nowhere")
    assert unknown.status_code == 404 and "timeline-near-misses" not in unknown.text
    for hidden in ("beta", "bet", "second"):
        found = _filtered(hidden)
        assert found.status_code == 404
        assert found.text.replace(f">{hidden}<", ">nowhere<") == unknown.text
        assert str(ids["beta"]) not in found.text
    near = _filtered("ALP")
    assert near.status_code == 404 and "?target=alpha" in near.text
    # Two targets have the alias "shared". The caller may see one of them.
    for name in ("alpha", "first", "shared"):
        assert "created vm alpha-vm" in _changes(_filtered(name))


def test_the_history_of_a_hidden_node_looks_like_one_that_never_existed(ids: _Ids) -> None:
    assert _history("beta-node").status_code == 200
    _scope(_ALPHA)
    unknown = _history("nowhere")
    assert unknown.status_code == 404 and unknown.headers["cache-control"] == "no-store"
    for name in ("beta-node", "rack-node", "stray-node"):
        for params in ({}, {"node_id": str(ids[name])}):
            hidden = _history(name, **params)
            assert hidden.status_code == 404
            assert hidden.text.replace(name, "nowhere") == unknown.text


def test_a_hidden_node_does_not_make_a_visible_name_ambiguous(ids: _Ids) -> None:
    async def _same_name() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(_node("alpha-vm", ids["beta"], kind="datastore", tenant=_TENANT_A))

    asyncio.run(_same_name())
    person = _get(f"{_HISTORY}/alpha-vm")
    assert person.status_code == 409 and "datastore" in person.text
    _scope(_ALPHA)
    limited = _history("alpha-vm")
    assert limited.status_code == 200 and "datastore" not in limited.text


def test_the_history_leaves_out_what_a_node_was_on_a_hidden_target(ids: _Ids) -> None:
    person = _get(f"{_HISTORY}/alpha-vm")
    assert "name-on-beta" in person.text and str(ids["beta"]) in person.text
    _scope(_ALPHA)
    limited = _history("alpha-vm")
    assert limited.text.count('data-test="history-row"') == 2
    assert "name-on-beta" not in limited.text and str(ids["beta"]) not in limited.text
    # A row that does not say which target it is about is not shown either.
    assert "no-target-key" in _get(f"{_HISTORY}/alpha-host").text
    assert "no-target-key" not in _history("alpha-host").text


async def _add_state(
    ids: _Ids, kind: str, *, before: object, after: object, edge: bool = False
) -> None:
    """The newest history row of ``alpha-host``, or of the edge that ``alpha-vm`` has to it."""
    fields = {
        "tenant_id": _TENANT_A,
        "change_kind": kind,
        "snapshot": {"before": before, "after": after},
        "valid_from": _NOW + timedelta(minutes=30),
    }
    async with get_sessionmaker()() as session, session.begin():
        if edge:
            row = GraphEdgeHistory(edge_id=ids[f"edge of {ids['alpha-vm']}"], **fields)
        else:
            row = GraphNodeHistory(node_id=ids["alpha-host"], **fields)
        session.add(row)


def _on(ids: _Ids, target: str, **more: object) -> dict[str, object]:
    return {"target_id": str(ids[target]), **more}


@pytest.mark.parametrize(
    "case", ["updated-no-key", "updated-text", "removed-no-key", "removed-on-beta"]
)
def test_the_other_state_of_a_row_never_makes_it_visible(ids: _Ids, case: str) -> None:
    """The row shows one state. Only the other one is on the visible target."""
    kind, fault = case.split("-", 1)
    shown: object = {"kind": "vm", "name": "leaked-name"}
    if fault == "text":
        shown = "leaked-name"
    elif fault == "on-beta":
        shown = _on(ids, "beta", kind="vm", name="leaked-name")
    other = _on(ids, "alpha", kind="host", name="alpha-host")
    before, after = (shown, other) if kind == "removed" else (other, shown)
    asyncio.run(_add_state(ids, kind, before=before, after=after))

    person = _get(f"{_HISTORY}/alpha-host")
    assert person.text.count('data-test="history-row"') == 3 and "leaked-name" in person.text
    _scope(_ALPHA)
    limited = _history("alpha-host")
    assert limited.status_code == 200
    assert limited.text.count('data-test="history-row"') == 1
    timeline, diff = _get(_TIMELINE, login=_SERVICE), _get(_DIFF, login=_SERVICE, **_WINDOW)
    assert len(_changes(timeline)) == 4
    assert "created node host alpha-host" in _changes(diff)
    for response in (limited, timeline, diff):
        assert "leaked-name" not in response.text


@pytest.mark.parametrize("kind", ["updated", "removed"])
@pytest.mark.parametrize("fault", ["on-beta", "no-key", "text", "list", "odd-id", "list-id"])
def test_a_visible_row_shows_nothing_of_a_state_that_is_not(
    ids: _Ids, kind: str, fault: str
) -> None:
    """The state of the row has no name of its own, so nothing may stand in for it."""
    named = {"kind": "leaked-kind", "name": "leaked-name"}
    hidden: object = {
        "on-beta": _on(ids, "beta", **named),
        "no-key": named,
        "text": "leaked-name",
        "list": ["leaked-name"],
        "odd-id": {**named, "target_id": 5},
        "list-id": {**named, "target_id": [str(ids["alpha"])]},
    }[fault]
    shown = _on(ids, "alpha")
    before, after = (shown, hidden) if kind == "removed" else (hidden, shown)
    asyncio.run(_add_state(ids, kind, before=before, after=after))

    assert "leaked-name" in _get(f"{_HISTORY}/alpha-host").text
    if fault == "on-beta":  # An unlimited caller still gets the name from the other state.
        assert "leaked-name" in _get(_DIFF, **_WINDOW).text
    _scope(_ALPHA)
    limited = _history("alpha-host")
    assert limited.status_code == 200, limited.text
    assert limited.text.count('data-test="history-row"') == 2
    diff = _get(_DIFF, login=_SERVICE, **_WINDOW)
    net = "removed" if kind == "removed" else "created"
    assert f"{net} node unknown" in _changes(diff)
    for response in (limited, diff, _get(_TIMELINE, login=_SERVICE)):
        assert "leaked" not in response.text and str(ids["beta"]) not in response.text


@pytest.mark.parametrize("kind", ["updated", "removed"])
def test_an_edge_row_is_judged_by_the_nodes_of_the_state_it_shows(ids: _Ids, kind: str) -> None:
    other = {"from_node_id": str(ids["alpha-vm"]), "to_node_id": str(ids["alpha-host"])}
    shown = {"kind": "leaked-kind"}
    before, after = (shown, other) if kind == "removed" else (other, shown)
    asyncio.run(_add_state(ids, kind, before=before, after=after, edge=True))
    assert "leaked-kind" in _get(_TIMELINE).text and "leaked-kind" in _get(_DIFF, **_WINDOW).text
    _scope(_ALPHA)
    for url, params in ((_TIMELINE, {}), (_DIFF, _WINDOW)):
        limited = _get(url, login=_SERVICE, **params)
        assert _edge_count(limited) == 1 and "leaked-kind" not in limited.text


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
@pytest.mark.parametrize("login", [None, _SERVICE], ids=["person", "limited"])
def test_an_alias_of_two_visible_targets_gives_only_their_names(
    ids: _Ids, login: str | None, headers: dict[str, str] | None
) -> None:
    asyncio.run(_set_target("alpha", aliases=["shared", "first"]))
    asyncio.run(_set_target("beta", aliases=["shared", "second"]))
    _scope(_EVERY_TARGET)
    answer = _get(_TIMELINE, login=login, headers=headers, target="shared")
    assert answer.status_code == 409
    assert answer.headers["content-type"].startswith("text/html")
    assert answer.headers["cache-control"] == "no-store"
    assert re.findall(r'href="/ui/topology/timeline[?]target=(.*?)"', answer.text) == [
        "alpha",
        "beta",
    ]
    for text in (_SECRET, str(ids["alpha"]), str(ids["beta"]), "first", "second"):
        assert text not in answer.text
    for name in ("alpha", "beta"):
        assert _get(_TIMELINE, login=login, target=name).status_code == 200


def test_a_target_that_is_marked_deleted_keeps_the_limit(ids: _Ids) -> None:
    """Its row stays, so a scope can still cover it. Its nodes are then visible."""
    asyncio.run(_set_target("beta", deleted_at=_NOW))
    _scope(_ALPHA, _NO_TARGET)
    for url, params in ((_TIMELINE, {}), (_DIFF, _WINDOW)):
        _assert_hidden(_get(url, login=_SERVICE, **params), ids, "beta-node", "beta-gone")
    assert _history("beta-node").status_code == 404
    limited = _status(node=[str(ids["beta-node"])], group=[str(ids["beta"])])
    assert limited["estate"]["health"]["nodes"] == 3
    assert limited["missing_nodes"] == [str(ids["beta-node"])]
    assert limited["missing_groups"] == [str(ids["beta"])]
    unknown = _get(_TIMELINE, login=_SERVICE, target="nowhere")
    deleted = _get(_TIMELINE, login=_SERVICE, target="beta")
    assert unknown.status_code == deleted.status_code == 404
    assert deleted.text.replace(">beta<", ">nowhere<") == unknown.text


def test_a_scope_that_covers_a_target_marked_deleted_shows_its_nodes(ids: _Ids) -> None:
    asyncio.run(_set_target("beta", deleted_at=_NOW))
    _scope(_EVERY_TARGET)
    assert "created datastore beta-node" in _changes(_get(_TIMELINE, login=_SERVICE))
    assert _history("beta-node").status_code == 200
    assert _status()["estate"]["health"]["nodes"] == 3
    # The filter finds no deleted target, for nobody.
    for login in (None, _SERVICE):
        assert _get(_TIMELINE, login=login, target="beta").status_code == 404


def _status(login: str | None = _SERVICE, **params: Any) -> dict[str, Any]:
    response = _get(_STATUS, login=login, **params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body: dict[str, Any] = response.json()
    return body


def test_the_status_counts_and_names_only_what_is_visible(ids: _Ids) -> None:
    async def _prepare() -> None:
        await _add_failing_dependency(ids, "alpha-host", on="beta-node")
        async with get_sessionmaker()() as session, session.begin():
            on_beta = (await session.scalars(sa.select(Sensor))).one()
            fields = {
                column.key: getattr(on_beta, column.key)
                for column in sa.inspect(Sensor).column_attrs
                if column.key not in ("id", "name", "graph_node_id", "last_state")
            }
            for name, node in (("on-alpha", ids["alpha-vm"]), ("on-nothing", None)):
                row = Sensor(**fields, name=name, graph_node_id=node, last_state="ok")
                session.add(row)

    asyncio.run(_prepare())
    asked = {
        "node": [str(ids[name]) for name in _EVERY_NAME],
        "group": [str(ids["alpha"]), str(ids["beta"]), "unassigned"],
    }
    person = _status(login=None, **asked)
    assert person["estate"]["health"]["nodes"] == 5
    assert person["estate"]["discovery"]["targets"] == 2
    assert (person["estate"]["sensors"]["total"], person["estate"]["sensors"]["not_on_map"]) == (
        3,
        1,
    )
    assert person["missing_nodes"] == person["missing_groups"] == []
    (host,) = [node for node in person["nodes"] if node["id"] == str(ids["alpha-host"])]
    assert (host["impact"], host["impact_from"]) == ("critical", ["beta-node"])

    _scope(_ALPHA)
    limited = _status(**asked)
    health = limited["estate"]["health"]
    assert (health["nodes"], health["critical"], health["impacted_critical"]) == (2, 0, 0)
    assert limited["estate"]["discovery"]["targets"] == 1
    assert limited["estate"]["sensors"]["total"] == 1
    assert limited["estate"]["sensors"]["not_on_map"] is None
    assert [group["id"] for group in limited["groups"]] == [str(ids["alpha"])]
    assert limited["missing_groups"] == [str(ids["beta"]), "unassigned"]
    assert {node["id"] for node in limited["nodes"]} == {
        str(ids["alpha-host"]),
        str(ids["alpha-vm"]),
    }
    assert all(node["impact"] is None for node in limited["nodes"])
    assert set(limited["missing_nodes"]) == {
        str(ids[name]) for name in ("beta-node", "rack-node", "stray-node")
    }
    assert "beta-node" not in str(limited)


def test_the_status_does_not_count_a_node_of_a_deleted_target_as_unassigned(ids: _Ids) -> None:
    _scope(_EVERY_TARGET, _NO_TARGET)
    limited = _status(group=["unassigned"], node=[str(ids["stray-node"])])
    assert limited["groups"][0]["health"]["nodes"] == 1  # rack-node
    assert limited["estate"]["health"]["nodes"] == 4
    assert limited["missing_nodes"] == [str(ids["stray-node"])]
    assert _status(login=None, group=["unassigned"])["groups"][0]["health"]["nodes"] == 2


@pytest.mark.parametrize(
    ("entries", "deleted"),
    [
        ([_ALPHA, _NO_TARGET], ["beta"]),
        ([_EVERY_TARGET, _NO_TARGET], []),
    ],
    ids=["only-alpha-exists", "every-target-covered"],
)
def test_a_scope_that_covers_every_target_still_hides_nodes_of_deleted_ones(
    ids: _Ids, entries: list[dict[str, object]], deleted: list[str]
) -> None:
    """No target of the tenant is hidden here, but the target of the node is gone."""

    async def _prepare() -> None:
        await _delete_targets(*deleted)
        await _add_failing_dependency(ids, "alpha-host", on="stray-node")

    asyncio.run(_prepare())
    host, stray = str(ids["alpha-host"]), str(ids["stray-node"])
    calls = [
        (_FOCUS, {"mode": "blast_radius", "node": host, "direction": "both"}),
        (_FOCUS, {"mode": "unhealthy"}),
        (_TIMELINE, {}),
        (_DIFF, _WINDOW),
    ]
    for url, params in calls:
        assert "stray-node" in _get(url, **params).text
    lost = [
        (_FOCUS, {"mode": "blast_radius", "node": stray}),
        (_FOCUS, {"mode": "path", "node": host, "to": stray}),
        (f"{_HISTORY}/stray-node", {}),
    ]
    for url, params in lost:
        assert _get(url, **params).status_code == 200

    _scope(*entries)
    for url, params in calls:
        limited = _get(url, login=_SERVICE, **params)
        assert limited.status_code == 200, limited.text
        _assert_hidden(limited, ids, "stray-node")
    for url, params in lost:
        assert _get(url, login=_SERVICE, **params).status_code == 404


def _estate(part: str, login: str | None = _SERVICE, **params: Any) -> dict[str, Any]:
    response = _get(f"/ui/topology/api/{part}", login=login, **params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_the_estate_page_has_no_trace_of_a_node_of_a_deleted_target(ids: _Ids) -> None:
    """``stray-node`` is on no target that exists. A node without a target is inside of it."""

    async def _put_a_node_inside() -> None:
        async with get_sessionmaker()() as session, session.begin():
            inside = _node("inside-node", None, kind="host", tenant=_TENANT_A)
            session.add(inside)
            await session.flush()
            edge = table_tests._edge(inside.id, ids["stray-node"])
            edge.kind = "belongs-to"
            session.add(edge)
            ids["inside-node"] = inside.id

    def _reads(login: str | None) -> dict[str, Any]:
        return {
            "overview": _estate("overview", login=login),
            "unassigned": _estate("expand", login=login, group="unassigned"),
            "alpha": _estate("expand", login=login, group=str(ids["alpha"])),
            "search": _estate("search", login=login, q="node"),
            "branch": _estate("branch", login=login, node=str(ids["inside-node"])),
        }

    def _loose_links(overview: dict[str, Any]) -> list[int]:
        links = overview["links"]["items"]
        return [link["link_count"] for link in links if link["b"] == "unassigned"]

    asyncio.run(_put_a_node_inside())
    alone = [
        ("expand", {"parent": str(ids["stray-node"])}),
        ("branch", {"node": str(ids["stray-node"])}),
    ]
    links = {"a": str(ids["alpha"]), "b": "unassigned"}
    person = _reads(None)
    assert person["overview"]["totals"]["nodes"] == 6
    assert _loose_links(person["overview"]) == [2]
    assert all("stray-node" in str(answer) for part, answer in person.items() if part != "overview")
    assert "stray-node" in _get("/ui/topology/links", **links).text
    for part, params in alone:
        _estate(part, login=None, **params)

    _scope(_EVERY_TARGET, _NO_TARGET)
    limited = _reads(_SERVICE)
    assert limited["overview"]["totals"]["nodes"] == 5
    assert limited["overview"]["groups"]["items"][-1]["node_count"] == 2
    assert _loose_links(limited["overview"]) == [1]
    assert limited["unassigned"]["total_count"] == 2
    assert {node["name"] for node in limited["unassigned"]["nodes"]} == {
        "rack-node",
        "inside-node",
    }
    assert limited["search"]["total_count"] == 3
    assert [step["name"] for step in limited["branch"]["branch"]] == ["inside-node"]
    listed = _get("/ui/topology/links", login=_SERVICE, **links)
    assert listed.status_code == 200 and "rack-node" in listed.text
    for text in (str(limited), listed.text):
        assert "stray-node" not in text and str(ids["stray-node"]) not in text
    for part, params in alone:
        response = _get(f"/ui/topology/api/{part}", login=_SERVICE, **params)
        assert response.status_code == 404 and "stray-node" not in response.text


def test_a_node_of_a_deleted_target_does_not_change_the_structure_mark(ids: _Ids) -> None:
    async def _remove_the_stray_node() -> None:
        async with get_sessionmaker()() as session, session.begin():
            node = await session.get_one(GraphNode, ids["stray-node"])
            await session.execute(sa.delete(GraphEdge).where(GraphEdge.from_node_id == node.id))
            await session.delete(node)

    def _marks() -> tuple[Any, Any]:
        limited = _status(structure="true")
        assert limited["estate"]["health"]["nodes"] == 4
        return limited["structure"], _status(login=None, structure="true")["structure"]

    _scope(_EVERY_TARGET, _NO_TARGET)
    limited, person = _marks()
    asyncio.run(_remove_the_stray_node())
    limited_after, person_after = _marks()
    assert limited and limited == limited_after
    assert person != person_after


def test_a_limited_target_view_holds(ids: _Ids, only_alpha_in_view: None) -> None:
    for url, params in ((_TIMELINE, {}), (_DIFF, _WINDOW)):
        limited = _get(url, **params)
        assert _edge_count(limited) == 1
        _assert_hidden(limited, ids, "beta-node", "rack-node", "stray-node", "beta-gone")
    assert _get(f"{_HISTORY}/beta-node").status_code == 404
    assert _get(f"{_HISTORY}/alpha-vm").status_code == 200
    assert _status(login=None)["estate"]["health"]["nodes"] == 2


def test_the_view_and_the_read_scope_count_together(ids: _Ids, only_alpha_in_view: None) -> None:
    _scope({"target_name_pattern": "beta"}, _NO_TARGET)
    assert _changes(_get(_TIMELINE, login=_SERVICE)) == []
    assert _changes(_get(_DIFF, login=_SERVICE, **_WINDOW)) == []
    assert _history("alpha-vm").status_code == 404
    assert _status()["estate"]["health"]["nodes"] == 0


def test_a_view_that_sees_nothing_gets_no_row(ids: _Ids, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(middleware, "WHOLE_TENANT", TargetView("asker", sees_nothing=True))
    timeline = _get(_TIMELINE)
    assert _changes(timeline) == [] and 'data-test="timeline-empty"' in timeline.text
    assert "Changes (0)" in _get(_DIFF, **_WINDOW).text
    assert _status(login=None)["estate"]["health"]["nodes"] == 0


def test_a_service_login_without_a_scope_sees_what_a_person_sees(ids: _Ids) -> None:
    for url, params in ((_TIMELINE, {}), (_DIFF, _WINDOW)):
        person, service = _get(url, **params), _get(url, login=_SERVICE, **params)
        assert _changes(service) == _changes(person)
        assert any("stray-node" in row for row in _changes(person))
    assert _status()["estate"] == _status(login=None)["estate"]


def test_a_second_tenant_sees_only_its_own_history(ids: _Ids) -> None:
    assert _changes(_get(_TIMELINE, tenant_id=_TENANT_B)) == ["created vm gamma-node"]
    assert _changes(_get(_DIFF, tenant_id=_TENANT_B, **_WINDOW)) == ["created node vm gamma-node"]
    assert _get(f"{_HISTORY}/alpha-vm", tenant_id=_TENANT_B).status_code == 404
    assert _get(_TIMELINE, tenant_id=_TENANT_B, target="alpha").status_code == 404


_PAGES = pytest.mark.parametrize(
    ("url", "params", "headers"),
    [
        (_TIMELINE, {}, None),
        (_TIMELINE, {}, _HTMX),
        (_DIFF, _WINDOW, None),
        (f"{_HISTORY}/alpha-vm", {}, None),
        (_STATUS, {}, None),
    ],
    ids=["timeline", "timeline-fragment", "diff", "history", "status"],
)


def _assert_unavailable(response: httpx.Response, logs: list[Any], error_class: str) -> None:
    assert response.status_code == 503
    for text in (*_EVERY_NAME, "No graph changes", "No net changes", _SECRET):
        assert text not in response.text
    (entry,) = [entry for entry in logs if entry["event"].endswith("_unavailable")]
    assert entry["error_class"] == error_class and entry["tenant_id"] == str(_TENANT_A)
    assert _SECRET not in str(logs)


@_PAGES
def test_without_a_bound_view_the_answer_is_503(
    ids: _Ids,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    params: dict[str, str],
    headers: dict[str, str] | None,
) -> None:
    monkeypatch.setattr(middleware, "bound_target_view", lambda _view: contextlib.nullcontext())
    with capture_logs() as logs:
        response = _get(url, headers=headers, **params)
    _assert_unavailable(response, logs, "NoTargetViewError")


@pytest.mark.parametrize("part", ["scope", "rows"])
@pytest.mark.parametrize("error", ["database", "network"])
@_PAGES
def test_a_failed_read_is_503_and_never_an_empty_list(
    ids: _Ids,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    params: dict[str, str],
    headers: dict[str, str] | None,
    error: str,
    part: str,
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    if part == "scope":
        monkeypatch.setattr(visibility_module, "split_by_read_scope", _fail)
    else:
        for name in ("query_timeline", "query_diff", "query_history"):
            monkeypatch.setattr(temporal_route, name, _fail)
        monkeypatch.setattr(status_route, "read_topology_status", _fail)
    with capture_logs() as logs:
        response = _get(url, login=_SERVICE, headers=headers, **params)
    expected = "ConnectionRefusedError" if error == "network" else "OperationalError"
    _assert_unavailable(response, logs, expected)


def test_a_wrong_id_is_refused_before_any_read(ids: _Ids) -> None:
    wrong = str(uuid.uuid4())[:-1]
    assert _get(f"{_HISTORY}/alpha-vm", login=_SERVICE, node_id=wrong).status_code == 422
    assert _get(_STATUS, login=_SERVICE, node=wrong).status_code == 422
