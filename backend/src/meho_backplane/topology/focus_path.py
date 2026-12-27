# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shortest connection between two nodes, and whether there is one.

The question is "are these two connected, and how?". So an edge counts in both
directions, whatever it means, as in
:func:`~meho_backplane.topology.query.find_path`.

**Search.** :func:`find_shortest_path` walks from both ends, one statement for
each step, and always takes a step at the end with fewer nodes to go on from.
An end only goes on from a hop that it read in full, so the first place where
the two ends meet is on a shortest path.

**Three answers.** They are never mixed up:

* ``found``: this is a shortest connection.
* ``no_path``: everything around one of the two nodes was read, and the other
  one is not there.
* ``limit_reached``: a limit stopped the search. There may be a connection.
  ``limit_reason`` names the limit.

**Limit per step.** One step gives at most :data:`MAX_FRONTIER_NODES` new nodes.
A step that would give more is dropped, and only the other end goes on. Nodes
that the other end has reached come first, so a connection through a node with
very many neighbours is still found.

:func:`read_path` is the answer for a caller. It sees what
:func:`~meho_backplane.topology.focus.read_focus` sees: live rows only. A failed
read raises.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import sqlalchemy as sa
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import GraphEdge, GraphNode
from meho_backplane.topology.evidence import relation_class_for
from meho_backplane.topology.focus import (
    FocusEdge,
    _Answer,
    _live_edge,
    _live_node,
    _load_root,
    _read,
    _relation_words,
    _title,
    open_focus_read,
)

__all__ = [
    "DEFAULT_PATH_HOPS",
    "MAX_FRONTIER_NODES",
    "MAX_PATH_HOPS",
    "FocusPath",
    "FocusPathEdge",
    "FocusPathNode",
    "PathEdge",
    "PathLimit",
    "PathNode",
    "PathSearch",
    "PathStatus",
    "find_shortest_path",
    "read_path",
]

DEFAULT_PATH_HOPS: Final[int] = 8
MAX_PATH_HOPS: Final[int] = 16
#: Most new nodes that one step may give.
MAX_FRONTIER_NODES: Final[int] = 1000

PathStatus = Literal["found", "no_path", "limit_reached"]

#: Why the search stopped without an answer:
#:
#: * ``hop_limit`` -- there is more of the graph behind the last hop.
#: * ``frontier_limit`` -- both ends came to a step with more than
#:   :data:`MAX_FRONTIER_NODES` new nodes.
#: * ``time_limit`` -- the database took too long.
PathLimit = Literal["hop_limit", "frontier_limit", "time_limit"]


