# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The whole estate at a glance: exact totals per target, and the links between targets.

The topology map draws at most 500 nodes. :func:`read_topology_overview`
counts all of them. Its rules are those of
:mod:`~meho_backplane.topology.grouping`: what is live, which group a node is
in, and which nodes are one asset. The database does the counting, so MEHO
does not load the graph.

**Who sees what.** Only targets the caller may see are counted: the bound
view of the targets (:mod:`~meho_backplane.targets.caller_view`) and the read
scope of a service login both apply. A hidden target is in no number, no
group and no link, and the answer does not say that it exists. Nodes without
a target (group *Unassigned*) are left out when the view hides targets, or
when the read scope has no "no target" entry.

**Groups.** Every target has a group, also one without nodes. A deleted
target has one while it still has live nodes. An asset that two targets
report counts in both groups, so the group counts can add up to more than
the total.

**Links.** All edges between the same two groups are one link, whichever way
they point.

**Pages.** Both lists are bounded and say so in the same way
(:class:`Page`). They are sorted by id, not by name or size, so a rename or
a new count between two calls neither skips nor repeats a row.

A failed read raises. It never gives zero counts or a shorter list.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.operations.service_read_scopes import targets_in_read_scope
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows
from meho_backplane.topology.evidence import RELATION_CLASSES, RelationClass, relation_class_for
from meho_backplane.topology.grouping import (
    SAME_AS,
    UNASSIGNED_LABEL,
    GroupedEdge,
    assets_by_node,
    is_replaced,
    live_edge_conditions,
    live_node_conditions,
)

__all__ = [
    "GROUPS_CURSOR_PATTERN",
    "LINKS_CURSOR_PATTERN",
    "MAX_GROUPS",
    "MAX_LINKS",
    "UNASSIGNED",
    "TopologyOverview",
    "read_topology_overview",
]

#: Id of the group for nodes without a target. Sorts after every UUID.
UNASSIGNED: Final = "unassigned"

#: Most rows of each list in one answer.
MAX_GROUPS: Final[int] = 500
MAX_LINKS: Final[int] = 500

_UUID: Final = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
#: A cursor is the key of the last row of the page before.
GROUPS_CURSOR_PATTERN: Final[str] = f"^{_UUID}$"
LINKS_CURSOR_PATTERN: Final[str] = f"^{_UUID}[.]({_UUID}|{UNASSIGNED})$"

#: All statements of one answer see the same graph. Must be the first
#: statement of the transaction. SQLite (the unit tests) has one writer.
_ONE_SNAPSHOT_SQL: Final = sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

GroupId = uuid.UUID | Literal["unassigned"]


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True)


class Page(_Answer):
    """How complete a list is. The same fields for every bounded list."""

    as_of: datetime = Field(description="When MEHO read the graph for this page.")
    complete: bool = Field(description="False when more rows follow this page.")
    limit_reason: Literal["page_limit"] | None = Field(
        description="Why rows are missing after this page; null when complete."
    )
    total_count: int = Field(description="Rows on all pages together. Exact.")
    returned_count: int
    next_cursor: str | None = Field(
        description="Send it back unchanged to get the next page; null when complete."
    )


class OverviewTotals(_Answer):
    """Exact counts of everything the caller may see, on whatever page."""

    targets: int = Field(description="Targets, without deleted ones.")
    nodes: int
    assets: int = Field(description="Nodes, with those joined by `same-as` counted once.")


class OverviewGroup(_Answer):
    """One target, or the nodes without a target."""

    id: GroupId
    name: str
    product: str | None = Field(description="Product of the target; null without a target.")
    removed: bool = Field(description="The target was deleted, but its nodes are still there.")
    node_count: int
    asset_count: int


class OverviewGroups(Page):
    """One page of the groups, sorted by id."""

    items: list[OverviewGroup]


class LinkRelation(_Answer):
    """The edges of one relation class in a link, by direction."""

    relation_class: RelationClass
    a_to_b: int
    b_to_a: int


class OverviewLink(_Answer):
    """Everything that joins two groups. Two groups have at most one link."""

    a: GroupId
    b: GroupId
    link_count: int = Field(description="All edges between the two groups.")
    same_asset_count: int = Field(
        description="Node pairs that are one asset (`same-as`); a pair stated both ways is one."
    )
    relations: list[LinkRelation] = Field(description="The other edges.")


class OverviewLinks(Page):
    """One page of the links, sorted by the ids of the two groups."""

    items: list[OverviewLink]


