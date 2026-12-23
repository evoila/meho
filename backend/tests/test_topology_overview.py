# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What the estate overview counts, for whom, and how it is cut into pages.

The route is tested in ``test_ui_topology_overview.py``, the 10,000-node
estate on PostgreSQL in ``integration/test_topology_overview_pg.py``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ServicePrincipalReadScope
from meho_backplane.operations import _target_connector_limit
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import (
    WHOLE_TENANT,
    NoTargetViewError,
    TargetView,
    bound_target_view,
)
from meho_backplane.topology import overview as overview_module
from meho_backplane.topology.overview import (
    GROUPS_CURSOR_PATTERN,
    LINKS_CURSOR_PATTERN,
    OverviewGroup,
    OverviewLink,
    TopologyOverview,
    read_topology_overview,
)
from tests import test_topology_grouping as grouping_tests
from tests.test_topology_grouping import _Estate, _load, _save

_settings_env = grouping_tests._settings_env

_SUB = "made-up-login"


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


async def _read(estate: _Estate, **cursors: str | None) -> TopologyOverview:
    return await read_topology_overview(_operator(estate.tenant_id), **cursors)


async def _read_as_service(
    estate: _Estate, entries: list[dict[str, Any]] | None
) -> TopologyOverview:
    if entries is not None:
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
    return await read_topology_overview(_operator(estate.tenant_id, PrincipalKind.SERVICE))


def _group(overview: TopologyOverview, name: str) -> OverviewGroup:
    (found,) = [group for group in overview.groups.items if group.name == name]
    return found


def _names(overview: TopologyOverview) -> set[str]:
    return {group.name for group in overview.groups.items}


def _counts(overview: TopologyOverview) -> tuple[int, int, int]:
    return overview.totals.targets, overview.totals.nodes, overview.totals.assets


def _relations(link: OverviewLink) -> list[tuple[str, int, int]]:
    return [(r.relation_class, r.a_to_b, r.b_to_a) for r in link.relations]


async def test_an_empty_tenant_has_true_zero_counts() -> None:
    estate = _Estate()
    await _save(estate)
    overview = await _read(estate)
    assert _counts(overview) == (0, 0, 0)
    for page in (overview.groups, overview.links):
        assert page.items == []
        assert (page.complete, page.limit_reason, page.next_cursor) == (True, None, None)
        assert (page.total_count, page.returned_count) == (0, 0)
        assert page.as_of == overview.as_of


async def test_more_than_500_nodes_are_all_counted_and_no_target_is_dropped() -> None:
    estate = _Estate()
    for n in range(40):
        target = estate.target(f"site-{n:02}")
        for i in range(17):
            estate.node(f"vm-{n}-{i}", target=target)
    estate.target("no-nodes-yet")
    await _save(estate)

    overview = await _read(estate)

    assert _counts(overview) == (41, 680, 680)
    assert overview.groups.total_count == overview.groups.returned_count == 41
    assert _group(overview, "no-nodes-yet").node_count == 0
    assert {g.node_count for g in overview.groups.items if g.name != "no-nodes-yet"} == {17}


async def test_groups_follow_the_shared_grouping_rules() -> None:
    estate, other = _Estate(), _Estate()
    one, two = estate.target("one"), estate.target("two")
    gone, empty = estate.target("gone", deleted=True), estate.target("gone", deleted=True)
    foreign = other.target("foreign")
    a = estate.node("app", target=one, scope=f"target:{one}")
    a_again = estate.node("app-copy", target=one)
    b = estate.node("app", target=two, scope=f"target:{two}", kind="host")
    estate.edge(a, "same-as", b)
    estate.edge(a_again, "same-as", a)
    estate.node("left-behind", target=gone)
    estate.node("by-hand", source="curated")
    estate.node("points-elsewhere", target=foreign)
    estate.node("retired", target=one, live=False)
    estate.node("set-aside", target=one, scope=f"legacy:{one}")
    await _save(other, estate)

    overview = await _read(estate)

    shared = await _load(estate.tenant_id)
    assert {
        (None if g.id == "unassigned" else g.id): (g.name, g.node_count, g.asset_count)
        for g in overview.groups.items
    } == {g.target_id: (g.label, len(g.node_ids), g.asset_count) for g in shared.groups}
    assert _counts(overview) == (2, len(shared.nodes), shared.asset_count) == (2, 6, 4)
    assert empty not in {g.id for g in overview.groups.items}
    assert {g.id for g in overview.groups.items if g.removed} == {gone}
    assert overview.groups.items[-1].id == "unassigned"