@dataclass(frozen=True, slots=True)
class PathNode:
    """One node on a path, or one end of the search."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class PathEdge:
    """One edge on a path, as stored: ``from`` depends on ``to``."""

    id: uuid.UUID
    kind: str
    source: str
    from_node_id: uuid.UUID
    to_node_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class PathSearch:
    """What the search found. ``nodes`` are in order from the start to the goal."""

    status: PathStatus
    limit_reason: PathLimit | None = None
    nodes: tuple[PathNode, ...] = ()
    edges: tuple[PathEdge, ...] = ()


@dataclass(slots=True)
class _End:
    """The part of the graph read from one of the two nodes."""

    root: PathNode
    frontier: list[uuid.UUID]
    previous: list[uuid.UUID] = field(default_factory=list)
    #: How each node was reached: itself, the node nearer to the root, the edge.
    steps: dict[uuid.UUID, tuple[PathNode, uuid.UUID, PathEdge]] = field(default_factory=dict)
    #: The next step has too many nodes, so this end does not go on.
    full: bool = False

    def way_back(self, node_id: uuid.UUID) -> tuple[list[PathNode], list[PathEdge]]:
        """The nodes and the edges from *node_id* to the root of this end."""
        nodes: list[PathNode] = []
        edges: list[PathEdge] = []
        while node_id != self.root.id:
            node, node_id, edge = self.steps[node_id]
            nodes.append(node)
            edges.append(edge)
        return [*nodes, self.root], edges


async def find_shortest_path(
    session: AsyncSession,
    start: PathNode,
    goal: PathNode,
    *,
    max_hops: int,
    node_conditions: Sequence[sa.ColumnElement[bool]],
    edge_conditions: Sequence[sa.ColumnElement[bool]],
    deadline: float,
) -> PathSearch:
    """Search a shortest path of at most *max_hops* edges between the two nodes.

    The conditions say which rows count, and must hold the tenant. *deadline*
    is a :func:`time.monotonic` value. After ``time_limit`` PostgreSQL refuses
    more statements in the transaction of *session*.
    """
    if start.id == goal.id:
        return PathSearch("found", nodes=(start,))
    ends = (_End(start, [start.id]), _End(goal, [goal.id]))
    hops = 0
    while True:
        going = [end for end in ends if not end.full]
        if not going:
            return PathSearch("limit_reached", "frontier_limit")
        near = min(going, key=lambda end: len(end.frontier))
        far = ends[1] if near is ends[0] else ends[0]
        rows = await _read(session, _step(near, far, node_conditions, edge_conditions), deadline)
        if rows is None:
            return PathSearch("limit_reached", "time_limit")
        if not rows:
            return PathSearch("no_path")
        if hops == max_hops:
            return PathSearch("limit_reached", "hop_limit")
        meets = rows[0].far_id in far.frontier
        if len(rows) > MAX_FRONTIER_NODES and not meets:
            near.full = True
            continue
        hops += 1
        near.previous, near.frontier = near.frontier, []
        for row in rows[:1] if meets else rows:
            if row.far_id == near.root.id or row.far_id in near.steps:
                continue
            node = PathNode(row.far_id, row.kind, row.name, row.target_id)
            edge = PathEdge(
                row.edge_id, row.edge_kind, row.edge_source, row.from_node_id, row.to_node_id
            )
            near.steps[node.id] = (node, row.near_id, edge)
            near.frontier.append(node.id)
        if meets:
            return _join(ends, rows[0].far_id)
        if not near.frontier:
            return PathSearch("no_path")


def _join(ends: tuple[_End, _End], met_at: uuid.UUID) -> PathSearch:
    """The path through the node where the two ends met."""
    to_start, start_edges = ends[0].way_back(met_at)
    to_goal, goal_edges = ends[1].way_back(met_at)
    return PathSearch(
        "found",
        nodes=(*reversed(to_start), *to_goal[1:]),
        edges=(*reversed(start_edges), *goal_edges),
    )


def _step(
    near: _End,
    far: _End,
    node_conditions: Sequence[sa.ColumnElement[bool]],
    edge_conditions: Sequence[sa.ColumnElement[bool]],
) -> sa.Select[Any]:
    """Select the new nodes one hop from *near*, each once, with one edge to it.

    A neighbour of a frontier is in it, one hop before it or new. So only
    those two lists are left out, not everything that was read before. The
    nodes where the two ends meet come first.
    """
    known = [*near.frontier, *near.previous]
    legs = [
        sa.select(
            GraphEdge.id.label("edge_id"),
            GraphEdge.kind.label("edge_kind"),
            GraphEdge.source.label("edge_source"),
            GraphEdge.from_node_id,
            GraphEdge.to_node_id,
            this.label("near_id"),
            other.label("far_id"),
        ).where(*edge_conditions, this.in_(near.frontier), other.not_in(known))
        for this, other in (
            (GraphEdge.from_node_id, GraphEdge.to_node_id),
            (GraphEdge.to_node_id, GraphEdge.from_node_id),
        )
    ]
    steps = sa.union_all(*legs).subquery()
    ranked = (
        sa.select(
            steps,
            GraphNode.kind,
            GraphNode.name,
            GraphNode.target_id,
            sa.func.row_number()
            .over(partition_by=steps.c.far_id, order_by=(steps.c.near_id, steps.c.edge_id))
            .label("choice"),
        )
        .join(GraphNode, GraphNode.id == steps.c.far_id)
        .where(*node_conditions)
        .subquery()
    )
    return (
        sa.select(ranked)
        .where(ranked.c.choice == 1)
        .order_by(
            sa.case((ranked.c.far_id.in_(far.frontier), 0), else_=1), ranked.c.name, ranked.c.far_id
        )
        .limit(MAX_FRONTIER_NODES + 1)
    )


class FocusPathNode(_Answer):
    """One node on the path."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None = Field(description="Null when the node is on no target.")
    target_name: str | None


