# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Finding a node anywhere in the estate and the branch down to it (``topology/search.py``).

The routes are tested in ``test_ui_topology_search.py``, 10,000 nodes in one
target on PostgreSQL in ``integration/test_topology_search_pg.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import text, update
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, GraphNodeIdentity, ServicePrincipalReadScope
from meho_backplane.operations import _target_connector_limit
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.targets.caller_view import (
    WHOLE_TENANT,
    NoTargetViewError,
    TargetView,
    bound_target_view,
)
from meho_backplane.topology.expand import DEFAULT_EXPAND_NODES, read_expansion
from meho_backplane.topology.search import (
    MAX_BRANCH,
    MAX_MATCHES,
    MAX_QUERY_LENGTH,
    InvalidSearchCursorError,
    InvalidSearchTextError,
    NodeNotVisibleError,
    SearchMatch,
    TopologyBranch,
    TopologySearchPage,
    read_branch,
    search_topology,
)
from tests import test_topology_expand as expand_tests
from tests.test_topology_grouping import _Estate, _save

_settings_env = expand_tests._settings_env

_SUB = "made-up-login"
_SECRET = "made-up-password-8842"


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


async def _search(estate: _Estate, query: str, **options: Any) -> TopologySearchPage:
    return await search_topology(_operator(estate.tenant_id), query, **options)


async def _branch(estate: _Estate, node_id: uuid.UUID) -> TopologyBranch:
    return await read_branch(_operator(estate.tenant_id), node_id)


def _names(page: TopologySearchPage) -> list[str]:
    return [match.name for match in page.matches]


def _path(match: SearchMatch) -> list[str]:
    return [match.group_label, *(up.name for up in match.ancestors)]


async def _identify(estate: _Estate, node_id: uuid.UUID, key_type: str, value: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            GraphNodeIdentity(
                tenant_id=estate.tenant_id, node_id=node_id, key_type=key_type, key_value=value
            )
        )


# --- far past the first page ----------------------------------------------


async def test_a_node_far_past_the_first_page_is_found_and_its_branch_opens() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    cluster = est.node("cluster-1", kind="cluster", target=vc)
    folder = est.node("folder-1", kind="folder", target=vc)
    est.edge(folder, "belongs-to", cluster)
    # The wanted machine has the highest id, so it is on the last page.
    vms = [est.node(f"vm-{n:04}", target=vc, node_id=uuid.UUID(int=n + 1)) for n in range(400)]
    for vm in vms:
        est.edge(vm, "belongs-to", folder)
    disk = est.node("disk-of-0399", kind="disk", target=vc)
    est.edge(disk, "belongs-to", vms[399])
    await _save(est)
    first = await read_expansion(_operator(est.tenant_id), parent_id=folder)
    assert len(first.nodes) == DEFAULT_EXPAND_NODES
    assert vms[399] not in {node.id for node in first.nodes}

    page = await _search(est, "vm-0399")
    way = await _branch(est, page.matches[0].id)

    assert (_names(page), page.total_count, page.complete) == (["vm-0399"], 1, True)
    assert _path(page.matches[0]) == ["vc-a", "cluster-1", "folder-1"]
    assert [step.name for step in way.branch] == ["cluster-1", "folder-1", "vm-0399"]
    assert (way.node_id, way.group, way.group_label) == (vms[399], vc, "vc-a")
    assert way.branch_complete
    opened = await read_expansion(_operator(est.tenant_id), parent_id=way.node_id)
    assert [node.id for node in opened.nodes] == [disk]


async def test_each_step_of_a_branch_is_what_opening_the_step_before_lists() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    chain = [est.node(f"level-{n}", target=vc) for n in range(4)]
    for inner, outer in zip(chain[1:], chain, strict=False):
        est.edge(inner, "belongs-to", outer)
    await _save(est)

    branch = (await _branch(est, chain[-1])).branch

    places: list[dict[str, Any]] = [{"group": vc}, *({"parent_id": s.id} for s in branch[:-1])]
    for step, place in zip(branch, places, strict=True):
        listed = (await read_expansion(_operator(est.tenant_id), **place)).nodes
        assert step.model_dump() in [node.model_dump(exclude={"child_count"}) for node in listed]


# --- what matches ---------------------------------------------------------


async def test_the_best_match_comes_first() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    est.node("app-20", target=vc)
    est.node("APP-2", target=vc)
    est.node("my-app-2", target=vc)
    by_fqdn = est.node("zz", target=vc)
    est.node("other", target=vc)
    await _save(est)
    await _identify(est, by_fqdn, "fqdn", "app-2.example.test")

    page = await _search(est, "  app-2 ")

    assert [(m.name, m.matched_on) for m in page.matches] == [
        ("APP-2", "exact"),
        ("app-20", "name"),
        ("my-app-2", "name"),
        ("zz", "identity"),
    ]


