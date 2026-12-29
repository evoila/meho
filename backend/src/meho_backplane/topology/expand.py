# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Open one group or one node of the topology graph, a page at a time.

:func:`read_expansion` lists what is directly inside a :class:`TreePlace`: the
top of a target's group, or the nodes inside one node. The rules for groups
and parents are in :mod:`~meho_backplane.topology.grouping`. Each live node is
in exactly one place, so a caller that opens everything sees each node once.

**Pages.** The nodes are in the order of their id. An id never changes, so a
node that comes or goes between two pages moves no other node: nothing is
listed twice and nothing that stays is left out. A new node can land before
the point a caller has reached. Then the pages the caller has are no longer
all of it, and the answer says ``complete: false`` with the reason
``changed``. The cursor holds a check value of the pages before it for this.

**Cursor.** It is encrypted and signed with the server's key, and holds for
one tenant and one place. A changed cursor, or one of another tenant or place,
is refused. It is never read as "start again".

**Edges.** Each page has the live edges with an end on that page. When the
other end is not on the page, ``other_nodes`` names it and says where it is in
the tree. ``crosses_boundary`` is true when that end is not inside the opened
place, at any depth. An edge that the tree already shows (a node inside its parent)
is not listed. Edges of nodes deeper inside a listed node are not listed
either: they come when that node is opened.

**Who sees what.** Only groups the caller may see can be opened: the bound
view of the targets (:mod:`~meho_backplane.targets.caller_view`) and the read
scope of a service login both apply. A hidden target, a hidden *Unassigned*
group, or a node inside either answers :class:`PlaceNotFoundError`, identical
to a missing or cross-tenant place. Edges whose other end is in a hidden group
are left out before counting and truncation, so hidden groups never appear in
``edges``, ``edges_total_count``, or ``other_nodes``.

**Fields.** The models below are the full list of what leaves MEHO. The
``properties`` of a node or an edge are never read into an answer.

A failed read raises. It never gives an empty or a shorter answer.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from bisect import bisect_right
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.operations.service_read_scopes import targets_in_read_scope
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows
from meho_backplane.topology.evidence import (
    RelationClass,
    relation_class_for,
)
from meho_backplane.topology.grouping import (
    CONTAINMENT_KINDS,
    UNASSIGNED_LABEL,
    GroupedEdge,
    ParentState,
    TreeNode,
    TreePart,
    TreePlace,
    live_edge_conditions,
    live_node_conditions,
    load_tree_part,
    nodes_in_group,
)

__all__ = [
    "DEFAULT_EXPAND_NODES",
    "MAX_EXPAND_EDGES",
    "MAX_EXPAND_NODES",
    "ExpandLimit",
    "ExpandedEdge",
    "ExpandedNode",
    "GroupId",
    "InvalidExpandCursorError",
    "OtherNode",
    "PlaceNotFoundError",
    "TopologyExpansion",
    "VisibleGroups",
    "load_targets",
    "read_expansion",
    "read_one_snapshot",
    "read_visible_groups",
    "visible_node_conditions",
]

DEFAULT_EXPAND_NODES: Final[int] = 150
#: Most nodes on one page, whatever the caller asks for.
MAX_EXPAND_NODES: Final[int] = 250
#: Most edges on one page. One host can have thousands.
MAX_EXPAND_EDGES: Final[int] = 2000

#: The id of a target, or the group of the nodes without one.
GroupId = uuid.UUID | Literal["unassigned"]

#: Why ``complete`` is false:
#:
#: * ``page_limit`` -- there are more nodes; ``next_cursor`` gets them.
#: * ``changed`` -- nodes came or went on the pages before this one. Start
#:   again to get them all.
#: * ``edge_limit`` -- this page or one before it had more than
#:   :data:`MAX_EXPAND_EDGES` edges, and the rest was left out.
ExpandLimit = Literal["page_limit", "changed", "edge_limit"]

#: All statements of one answer see the same graph. Must be the first
#: statement of the transaction. SQLite (the unit tests) has one writer.
_ONE_SNAPSHOT_SQL: Final = sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

#: Says what the encrypted text is for: other tokens use the same key.
_CURSOR_USE: Final[str] = "topology-expand"


class PlaceNotFoundError(LookupError):
    """The group or node is not in the live graph of this tenant."""


class InvalidExpandCursorError(ValueError):
    """The cursor was changed, or belongs to another tenant or place."""


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ExpandedNode(_Answer):
    """One node directly inside the opened place."""

    id: uuid.UUID
    kind: str
    name: str
    parent_state: ParentState = Field(
        description="Why the node is where it is. `many`, `loop` and `missing` "
        "mean that MEHO knows of a parent but cannot nest the node in it."
    )
    child_count: int = Field(description="Nodes directly inside this one. Open it to list them.")