class TopologyOverview(_Answer):
    """The answer of ``GET /ui/topology/api/overview``."""

    as_of: datetime
    totals: OverviewTotals
    groups: OverviewGroups
    links: OverviewLinks


class _TargetRow(Protocol):
    id: uuid.UUID
    name: str
    product: str
    deleted_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Visible:
    """The targets the caller may see, and which group a node is in."""

    targets: Mapping[uuid.UUID, _TargetRow]
    hidden: frozenset[uuid.UUID]
    unassigned: bool

    def group(self, target_id: uuid.UUID | None) -> str | None:
        """Group of a node with this ``target_id``; ``None`` when it is hidden."""
        if target_id in self.targets:
            return str(target_id)
        if target_id in self.hidden or not self.unassigned:
            return None
        return UNASSIGNED  # no target, or one of another tenant


@dataclass(slots=True)
class _Link:
    same_asset: set[frozenset[uuid.UUID]] = field(default_factory=set)
    edges: Counter[tuple[RelationClass, bool]] = field(default_factory=Counter)


async def read_topology_overview(
    operator: Operator, *, groups_cursor: str | None = None, links_cursor: str | None = None
) -> TopologyOverview:
    """Count the tenant's estate as far as *operator* may see it.

    Raises :class:`~meho_backplane.targets.caller_view.NoTargetViewError`
    when no view of the targets is bound.
    """
    limited = view_hides_rows()
    as_of = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(_ONE_SNAPSHOT_SQL)
        targets = await _load_targets(session, operator.tenant_id, whole_rows=limited)
        per_target = await _count_nodes(session, operator.tenant_id)
        edges = await _load_linking_edges(session, operator.tenant_id)
    visible = await _visible(operator, targets, limited=limited)

    nodes: Counter[str] = Counter()
    for target_id, count in per_target:
        if (group := visible.group(target_id)) is not None:
            nodes[group] += count
    seen = [
        (edge, a, b)
        for edge, from_target, to_target in edges
        if (a := visible.group(from_target)) is not None
        and (b := visible.group(to_target)) is not None
    ]
    repeats, repeats_in = _count_repeats(seen)
    groups = [
        OverviewGroup(
            id=target_id,
            name=target.name,
            product=target.product,
            removed=target.deleted_at is not None,
            node_count=nodes[str(target_id)],
            asset_count=nodes[str(target_id)] - repeats_in[str(target_id)],
        )
        for target_id, target in visible.targets.items()
        if target.deleted_at is None or nodes[str(target_id)]
    ]
    if nodes[UNASSIGNED]:
        groups.append(
            OverviewGroup(
                id=UNASSIGNED,
                name=UNASSIGNED_LABEL,
                product=None,
                removed=False,
                node_count=nodes[UNASSIGNED],
                asset_count=nodes[UNASSIGNED] - repeats_in[UNASSIGNED],
            )
        )
    group_rows, group_page = _page({str(g.id): g for g in groups}, groups_cursor, MAX_GROUPS, as_of)
    link_rows, link_page = _page(_links(seen), links_cursor, MAX_LINKS, as_of)
    return TopologyOverview(
        as_of=as_of,
        totals=OverviewTotals(
            targets=sum(target.deleted_at is None for target in visible.targets.values()),
            nodes=nodes.total(),
            assets=nodes.total() - repeats,
        ),
        groups=OverviewGroups(items=group_rows, **group_page),
        links=OverviewLinks(items=link_rows, **link_page),
    )


async def _load_targets(
    session: AsyncSession, tenant_id: uuid.UUID, *, whole_rows: bool
) -> Sequence[Any]:
    """Every target of the tenant, deleted ones too.

    A view that hides targets needs the whole row to find the connector.
    """
    if whole_rows:
        whole = await session.scalars(sa.select(Target).where(Target.tenant_id == tenant_id))
        return whole.all()
    rows = await session.execute(
        sa.select(Target.id, Target.name, Target.product, Target.deleted_at).where(
            Target.tenant_id == tenant_id
        )
    )
    return rows.all()


async def _visible(operator: Operator, targets: Sequence[Any], *, limited: bool) -> _Visible:
    in_view = await rows_in_view(targets)
    kept, without_target, _ = await targets_in_read_scope(operator, in_view)
    shown = {row.id: row for row in kept}
    return _Visible(
        targets=shown,
        hidden=frozenset(row.id for row in targets if row.id not in shown),
        unassigned=without_target and not limited,
    )