@pytest.mark.parametrize(
    ("key_type", "stored", "asked"),
    [
        ("ip", "192.0.2.7", "192.0.2.7"),
        ("mac", "00:50:56:aa:bb:cc", "00-50-56-AA-BB-CC"),
        (
            "bios-uuid",
            "4210aaaa-0000-4000-8000-00000000000a",
            "4210AAAA-0000-4000-8000-00000000000A",
        ),
        ("fqdn", "app.example.test", "APP.example.test"),
    ],
)
async def test_an_identity_is_an_exact_match_however_it_is_written(
    key_type: str, stored: str, asked: str
) -> None:
    est = _Estate()
    wanted = est.node("wanted", target=est.target("vc-a"))
    est.node("other", source="curated")
    await _save(est)
    await _identify(est, wanted, key_type, stored)

    page = await _search(est, asked)

    assert [(m.id, m.matched_on) for m in page.matches] == [(wanted, "exact")]


async def test_a_node_id_is_an_exact_match() -> None:
    est = _Estate()
    wanted = est.node("wanted", source="curated")
    est.node("other", source="curated")
    await _save(est)
    page = await _search(est, str(wanted).upper())
    assert [(m.id, m.matched_on, m.group) for m in page.matches] == [
        (wanted, "exact", "unassigned")
    ]


@pytest.mark.parametrize("query", ["%", "_", "\\", "/", "a%b", "'; DROP TABLE graph_node; --"])
async def test_search_signs_are_plain_text(query: str) -> None:
    est = _Estate()
    est.node("plain", source="curated")
    est.node(f"has-{query}-in-it", source="curated")
    await _save(est)
    assert _names(await _search(est, query)) == [f"has-{query}-in-it"]


@pytest.mark.parametrize("query", ["", "  ", "\t\n", "a\x00b", "a" * (MAX_QUERY_LENGTH + 1)])
async def test_a_text_that_cannot_match_is_refused_and_not_read_as_everything(query: str) -> None:
    est = _Estate()
    est.node("a", source="curated")
    await _save(est)
    with pytest.raises(InvalidSearchTextError):
        await _search(est, query)


@pytest.mark.parametrize("limit", [0, -1, MAX_MATCHES + 1])
async def test_a_wrong_limit_is_refused(limit: int) -> None:
    with pytest.raises(ValueError, match="limit"):
        await _search(_Estate(), "a", limit=limit)


async def test_only_the_live_graph_is_searched() -> None:
    est = _Estate()
    vc, removed = est.target("vc-a"), est.target("vc-old", deleted=True)
    est.node("app-live", target=vc)
    gone = est.node("app-gone", target=vc, live=False)
    aside = est.node("app-aside", target=vc, scope=f"legacy:{uuid.uuid4()}")
    est.node("app-on-removed", target=removed)
    await _save(est)

    page = await _search(est, "app")

    # The nodes of a removed target stay on the map, so they are found too.
    assert {(m.name, m.group_label) for m in page.matches} == {
        ("app-live", "vc-a"),
        ("app-on-removed", "vc-old"),
    }
    for node_id in (gone, aside, uuid.uuid4()):
        with pytest.raises(NodeNotVisibleError):
            await _branch(est, node_id)


async def test_no_match_is_a_complete_empty_answer() -> None:
    est = _Estate()
    est.node("a", source="curated")
    await _save(est)
    page = await _search(est, "nowhere")
    assert (page.matches, page.total_count, page.complete) == ([], 0, True)
    assert (page.limit_reason, page.next_cursor) == (None, None)


# --- where a match is -----------------------------------------------------


async def test_the_same_name_on_many_targets_is_told_apart_by_id() -> None:
    est = _Estate()
    nodes = {}
    for name in ("vc-a", "vc-b", "vc-c"):
        target = est.target(name)
        cluster = est.node("cluster", kind="cluster", target=target, scope=f"target:{target}")
        nodes[name] = est.node("web-01", target=target, scope=f"target:{target}")
        est.edge(nodes[name], "belongs-to", cluster)
    await _allow_same_names()
    await _save(est)

    page = await _search(est, "web-01")

    assert {m.group_label: m.id for m in page.matches} == nodes
    assert {m.matched_on for m in page.matches} == {"exact"}
    for name, node_id in nodes.items():
        way = await _branch(est, node_id)
        assert (way.group_label, way.branch[-1].id) == (name, node_id)