class OtherNode(_Answer):
    """The end of a listed edge that is not on this page."""

    id: uuid.UUID
    kind: str
    name: str
    group: GroupId
    parent_id: uuid.UUID | None = Field(description="The node it is inside; null is the group.")


class ExpandedEdge(_Answer):
    """One live edge with at least one end on this page."""

    id: uuid.UUID
    from_node_id: uuid.UUID
    to_node_id: uuid.UUID
    kind: str
    relation_class: RelationClass
    crosses_boundary: bool = Field(
        description="One end is not inside the opened group or node, at any depth."
    )


class TopologyExpansion(_Answer):
    """One page of what is directly inside a group or a node."""

    group: GroupId
    group_label: str
    parent_id: uuid.UUID | None = Field(description="The opened node; null for a whole group.")
    nodes: list[ExpandedNode]
    returned_count: int = Field(description="Nodes on this page.")
    total_count: int = Field(description="Nodes directly inside the opened place now.")
    complete: bool = Field(
        description="True only when this page and the ones before it hold every node and edge."
    )
    limit_reason: ExpandLimit | None = Field(description="Why `complete` is false.")
    next_cursor: str | None = Field(description="Gets the next page. Null on the last page.")
    edges: list[ExpandedEdge]
    edges_returned_count: int
    edges_total_count: int = Field(description="Edges of this page's nodes, also those left out.")
    edges_complete: bool = Field(description="False when edges of this page were left out.")
    other_nodes: list[OtherNode]


@dataclass(frozen=True, slots=True)
class VisibleGroups:
    """Which groups of the tenant the caller may see."""

    labels: Mapping[uuid.UUID, str]
    allowed: frozenset[uuid.UUID]
    unassigned: bool
    #: No view and no read scope limits the caller. ``allowed`` does not say
    #: this: a node can name a target that MEHO has no row of any more.
    all_targets: bool

    def allows(self, target_id: uuid.UUID | None) -> bool:
        """Whether *target_id* (``None`` for Unassigned) is visible to the caller."""
        return self.unassigned if target_id is None else target_id in self.allowed


@dataclass(frozen=True, slots=True)
class _Position:
    """Where the next page starts, and what is known about the ones before."""

    after: uuid.UUID
    seen: str  #: Check value of the node ids up to ``after``.
    gap: ExpandLimit | None  #: Why the pages so far are not complete.


async def read_one_snapshot(session: AsyncSession) -> None:
    """Let all statements of this transaction see the same graph.

    Must be the first statement. SQLite (the unit tests) has one writer.
    """
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(_ONE_SNAPSHOT_SQL)


async def read_expansion(
    operator: Operator,
    *,
    group: GroupId | None = None,
    parent_id: uuid.UUID | None = None,
    limit: int = DEFAULT_EXPAND_NODES,
    cursor: str | None = None,
) -> TopologyExpansion:
    """List what is directly inside *group*, or inside the node *parent_id*.

    Name exactly one of the two. Raises :class:`PlaceNotFoundError` when it is
    not live or not visible to *operator* (also when it is another tenant's),
    :class:`InvalidExpandCursorError` for a cursor that does not belong here,
    and :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when no
    view of the targets is bound.
    """
    if (group is None) == (parent_id is None):
        raise ValueError("name exactly one of group and parent_id")
    if not 1 <= limit <= MAX_EXPAND_NODES:
        raise ValueError(f"limit must be 1 to {MAX_EXPAND_NODES}")
    limited = view_hides_rows()
    tenant_id = operator.tenant_id
    opened = f"node:{parent_id}" if parent_id else f"group:{group}"
    start = _open_cursor(cursor, tenant_id, opened) if cursor is not None else None

    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        targets = await load_targets(session, tenant_id, whole_rows=limited)
        visible = await read_visible_groups(operator, targets, limited=limited)
        place, inside, part = await _load_inside(session, tenant_id, visible, group, parent_id)
        first = bisect_right(inside, start.after) if start else 0
        page = inside[first : first + limit]
        around, edges, edge_count = await _load_around(session, tenant_id, visible, part, page)

    gap = start.gap if start else None
    if gap is None and start and start.seen != _check_value(inside[:first]):
        gap = "changed"
    if gap is None and edge_count > len(edges):
        gap = "edge_limit"
    end = first + len(page)
    more = end < len(inside)
    return TopologyExpansion(
        group=place.target_id or "unassigned",
        group_label=visible.labels[place.target_id] if place.target_id else UNASSIGNED_LABEL,
        parent_id=place.node_id,
        nodes=[_node(around, node_id) for node_id in page],
        returned_count=len(page),
        total_count=len(inside),
        complete=not more and gap is None,
        limit_reason="page_limit" if more else gap,
        next_cursor=(
            _make_cursor(tenant_id, opened, _Position(page[-1], _check_value(inside[:end]), gap))
            if more
            else None
        ),
        edges=[_edge(around.nodes, edge, place) for edge in edges],
        edges_returned_count=len(edges),
        edges_total_count=edge_count,
        edges_complete=edge_count == len(edges),
        other_nodes=_other_nodes(around.nodes, edges, page),
    )