class FocusPathEdge(FocusEdge):
    """One step of the path."""

    explanation: str = Field(
        description="The edge as a sentence. It starts with the node that depends on the "
        "other one, so it can go against the direction of the path."
    )


class FocusPath(_Answer):
    """The shortest connection between two nodes, or why there is none to show."""

    mode: Literal["path"]
    from_node: FocusPathNode = Field(description="The first node, also when no path was found.")
    to_node: FocusPathNode = Field(description="The second node, also when no path was found.")
    max_hops: int
    relations: list[str] | None = Field(
        description="Only edges of these kinds were followed. Null is every kind."
    )
    status: PathStatus = Field(
        description="`no_path` means that no connection exists in the live graph that the "
        "caller may see. `limit_reached` means that the search stopped before it could tell."
    )
    limit_reason: PathLimit | None = Field(
        description="Which limit stopped the search. Set only with `limit_reached`."
    )
    total_hops: int | None = Field(description="Edges on the path. Set only with `found`.")
    nodes: list[FocusPathNode] = Field(
        description="From the first node to the second one. Empty when no path was found."
    )
    edges: list[FocusPathEdge] = Field(
        description="In the order of the path. `from` depends on `to`, so an edge can point "
        "against the direction of the path."
    )


async def read_path(
    operator: Operator,
    from_id: uuid.UUID,
    to_id: uuid.UUID,
    *,
    max_hops: int = DEFAULT_PATH_HOPS,
    relations: Collection[str] | None = None,
) -> FocusPath:
    """The shortest connection between two live nodes that *operator* may see.

    *relations* keeps the search on edges of these kinds. Raises
    :class:`~meho_backplane.topology.focus.FocusNodeNotFoundError` when either
    node is not live and visible, and
    :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when no
    target view is bound.
    """
    if not 1 <= max_hops <= MAX_PATH_HOPS:
        raise ValueError(f"max_hops must be 1 to {MAX_PATH_HOPS}")
    kinds = sorted(set(relations)) if relations is not None else None
    if kinds == []:
        raise ValueError("relations must name at least one edge kind")

    async with open_focus_read(operator) as read:
        start, goal = [
            PathNode(root.id, root.kind, root.name, root.target_id)
            for node_id in (from_id, to_id)
            for root in [await _load_root(read.session, read.tenant_id, node_id, read.visibility)]
        ]
        edge_conditions = _live_edge(read.tenant_id)
        if kinds is not None:
            edge_conditions.append(GraphEdge.kind.in_(kinds))
        search = await find_shortest_path(
            read.session,
            start,
            goal,
            max_hops=max_hops,
            node_conditions=_live_node(read.tenant_id, read.visibility),
            edge_conditions=edge_conditions,
            deadline=read.deadline,
        )

    labels = read.visibility.labels

    def answer(node: PathNode) -> FocusPathNode:
        return FocusPathNode(
            id=node.id,
            kind=node.kind,
            name=node.name,
            target_id=node.target_id if node.target_id in labels else None,
            target_name=labels.get(node.target_id) if node.target_id else None,
        )

    on_path = {node.id: node for node in search.nodes}
    return FocusPath(
        mode="path",
        from_node=answer(start),
        to_node=answer(goal),
        max_hops=max_hops,
        relations=kinds,
        status=search.status,
        limit_reason=search.limit_reason,
        total_hops=len(search.edges) if search.status == "found" else None,
        nodes=[answer(node) for node in search.nodes],
        edges=[
            FocusPathEdge(
                id=edge.id,
                from_node_id=edge.from_node_id,
                to_node_id=edge.to_node_id,
                kind=edge.kind,
                relation_class=relation_class_for(edge.kind) or "unknown",
                explanation=f"{_title(on_path[edge.from_node_id], labels)} "
                f"{_relation_words(edge.kind)} {_title(on_path[edge.to_node_id], labels)}.",
            )
            for edge in search.edges
        ],
    )