async def _allow_same_names() -> None:
    """The unique key after the scope cut-over: a name is unique in its target."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text("DROP INDEX graph_node_tenant_kind_name_idx"))


async def test_a_node_that_cannot_be_nested_is_shown_at_the_top_and_says_why() -> None:
    est = _Estate()
    vc, other = est.target("vc-a"), est.target("vc-b")
    one, two = est.node("c-1", target=vc), est.node("c-2", target=vc)
    abroad = est.node("c-abroad", target=other)
    gone = est.node("c-gone", target=vc, live=False)
    shared, lost, foreign, itself = (
        est.node(f"x-{name}", target=vc) for name in ("shared", "lost", "foreign", "itself")
    )
    for start, end in (
        (shared, one),
        (shared, two),
        (lost, gone),
        (foreign, abroad),
        (itself, itself),
    ):
        est.edge(start, "belongs-to", end)
    await _save(est)

    page = await _search(est, "x-")

    assert {m.name: m.parent_state for m in page.matches} == {
        "x-shared": "many",
        "x-lost": "missing",
        "x-foreign": "one",
        "x-itself": "loop",
    }
    assert all(m.ancestors == [] and m.ancestors_complete for m in page.matches)
    assert [step.name for step in (await _branch(est, foreign)).branch] == ["x-foreign"]


@pytest.mark.parametrize("extra", [0, 1])
async def test_a_very_deep_branch_is_cut_at_the_top_and_says_so(extra: int) -> None:
    est = _Estate()
    vc = est.target("vc-a")
    chain = [est.node(f"n-{n:03}", target=vc) for n in range(MAX_BRANCH + 1 + extra)]
    for inner, outer in zip(chain[1:], chain, strict=False):
        est.edge(inner, "belongs-to", outer)
    await _save(est)

    (match,) = (await _search(est, f"n-{MAX_BRANCH + extra:03}")).matches
    way = await _branch(est, chain[-1])

    assert [up.id for up in match.ancestors] == chain[extra:-1]
    assert [step.id for step in way.branch] == chain[extra:]
    assert match.ancestors_complete is way.branch_complete is (extra == 0)


# --- pages ----------------------------------------------------------------


async def test_pages_give_every_match_once_while_nodes_come_and_go() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    ids = {f"app-{n:02}": est.node(f"app-{n:02}", target=vc) for n in range(11)}
    est.node("app", target=vc)
    await _save(est)

    first = await _search(est, "app", limit=5)
    assert (first.returned_count, first.total_count) == (5, 12)
    assert (first.complete, first.limit_reason) == (False, "page_limit")
    # The last match of the page leaves the live graph before the next call.
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(GraphNode).where(GraphNode.id == ids["app-03"]).values(last_seen=None)
        )
    second = await _search(est, "app", limit=5, cursor=first.next_cursor)
    last = await _search(est, "app", limit=5, cursor=second.next_cursor)

    assert _names(first) + _names(second) + _names(last) == ["app", *ids]
    assert (last.complete, last.next_cursor, last.total_count) == (True, None, 11)


async def test_a_page_that_ends_at_the_last_match_is_complete() -> None:
    est = _Estate()
    est.node("app-1", source="curated")
    est.node("app-2", source="curated")
    await _save(est)
    page = await _search(est, "app", limit=2)
    assert (page.returned_count, page.complete, page.next_cursor) == (2, True, None)


async def test_a_cursor_that_is_no_match_is_refused() -> None:
    est, other = _Estate(), _Estate()
    est.node("app-1", source="curated")
    no_match = est.node("db-1", source="curated")
    foreign = other.node("app-1", source="curated")
    await _save(est, other)
    for cursor in (no_match, foreign, uuid.uuid4()):
        with pytest.raises(InvalidSearchCursorError):
            await _search(est, "app", cursor=cursor)


# --- who sees what --------------------------------------------------------


async def test_a_second_tenant_is_never_found_or_opened() -> None:
    est, other = _Estate(), _Estate()
    mine = est.node("web-01", target=est.target("site"))
    site = other.target("only-theirs")
    theirs = other.node("web-01", target=site)
    rack = other.node("rack-theirs", kind="rack", target=site)
    # Rows that must not exist: an edge and a target id that cross the tenants.
    est.edge(mine, "belongs-to", rack)
    stray = est.node("web-02", target=site)
    await _save(other, est)
    await _identify(other, theirs, "ip", "192.0.2.9")

    page = await _search(est, "web")

    assert {m.id: m.group_label for m in page.matches} == {mine: "site", stray: "Unassigned"}
    assert page.total_count == 2
    assert all(m.ancestors == [] for m in page.matches)
    assert "theirs" not in page.model_dump_json()
    for query in ("192.0.2.9", "192.0.2", str(theirs), "rack"):
        assert (await _search(est, query)).total_count == 0
    with pytest.raises(NodeNotVisibleError):
        await _branch(est, theirs)
    assert "theirs" not in (await _branch(est, mine)).model_dump_json()


async def _scope(estate: _Estate, entries: list[dict[str, Any]]) -> Operator:
    """A service login of *estate* with a read scope."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=estate.tenant_id,
                principal_sub=_SUB,
                entries=entries,
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )
    return _operator(estate.tenant_id, PrincipalKind.SERVICE)