async def load_targets(
    session: AsyncSession, tenant_id: uuid.UUID, *, whole_rows: bool
) -> Sequence[Any]:
    """Every target of the tenant, deleted ones too.

    A view that hides targets needs the whole row to find the connector.
    """
    if whole_rows:
        whole = await session.scalars(sa.select(Target).where(Target.tenant_id == tenant_id))
        return whole.all()
    rows = await session.execute(
        sa.select(Target.id, Target.name, Target.product).where(Target.tenant_id == tenant_id)
    )
    return rows.all()


async def read_visible_groups(
    operator: Operator, targets: Sequence[Any], *, limited: bool
) -> VisibleGroups:
    in_view = await rows_in_view(targets)
    kept, without_target, scoped = await targets_in_read_scope(operator, in_view)
    labels = {row.id: row.name for row in targets}
    return VisibleGroups(
        labels=labels,
        allowed=frozenset(row.id for row in kept),
        unassigned=without_target and not limited,
        all_targets=not limited and not scoped,
    )


def visible_node_conditions(
    visible: VisibleGroups, node: type[GraphNode] | AliasedClass[GraphNode]
) -> tuple[sa.ColumnElement[bool], ...]:
    """Which live nodes *node* the caller may see as an edge endpoint."""
    if visible.all_targets:
        return ()
    on_visible_target = node.target_id.in_(visible.allowed)
    if visible.unassigned:
        return (sa.or_(node.target_id.is_(None), on_visible_target),)
    return (on_visible_target,)


async def _load_inside(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    visible: VisibleGroups,
    group: GroupId | None,
    parent_id: uuid.UUID | None,
) -> tuple[TreePlace, tuple[uuid.UUID, ...], TreePart]:
    """The opened place, the ids of all nodes directly in it, and their part of the tree."""
    if parent_id is None:
        target_id = group if isinstance(group, uuid.UUID) else None
        if not visible.allows(target_id):
            raise PlaceNotFoundError
        place = TreePlace(target_id)
        part = await load_tree_part(
            session,
            tenant_id,
            visible.labels,
            nodes_in_group(tenant_id, target_id),
            limited=not visible.all_targets,
        )
    else:
        itself = sa.select(GraphNode.id).where(
            GraphNode.tenant_id == tenant_id, GraphNode.id == parent_id
        )
        part = await load_tree_part(
            session,
            tenant_id,
            visible.labels,
            itself,
            _stated_inside(tenant_id, [parent_id]),
            limited=not visible.all_targets,
        )
        if parent_id not in part.nodes:
            raise PlaceNotFoundError
        place = TreePlace(part.nodes[parent_id].place.target_id, parent_id)
        if not visible.allows(place.target_id):
            raise PlaceNotFoundError
    return place, part.children.get(place, ()), part


def _stated_inside(
    tenant_id: uuid.UUID, node_ids: Collection[uuid.UUID]
) -> sa.Select[tuple[uuid.UUID]]:
    """Select the nodes that an edge puts inside one of *node_ids*, nested there or not."""
    return sa.select(GraphEdge.from_node_id).where(
        *live_edge_conditions(tenant_id),
        GraphEdge.kind.in_(CONTAINMENT_KINDS),
        GraphEdge.to_node_id.in_(node_ids),
    )