async def test_all_edges_between_two_targets_are_one_link() -> None:
    estate = _Estate()
    a, b = sorted(estate.target(name) for name in ("one", "two"))
    a1, a2 = estate.node("a1", target=a), estate.node("a2", target=a)
    b1, b2 = estate.node("b1", target=b), estate.node("b2", target=b)
    loose = estate.node("loose", source="curated")
    estate.edge(a1, "runs-on", b1)
    estate.edge(a2, "runs-on", b1)
    estate.edge(b2, "runs-on", a1)
    estate.edge(a1, "authenticates-via", b1)
    estate.edge(b2, "made-up-kind", a2)
    estate.edge(a1, "same-as", b2)
    estate.edge(b2, "same-as", a1)
    estate.edge(loose, "depends-on", a1)
    # None of these is a link between two targets.
    estate.edge(a1, "runs-on", a2)
    estate.edge(a1, "belongs-to", a1)
    estate.edge(a2, "belongs-to", b2, live=False)
    estate.edge(a2, "mounts", b2, properties={"superseded_by": str(uuid.uuid4())})
    estate.edge(a2, "belongs-to", estate.node("retired", target=b, live=False))
    await _save(estate)

    links = (await _read(estate)).links

    assert [(link.a, link.b) for link in links.items] == [(a, b), (a, "unassigned")]
    between, to_loose = links.items
    assert (between.link_count, between.same_asset_count) == (6, 1)
    assert _relations(between) == [("placement", 2, 1), ("dependency", 1, 0), ("unknown", 0, 1)]
    assert _relations(to_loose) == [("unknown", 0, 1)]
    assert (links.total_count, links.complete) == (2, True)


async def test_edges_of_the_stitcher_need_the_estate_graph_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    estate = _Estate()
    a, b = estate.target("one"), estate.target("two")
    estate.edge(
        estate.node("x", target=a),
        "same-as",
        estate.node("y", target=b),
        discovered_by="stitcher",
    )
    await _save(estate)
    on = await _read(estate)
    assert (on.links.total_count, on.totals.assets) == (1, 1)

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    off = await _read(estate)
    assert (off.links.total_count, off.totals.assets) == (0, 2)


async def test_a_second_tenant_is_in_no_number() -> None:
    estate, other = _Estate(), _Estate()
    mine = estate.node("web-01", target=estate.target("site"))
    theirs = other.node("web-01", target=other.target("site"))
    far = other.node("far", target=other.target("only-theirs"))
    other.edge(theirs, "runs-on", far)
    # Rows that must not exist: edges that cross the tenants, on either side.
    estate.edge(mine, "runs-on", theirs)
    other.edge(theirs, "same-as", mine)
    await _save(other, estate)

    first, second = await _read(estate), await _read(other)

    assert (_counts(first), first.links.total_count) == ((1, 1, 1), 0)
    assert (_counts(second), second.links.total_count) == ((2, 2, 2), 1)
    assert not {g.id for g in first.groups.items} & {g.id for g in second.groups.items}
    assert "only-theirs" not in first.model_dump_json()


def _scoped_estate() -> tuple[_Estate, uuid.UUID, uuid.UUID]:
    estate = _Estate()
    allowed, hidden = estate.target("allowed-1"), estate.target("hidden-1")
    a = estate.node("a", target=allowed)
    h = estate.node("h", target=hidden)
    loose = estate.node("loose", source="curated")
    estate.edge(a, "runs-on", h)
    estate.edge(a, "same-as", h)
    estate.edge(a, "depends-on", loose)
    return estate, allowed, hidden


