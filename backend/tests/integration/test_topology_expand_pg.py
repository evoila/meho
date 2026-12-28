# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Opening the topology tree on PostgreSQL, over two tenants of 10,000 nodes.

SQLite has one writer and another planner. So this module checks on
PostgreSQL that a page is right and in id order, that all reads of a page see
one snapshot, and that the page's edges come from the edge indexes. It checks
the links behind one line of the map (``link_evidence.py``) the same way. The
second tenant has the same names in the same tables.

Measured on PostgreSQL 16 with this data: a page takes 55 to 105 ms, about 30
to 65 ms of it in the database. Reading and grouping the whole graph takes 500
ms. A partial index on the live nodes of a target did not make pages clearly
faster, so there is none.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event, text, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import GraphNode
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology import expand
from meho_backplane.topology.expand import TopologyExpansion, read_expansion
from meho_backplane.topology.grouping import load_topology_grouping, load_tree_part
from meho_backplane.topology.link_evidence import LinksNotFoundError, read_links_between
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_DB_TIME_LIMIT_MS = 500.0


@pytest.fixture
async def estate(pg_engine: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[fixture.Estate]:
    """Only one test may use it: the change of the unique index is one-way."""
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    first = fixture.build_estate(_TENANT_A)
    async with get_sessionmaker()() as session, session.begin():
        await fixture.use_scoped_identity(session)
        await fixture.seed_estate(session, first)
        await fixture.seed_estate(session, fixture.build_estate(_TENANT_B))
        await session.execute(text("ANALYZE"))
    yield first
    get_settings.cache_clear()


@pytest.fixture
def statements(estate: fixture.Estate) -> Iterator[list[tuple[str, Any]]]:
    """Every read that the engine runs, with its parameters."""
    seen: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, sql: str, params: Any, *_rest: Any) -> None:
        if sql.startswith(("SELECT", "WITH")):
            seen.append((sql, params))

    engine = get_engine().sync_engine
    event.listen(engine, "after_cursor_execute", _record)
    yield seen
    event.remove(engine, "after_cursor_execute", _record)


def _scans(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every step of *plan* that reads a table or an index."""
    if "Scan" in plan["Node Type"]:
        yield plan
    for child in plan.get("Plans", []):
        yield from _scans(child)


@pytest.fixture(autouse=True)
def _console_view() -> Iterator[None]:
    """A signed-in console page sees the whole tenant."""
    with bound_target_view(WHOLE_TENANT):
        yield


def _operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="made-up-login",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


async def _walk(**opened: Any) -> list[TopologyExpansion]:
    op = _operator(_TENANT_A)
    pages = [await read_expansion(op, limit=250, **opened)]
    while cursor := pages[-1].next_cursor:
        pages.append(await read_expansion(op, limit=250, cursor=cursor, **opened))
    return pages


async def test_pages_of_a_10k_estate(
    estate: fixture.Estate,
    statements: list[tuple[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = estate.targets[0]["id"]

    # The pages of one group hold what the grouping rules say, in id order.
    pages = await _walk(group=target)
    async with get_sessionmaker()() as session:
        grouping = await load_topology_grouping(session, _TENANT_A)
    top = {
        node.id
        for node in grouping.nodes.values()
        if node.target_id == target
        and (node.parent_id is None or grouping.nodes[node.parent_id].target_id != target)
    }
    listed = [node.id for page in pages for node in page.nodes]
    assert len(pages) > 1
    assert listed == sorted(top)
    assert pages[-1].complete
    assert {page.total_count for page in pages} == {len(top)}
    # Nesting is left out of the edges; every other edge of a page is there.
    nested = {(n.id, n.parent_id) for n in grouping.nodes.values() if n.parent_id}
    assert {edge.id for page in pages for edge in page.edges} == {
        edge.id
        for edge in grouping.edges
        if (edge.from_node_id in top or edge.to_node_id in top)
        and not (
            edge.relation_class == "containment" and (edge.from_node_id, edge.to_node_id) in nested
        )
    }

    # Opening one node reads its edges by index, never the whole edge table.
    host = next(n["id"] for n in estate.nodes if n["name"] == "host-01-0")
    cluster = grouping.nodes[host].parent_id
    op = _operator(_TENANT_A)
    statements.clear()
    whole = await read_expansion(op, parent_id=cluster, limit=250)
    assert (whole.complete, whole.total_count) == (True, 23)
    ran = list(statements)
    assert len(ran) == 4

    # The links behind one line of the map come from the edge indexes too.
    pair = [row["id"] for row in estate.targets[:2]]
    places = {node["id"]: node["target_id"] for node in estate.nodes if node["last_seen"]}
    between = {
        edge["id"]
        for edge in estate.edges
        if {places.get(edge["from_node_id"]), places.get(edge["to_node_id"])} == set(pair)
    }
    statements.clear()
    line = await read_links_between(op, pair[0], pair[1])
    assert line.link_count == len(between) > 0
    assert (line.replaced_count, line.unlisted_count) == (0, 0)
    assert {link.id for link in line.links} == between
    assert await read_links_between(op, pair[1], pair[0]) == replace(
        line, group_labels=(line.group_labels or ("", ""))[::-1]
    )
    with pytest.raises(LinksNotFoundError):
        await read_links_between(_operator(_TENANT_B), pair[0], pair[1])
    ran += [one for one in statements if "graph_edge" in one[0]]
    async with get_engine().connect() as conn:
        for sql, params in ran:
            result = await conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            raw = result.scalar_one()
            plan = (raw if isinstance(raw, list) else json.loads(raw))[0]
            assert plan["Execution Time"] < wallclock_limit(_DB_TIME_LIMIT_MS)
            read = {(s.get("Relation Name"), s["Node Type"]) for s in _scans(plan["Plan"])}
            assert ("graph_edge", "Seq Scan") not in read, read

    # A refresh that commits between two reads of one page does not mix in.
    async def _tree_then_refresh(*args: Any, **options: Any) -> Any:
        tree = await load_tree_part(*args, **options)
        async with get_sessionmaker()() as other, other.begin():
            await other.execute(
                update(GraphNode).where(GraphNode.id == host).values(last_seen=None)
            )
        return tree

    monkeypatch.setattr(expand, "load_tree_part", _tree_then_refresh)
    during = await read_expansion(op, parent_id=cluster, limit=250)
    monkeypatch.undo()
    assert during == whole
    after = await read_expansion(op, parent_id=cluster, limit=250)
    assert host not in {node.id for node in after.nodes}