async def _load_around(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    visible: VisibleGroups,
    inside: TreePart,
    page: Collection[uuid.UUID],
) -> tuple[TreePart, list[GroupedEdge], int]:
    """What is around the *page* nodes.

    Gives the tree with the page, the nodes inside the page nodes and the
    other ends of the edges; the first :data:`MAX_EXPAND_EDGES` edges; and how
    many edges there are. Containment edges come from the tree, which leaves
    out those that the nesting shows: a cluster would else bring one for each
    node in it. Edges whose ends belong to a hidden group are left out before
    counting and truncation.
    """
    if not page:
        return inside, [], 0
    from_node, to_node = aliased(GraphNode), aliased(GraphNode)
    rows = (
        await session.execute(
            sa.select(
                GraphEdge.id,
                GraphEdge.from_node_id,
                GraphEdge.to_node_id,
                GraphEdge.kind,
                sa.func.count().over().label("total"),
            )
            .join(from_node, from_node.id == GraphEdge.from_node_id)
            .join(to_node, to_node.id == GraphEdge.to_node_id)
            .where(
                *live_edge_conditions(tenant_id),
                GraphEdge.kind.not_in(CONTAINMENT_KINDS),
                sa.or_(GraphEdge.from_node_id.in_(page), GraphEdge.to_node_id.in_(page)),
                *live_node_conditions(tenant_id, from_node),
                *live_node_conditions(tenant_id, to_node),
                *visible_node_conditions(visible, from_node),
                *visible_node_conditions(visible, to_node),
            )
            .order_by(GraphEdge.id)
            .limit(MAX_EXPAND_EDGES)
        )
    ).all()
    ends = {*page} | {end for row in rows for end in (row.from_node_id, row.to_node_id)}
    around = await load_tree_part(
        session,
        tenant_id,
        visible.labels,
        sa.select(GraphNode.id).where(GraphNode.tenant_id == tenant_id, GraphNode.id.in_(ends)),
        _stated_inside(tenant_id, page),
        limited=not visible.all_targets,
    )
    on_page = set(page)
    edges = [
        edge
        for edge in around.other_containment
        if (edge.from_node_id in on_page or edge.to_node_id in on_page)
        and visible.allows(around.nodes[edge.from_node_id].place.target_id)
        and visible.allows(around.nodes[edge.to_node_id].place.target_id)
    ]
    total = len(edges) + (rows[0].total if rows else 0)
    edges += [
        GroupedEdge(
            row.id,
            row.from_node_id,
            row.to_node_id,
            row.kind,
            relation_class_for(row.kind) or "unknown",
        )
        for row in rows
    ]
    return around, sorted(edges, key=lambda edge: edge.id)[:MAX_EXPAND_EDGES], total


def _node(tree: TreePart, node_id: uuid.UUID) -> ExpandedNode:
    node = tree.nodes[node_id]
    return ExpandedNode(
        id=node.id,
        kind=node.kind,
        name=node.name,
        parent_state=node.parent_state,
        child_count=len(tree.children.get(TreePlace(node.place.target_id, node.id), ())),
    )


def _edge(nodes: Mapping[uuid.UUID, TreeNode], edge: GroupedEdge, place: TreePlace) -> ExpandedEdge:
    ends = (edge.from_node_id, edge.to_node_id)
    return ExpandedEdge(
        id=edge.id,
        from_node_id=edge.from_node_id,
        to_node_id=edge.to_node_id,
        kind=edge.kind,
        relation_class=edge.relation_class,
        crosses_boundary=not all(_is_inside(nodes, end, place) for end in ends),
    )


def _is_inside(nodes: Mapping[uuid.UUID, TreeNode], node_id: uuid.UUID, place: TreePlace) -> bool:
    """Whether *node_id* is in *place* or deeper. The way up always ends: places have no loop."""
    at = nodes[node_id].place
    while at != place and at.node_id is not None:
        at = nodes[at.node_id].place
    return at == place


def _other_nodes(
    nodes: Mapping[uuid.UUID, TreeNode],
    edges: Collection[GroupedEdge],
    page: Collection[uuid.UUID],
) -> list[OtherNode]:
    ends = {end for edge in edges for end in (edge.from_node_id, edge.to_node_id)}
    return [
        OtherNode(
            id=node.id,
            kind=node.kind,
            name=node.name,
            group=node.place.target_id or "unassigned",
            parent_id=node.place.node_id,
        )
        for node in (nodes[end] for end in sorted(ends.difference(page)))
    ]


def _check_value(node_ids: Collection[uuid.UUID]) -> str:
    return hashlib.sha256(b"".join(node_id.bytes for node_id in node_ids)).hexdigest()[:32]


def _cursor_box() -> Fernet:
    return Fernet(get_settings().ui_session_encryption_key.get_secret_value())


def _make_cursor(tenant_id: uuid.UUID, opened: str, position: _Position) -> str:
    text = json.dumps(
        {
            "use": _CURSOR_USE,
            "tenant": str(tenant_id),
            "opened": opened,
            "after": str(position.after),
            "seen": position.seen,
            "gap": position.gap,
        }
    )
    return _cursor_box().encrypt(text.encode()).decode("ascii")


def _open_cursor(cursor: str, tenant_id: uuid.UUID, opened: str) -> _Position:
    """Read a cursor that MEHO made for this tenant and place, or raise."""
    box = _cursor_box()
    try:
        held = json.loads(box.decrypt(cursor.encode("ascii")))
    except (InvalidToken, ValueError) as exc:
        raise InvalidExpandCursorError("not a cursor of this server") from exc
    # The signature is right, so MEHO wrote it. Is it for this use and place?
    if not isinstance(held, dict):
        raise InvalidExpandCursorError("not a cursor of this server")
    made_for = (held.get("use"), held.get("tenant"), held.get("opened"))
    if made_for != (_CURSOR_USE, str(tenant_id), opened):
        raise InvalidExpandCursorError("a cursor for another tenant or place")
    return _Position(uuid.UUID(held["after"]), held["seen"], held["gap"])