@pytest.mark.parametrize("shape", ["id", "name", "with_no_target"])
async def test_a_read_scope_hides_the_other_targets(shape: str) -> None:
    estate, allowed, hidden = _scoped_estate()
    await _save(estate)
    entries: list[dict[str, Any]] = [
        {"target_id": str(allowed)} if shape == "id" else {"target_name_pattern": "allowed-*"}
    ]
    if shape == "with_no_target":
        entries.append({"no_target": True})

    overview = await _read_as_service(estate, entries)

    text_answer = overview.model_dump_json()
    assert str(hidden) not in text_answer
    assert "hidden" not in text_answer
    if shape == "with_no_target":
        assert _names(overview) == {"allowed-1", "Unassigned"}
        assert _counts(overview) == (1, 2, 2)
        assert [(link.a, link.b) for link in overview.links.items] == [(allowed, "unassigned")]
    else:
        assert _names(overview) == {"allowed-1"}
        assert _counts(overview) == (1, 1, 1)
        assert overview.links.total_count == 0


async def test_a_read_scope_that_covers_nothing_gives_nothing() -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    overview = await _read_as_service(estate, [{"target_name_pattern": "other-*"}])
    assert _counts(overview) == (0, 0, 0)
    assert overview.groups.items == overview.links.items == []


async def test_a_service_login_without_a_scope_and_a_person_see_all() -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    assert _counts(await _read_as_service(estate, None)) == (2, 3, 2)
    # A scope row binds a service login only, also when a person has the same name.
    await _read_as_service(estate, [{"no_target": True}])
    assert _counts(await _read(estate)) == (2, 3, 2)


async def test_a_read_scope_meho_cannot_read_gives_no_answer() -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    with pytest.raises(ValidationError):
        await _read_as_service(estate, [{"made_up": True}])


async def test_a_view_with_a_connector_list_hides_targets_and_unassigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "allowed-1" else None

    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    with connector_limit(frozenset({"allowed-1.0"})):
        overview = await _read(estate)
    assert _names(overview) == {"allowed-1"}
    assert (_counts(overview), overview.links.total_count) == ((1, 1, 1), 0)


async def test_a_view_that_sees_nothing_gives_nothing() -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    with bound_target_view(TargetView("caller", sees_nothing=True)):
        assert _counts(await _read(estate)) == (0, 0, 0)


async def test_without_a_view_nothing_is_read() -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    with bound_target_view(None), pytest.raises(NoTargetViewError):  # type: ignore[arg-type]
        await _read(estate)


async def test_pages_give_every_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(overview_module, "MAX_GROUPS", 3)
    monkeypatch.setattr(overview_module, "MAX_LINKS", 4)
    estate = _Estate()
    nodes = [estate.node(f"n{i}", target=estate.target(f"t{i}")) for i in range(5)]
    nodes.append(estate.node("loose", source="curated"))
    for i, start in enumerate(nodes):
        for end in nodes[i + 1 :]:
            estate.edge(start, "runs-on", end)
    await _save(estate)
    everything = {"groups": 6, "links": 15}
    limits = {"groups": 3, "links": 4}
    patterns = {"groups": GROUPS_CURSOR_PATTERN, "links": LINKS_CURSOR_PATTERN}

    for name, total in everything.items():
        seen: list[str] = []
        cursor: str | None = None
        while True:
            overview = await _read(estate, **{f"{name}_cursor": cursor})
            page = getattr(overview, name)
            assert _counts(overview) == (5, 6, 6)  # the totals never depend on the page
            assert (page.total_count, page.returned_count) == (total, len(page.items))
            assert len(page.items) <= limits[name]
            seen += [item.model_dump_json() for item in page.items]
            cursor = page.next_cursor
            assert page.complete is (cursor is None)
            assert page.limit_reason == (None if cursor is None else "page_limit")
            if cursor is None:
                break
            assert re.search(patterns[name], cursor)
        assert len(seen) == len(set(seen)) == total


async def test_a_full_last_page_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(overview_module, "MAX_GROUPS", 2)
    estate = _Estate()
    estate.target("one")
    estate.target("two")
    await _save(estate)
    groups = (await _read(estate)).groups
    assert (groups.returned_count, groups.complete, groups.next_cursor) == (2, True, None)
    past = (await _read(estate, groups_cursor="f" * 8 + "-ffff-ffff-ffff-" + "f" * 12)).groups
    assert (past.items, past.total_count, past.complete) == ([], 2, True)


@pytest.mark.parametrize("table", ["targets", "graph_node", "graph_edge"])
async def test_a_failed_read_raises_and_gives_no_counts(table: str) -> None:
    estate, _allowed, _hidden = _scoped_estate()
    await _save(estate)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))
    with pytest.raises(OperationalError):
        await _read(estate)