async def _scoped_estate() -> tuple[_Estate, dict[str, uuid.UUID]]:
    est = _Estate()
    allowed, hidden = est.target("allowed-1"), est.target("hidden-1")
    ids = {
        "app-a": est.node("app-a", target=allowed),
        "app-h": est.node("app-h", target=hidden),
        "app-loose": est.node("app-loose", source="curated"),
    }
    await _save(est)
    return est, ids


@pytest.mark.parametrize(
    ("entries", "seen"),
    [
        ([{"target_name_pattern": "allowed-*"}], {"app-a"}),
        ([{"target_name_pattern": "allowed-*"}, {"no_target": True}], {"app-a", "app-loose"}),
        ([{"no_target": True}], {"app-loose"}),
        ([{"target_name_pattern": "other-*"}], set()),
    ],
)
async def test_a_read_scope_hides_the_other_nodes(
    entries: list[dict[str, Any]], seen: set[str]
) -> None:
    est, ids = await _scoped_estate()
    operator = await _scope(est, entries)

    page = await search_topology(operator, "app")

    assert (set(_names(page)), page.total_count) == (seen, len(seen))
    for name, node_id in ids.items():
        if name in seen:
            assert (await read_branch(operator, node_id)).branch[-1].name == name
            continue
        with pytest.raises(NodeNotVisibleError):
            await read_branch(operator, node_id)
        # A cursor must not tell that a hidden node exists.
        with pytest.raises(InvalidSearchCursorError):
            await search_topology(operator, "app", cursor=node_id)
    # A scope binds a service login only, also when a person has the same name.
    assert (await _search(est, "app")).total_count == 3


async def test_a_service_login_without_a_scope_sees_all() -> None:
    est, _ids = await _scoped_estate()
    operator = _operator(est.tenant_id, PrincipalKind.SERVICE)
    assert (await search_topology(operator, "app")).total_count == 3


async def test_a_read_scope_meho_cannot_read_gives_no_answer() -> None:
    est, _ids = await _scoped_estate()
    with pytest.raises(ValidationError):
        await search_topology(await _scope(est, [{"made_up": True}]), "app")


async def test_a_view_with_a_connector_list_hides_targets_and_unassigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "allowed-1" else None

    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    est, _ids = await _scoped_estate()
    with connector_limit(frozenset({"allowed-1.0"})):
        assert _names(await _search(est, "app")) == ["app-a"]


async def test_a_view_that_sees_nothing_finds_nothing_and_no_view_is_an_error() -> None:
    est, _ids = await _scoped_estate()
    with bound_target_view(TargetView("caller", sees_nothing=True)):
        assert (await _search(est, "app")).total_count == 0
    with bound_target_view(None), pytest.raises(NoTargetViewError):  # type: ignore[arg-type]
        await _search(est, "app")


# --- what leaves MEHO, and errors -----------------------------------------


async def test_a_stored_secret_is_not_in_an_answer_and_cannot_be_searched_for() -> None:
    est = _Estate()
    vc = est.target("vc-a")
    est.targets[0].secret_ref = _SECRET
    est.targets[0].extras = {"password": _SECRET}
    rack = est.node("rack-1", kind="rack", target=vc)
    vm = est.node("app-1", target=vc)
    est.edge(vm, "belongs-to", rack, properties={"token": _SECRET})
    for node in est.nodes:
        node.properties = {"password": _SECRET, "nested": {"key": [_SECRET]}}
    await _save(est)

    answers = [
        (await _search(est, "app")).model_dump_json(),
        (await _branch(est, vm)).model_dump_json(),
    ]

    assert all(_SECRET not in answer for answer in answers)
    assert "vc-a.example.com" not in "".join(answers)
    assert (await _search(est, _SECRET)).total_count == 0
    assert (await _search(est, _SECRET[:8])).total_count == 0
    assert set(SearchMatch.model_fields) == {
        "id",
        "kind",
        "name",
        "matched_on",
        "group",
        "group_label",
        "parent_state",
        "ancestors",
        "ancestors_complete",
    }


@pytest.mark.parametrize("table", ["targets", "graph_node", "graph_node_identity", "graph_edge"])
async def test_a_failed_read_raises_and_gives_no_answer(table: str) -> None:
    est, ids = await _scoped_estate()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))
    with pytest.raises(OperationalError):
        await _search(est, "app")
    if table != "graph_node_identity":  # a branch does not read it
        with pytest.raises(OperationalError):
            await _branch(est, ids["app-a"])