async def _count_nodes(
    session: AsyncSession, tenant_id: uuid.UUID
) -> list[tuple[uuid.UUID | None, int]]:
    """Live nodes per ``target_id``."""
    rows = await session.execute(
        sa.select(GraphNode.target_id, sa.func.count())
        .where(*live_node_conditions(tenant_id))
        .group_by(GraphNode.target_id)
    )
    return [(target_id, count) for target_id, count in rows]


async def _load_linking_edges(
    session: AsyncSession, tenant_id: uuid.UUID
) -> list[tuple[GroupedEdge, uuid.UUID | None, uuid.UUID | None]]:
    """The live edges that join two targets or two nodes of one asset, with both targets."""
    start, end = aliased(GraphNode), aliased(GraphNode)
    rows = await session.execute(
        sa.select(
            GraphEdge.id,
            GraphEdge.from_node_id,
            GraphEdge.to_node_id,
            GraphEdge.kind,
            GraphEdge.properties,
            start.target_id,
            end.target_id,
        )
        .join(start, start.id == GraphEdge.from_node_id)
        .join(end, end.id == GraphEdge.to_node_id)
        .where(
            *live_edge_conditions(tenant_id),
            *live_node_conditions(tenant_id, start),
            *live_node_conditions(tenant_id, end),
            sa.or_(
                GraphEdge.kind == SAME_AS,
                start.target_id.is_distinct_from(end.target_id),
            ),
        )
    )
    return [
        (
            GroupedEdge(edge_id, from_id, to_id, kind, relation_class_for(kind) or "unknown"),
            from_target,
            to_target,
        )
        for edge_id, from_id, to_id, kind, properties, from_target, to_target in rows
        if not is_replaced(properties)
    ]


def _count_repeats(
    edges: Iterable[tuple[GroupedEdge, str, str]],
) -> tuple[int, Counter[str]]:
    """How many nodes repeat an asset that is already counted: in all, and per group."""
    same = [(edge, a, b) for edge, a, b in edges if edge.kind == SAME_AS]
    group_of: dict[uuid.UUID, str] = {}
    for edge, a, b in same:
        group_of[edge.from_node_id] = a
        group_of[edge.to_node_id] = b
    asset_of = assets_by_node(group_of, [edge for edge, _a, _b in same])
    assets_in: dict[str, set[uuid.UUID]] = defaultdict(set)
    for node_id, group in group_of.items():
        assets_in[group].add(asset_of[node_id])
    repeats = Counter(group_of.values())
    for group, assets in assets_in.items():
        repeats[group] -= len(assets)
    return len(group_of) - len(set(asset_of.values())), repeats


def _links(edges: Iterable[tuple[GroupedEdge, str, str]]) -> dict[str, OverviewLink]:
    """One link per pair of groups, by its key."""
    found: dict[tuple[str, str], _Link] = defaultdict(_Link)
    for edge, start, end in edges:
        if start == end:
            continue
        link = found[min(start, end), max(start, end)]
        if edge.kind == SAME_AS:
            link.same_asset.add(frozenset((edge.from_node_id, edge.to_node_id)))
        else:
            link.edges[edge.relation_class, start < end] += 1
    return {
        f"{a}.{b}": OverviewLink(
            a=_group_id(a),
            b=_group_id(b),
            link_count=len(link.same_asset) + link.edges.total(),
            same_asset_count=len(link.same_asset),
            relations=[
                LinkRelation(
                    relation_class=relation,
                    a_to_b=link.edges[relation, True],
                    b_to_a=link.edges[relation, False],
                )
                for relation in RELATION_CLASSES
                if link.edges[relation, True] or link.edges[relation, False]
            ],
        )
        for (a, b), link in found.items()
    }


def _group_id(key: str) -> GroupId:
    return UNASSIGNED if key == UNASSIGNED else uuid.UUID(key)


def _page[T](
    rows: Mapping[str, T], cursor: str | None, limit: int, as_of: datetime
) -> tuple[list[T], dict[str, Any]]:
    """The rows after *cursor* in key order, at most *limit*, and the :class:`Page` fields."""
    keys = sorted(key for key in rows if cursor is None or key > cursor)
    shown = keys[:limit]
    more = len(keys) > limit
    return [rows[key] for key in shown], {
        "as_of": as_of,
        "complete": not more,
        "limit_reason": "page_limit" if more else None,
        "total_count": len(rows),
        "returned_count": len(shown),
        "next_cursor": shown[-1] if more else None,
    }
