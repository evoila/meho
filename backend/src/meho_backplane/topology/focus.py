# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What one node depends on, and what depends on it, a few hops far.

:func:`read_focus` starts at a node id and never at a name: after the scope
cut-over many targets have a node with the same kind and name.

**Sides.** An edge ``A -> B`` reads "A depends on B", as in
:mod:`~meho_backplane.topology.query`.

* ``upstream``: what the node depends on. A cause of its trouble can be here.
* ``downstream``: what depends on the node. Its trouble can reach these.

``same-as`` joins two reports of one real thing, so the walk follows it both
ways, as :func:`~meho_backplane.topology.explore.analyze_impact` does. Edges of
every other kind go one way. A kind that MEHO does not know is followed too,
and its ``relation_class`` is ``unknown``.

**Loops and both sides.** Each side lists a node once, at its smallest number
of hops, so a loop ends the walk. The edge that closes the loop is listed. A
node on both sides is one node with both ``upstream`` and ``downstream`` set.

**Limits.** Each side says whether it is all there is. ``complete`` with no
nodes means that there is nothing. When a limit stopped the walk,
``complete`` is false and ``limit_reason`` names the limit. The nodes are then
the nearest ones, by name within one hop, never a sample from the middle.

**Left out:** rows of another tenant, ``legacy:`` nodes, nodes and edges the
latest refresh no longer reported, edges an operator replaced
(``superseded_by``), targets hidden by the bound target view or a service
login's read scope (and unassigned nodes when the view or read scope hides
them), and, with ``TOPOLOGY_ESTATE_GRAPH`` off, the edges the stitcher made.

**Fields.** The models below are the full list of what leaves MEHO. The
``properties`` of a node or an edge are never read into an answer.

A failed read raises. It never gives an empty or a shorter answer.

The shortest connection between two nodes is in
:mod:`~meho_backplane.topology.focus_path`, and the nodes with a failure in
:mod:`~meho_backplane.topology.focus_unhealthy`. Both start with
:func:`open_focus_read`, so they leave out the same rows.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.operations.service_read_scopes import read_scope_denial
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows
from meho_backplane.topology.evidence import RelationClass, relation_class_for
from meho_backplane.topology.identity_mode import NOT_LEGACY_SCOPE
from meho_backplane.topology.query import (
    _ONE_SNAPSHOT_SQL,
    _SET_STATEMENT_TIMEOUT_SQL,
    _execute_within_deadline,
)
from meho_backplane.topology.stitch import STITCH_DISCOVERED_BY

__all__ = [
    "DEFAULT_FOCUS_HOPS",
    "MAX_FOCUS_EDGES",
    "MAX_FOCUS_HOPS",
    "MAX_FOCUS_NODES",
    "FocusDirection",
    "FocusEdge",
    "FocusLimit",
    "FocusMode",
    "FocusNode",
    "FocusNodeNotFoundError",
    "FocusReach",
    "FocusRead",
    "FocusSide",
    "TopologyFocus",
    "open_focus_read",
    "read_focus",
]

DEFAULT_FOCUS_HOPS: Final[int] = 2
MAX_FOCUS_HOPS: Final[int] = 3
#: Most nodes on one side, without the node the walk starts at.
MAX_FOCUS_NODES: Final[int] = 250
#: Most edges on one side.
MAX_FOCUS_EDGES: Final[int] = 1000
#: Time for the walks of both sides together.
FOCUS_TIME_BUDGET_MS: Final[int] = 3000

#: The question. It picks the side when the caller does not name one:
#: ``blast_radius`` is downstream, ``dependencies`` is upstream.
FocusMode = Literal["blast_radius", "dependencies"]
FocusDirection = Literal["upstream", "downstream", "both"]
_Side = Literal["upstream", "downstream"]
type _IdColumn = InstrumentedAttribute[uuid.UUID]

#: Why ``complete`` is false:
#:
#: * ``hop_limit`` -- every node within the hops is listed; more are behind them.
#: * ``node_limit`` -- the side has more than :data:`MAX_FOCUS_NODES` nodes.
#: * ``edge_limit`` -- the side has more than :data:`MAX_FOCUS_EDGES` edges.
#:   Nodes can be missing too.
#: * ``time_limit`` -- the database took too long. Only the hops that it had
#:   finished are listed.
FocusLimit = Literal["hop_limit", "node_limit", "edge_limit", "time_limit"]

_DEFAULT_DIRECTION: Final[dict[FocusMode, FocusDirection]] = {
    "blast_radius": "downstream",
    "dependencies": "upstream",
}

_SAME_AS: Final[str] = "same-as"

#: Edge kinds that do not read as words when the hyphens are taken out.
_KIND_WORDS: Final[dict[str, str]] = {
    _SAME_AS: "is the same thing as",
    "backed-up-by": "is backed up by",
}
#: ``._-`` are the separators that an edge kind may have.
_TO_SPACES: Final[dict[int, int]] = str.maketrans("._-", "   ")


class FocusNodeNotFoundError(LookupError):
    """The node is not in the live graph of this tenant."""


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FocusReach(_Answer):
    """How the walk of one side came to a node."""

    hops: int = Field(description="The smallest number of edges from the root.")
    via_node_id: uuid.UUID = Field(description="The node one hop nearer to the root.")
    via_edge_id: uuid.UUID
    explanation: str = Field(
        description="The chain of edges between the root and this node, as a sentence. "
        "It says what the graph holds, not that a failure happened."
    )


class FocusNode(_Answer):
    """The root, or one node on one side or on both."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None = Field(description="Null when the node is on no target.")
    target_name: str | None
    upstream: FocusReach | None = Field(description="Set when the root depends on this node.")
    downstream: FocusReach | None = Field(description="Set when this node depends on the root.")


class FocusEdge(_Answer):
    """One live edge between two listed nodes. `from` depends on `to`."""

    id: uuid.UUID
    from_node_id: uuid.UUID
    to_node_id: uuid.UUID
    kind: str
    relation_class: RelationClass


class FocusSide(_Answer):
    """Whether one side is all there is."""

    returned_count: int = Field(description="Nodes of this side in the answer.")
    complete: bool = Field(
        description="True when nothing is left out. With `returned_count` 0 it means "
        "that there is nothing on this side."
    )
    limit_reason: FocusLimit | None = Field(description="Why `complete` is false.")


class TopologyFocus(_Answer):
    """The graph around one node, up to a number of hops."""

    root_id: uuid.UUID
    mode: FocusMode
    direction: FocusDirection
    hops: int
    relations: list[str] | None = Field(
        description="Only edges of these kinds were followed. Null is every kind."
    )
    root_in_loop: bool = Field(
        description="The walk came back to the root: it depends on itself. "
        "False says so only for the part of the graph in this answer."
    )
    upstream: FocusSide | None = Field(description="Null when this side was not asked for.")
    downstream: FocusSide | None = Field(description="Null when this side was not asked for.")
    nodes: list[FocusNode] = Field(description="The root first, then the nearest nodes.")
    edges: list[FocusEdge]


@dataclass(frozen=True, slots=True)
class _Found:
    """A listed node, and the step that led to it (none for the root)."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None
    hops: int = 0
    via: FocusEdge | None = None
    via_node_id: uuid.UUID | None = None


class _Named(Protocol):
    """What :func:`_title` needs of a node."""

    @property
    def kind(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def target_id(self) -> uuid.UUID | None: ...


@dataclass(slots=True)
class _Walk:
    """What the walk of one side has so far. ``nodes`` holds the root too."""

    nodes: dict[uuid.UUID, _Found]
    edges: dict[uuid.UUID, FocusEdge] = field(default_factory=dict)
    root_in_loop: bool = False
    limit: FocusLimit | None = None


@dataclass(frozen=True, slots=True)
class _Visibility:
    """Targets this caller may see, and whether unassigned nodes are shown."""

    labels: Mapping[uuid.UUID, str]
    hidden: frozenset[uuid.UUID]
    allow_unassigned: bool

    def node_condition(self, node: type[GraphNode] = GraphNode) -> sa.ColumnElement[bool] | None:
        """Extra ``WHERE`` filter on *node*, or ``None`` when all are visible."""
        if self.allow_unassigned:
            if not self.hidden:
                return None
            return sa.or_(node.target_id.is_(None), node.target_id.not_in(self.hidden))
        if not self.labels:
            return sa.false()
        return node.target_id.in_(self.labels)


@dataclass(frozen=True, slots=True)
class FocusRead:
    """One open database snapshot, and what the caller may see in it."""

    session: AsyncSession
    tenant_id: uuid.UUID
    visibility: _Visibility
    deadline: float


@asynccontextmanager
async def open_focus_read(operator: Operator) -> AsyncIterator[FocusRead]:
    """Open the snapshot that all statements of one answer read.

    Raises :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when
    no target view is bound.
    """
    limited = view_hides_rows()
    deadline = time.monotonic() + FOCUS_TIME_BUDGET_MS / 1000
    async with get_sessionmaker()() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(_ONE_SNAPSHOT_SQL)
        await _set_pg_timeout(session, deadline)
        targets = await _load_targets(session, operator.tenant_id, whole_rows=limited)
        visibility = await _resolve_visibility(operator, targets, limited=limited)
        await _set_pg_timeout(session, deadline)
        yield FocusRead(session, operator.tenant_id, visibility, deadline)


async def read_focus(
    operator: Operator,
    node_id: uuid.UUID,
    *,
    mode: FocusMode,
    direction: FocusDirection | None = None,
    hops: int = DEFAULT_FOCUS_HOPS,
    relations: Collection[str] | None = None,
) -> TopologyFocus:
    """Walk the live graph around *node_id*, up to *hops* edges far.

    *relations* keeps the walk on edges of these kinds. Only targets inside the
    bound target view and *operator*'s service read scope are visible; raises
    :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when no view
    is bound, and :class:`FocusNodeNotFoundError` when the node is not live and
    visible to *operator* (including another tenant's or a hidden target's).
    """
    if not 1 <= hops <= MAX_FOCUS_HOPS:
        raise ValueError(f"hops must be 1 to {MAX_FOCUS_HOPS}")
    kinds = sorted(set(relations)) if relations is not None else None
    if kinds == []:
        raise ValueError("relations must name at least one edge kind")
    direction = direction or _DEFAULT_DIRECTION[mode]

    async with open_focus_read(operator) as read:
        root = await _load_root(read.session, read.tenant_id, node_id, read.visibility)
        sides: tuple[_Side, ...] = ("upstream", "downstream")
        walks: dict[_Side, _Walk] = {}
        timed_out = False
        for side in sides:
            if direction not in (side, "both"):
                continue
            if timed_out:
                walks[side] = _Walk({root.id: root}, limit="time_limit")
                continue
            walk = await _walk(read, root, side, hops, kinds)
            walks[side] = walk
            if walk.limit == "time_limit":
                timed_out = True

    return TopologyFocus(
        root_id=root.id,
        mode=mode,
        direction=direction,
        hops=hops,
        relations=kinds,
        root_in_loop=any(walk.root_in_loop for walk in walks.values()),
        upstream=_side(walks.get("upstream")),
        downstream=_side(walks.get("downstream")),
        nodes=_nodes(root, walks, read.visibility.labels),
        edges=sorted(
            {edge.id: edge for walk in walks.values() for edge in walk.edges.values()}.values(),
            key=lambda edge: edge.id,
        ),
    )


async def _set_pg_timeout(session: AsyncSession, deadline: float) -> None:
    """Cap a setup read on PostgreSQL to the remaining walk budget."""
    if session.get_bind().dialect.name == "postgresql" and FOCUS_TIME_BUDGET_MS > 0:
        remaining_ms = max(1, math.ceil((deadline - time.monotonic()) * 1000))
        await session.execute(_SET_STATEMENT_TIMEOUT_SQL, {"timeout_ms": str(remaining_ms)})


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
        sa.select(Target.id, Target.name, Target.product).where(Target.tenant_id == tenant_id)
    )
    return rows.all()


async def _resolve_visibility(
    operator: Operator, targets: Sequence[Any], *, limited: bool
) -> _Visibility:
    in_view = await rows_in_view(targets)
    if operator.principal_kind is PrincipalKind.SERVICE:
        kept = [
            target
            for target in in_view
            if await read_scope_denial(operator=operator, target=target) is None
        ]
        allow_unassigned = (not limited) and (
            await read_scope_denial(operator=operator, target=None) is None
        )
    else:
        kept = in_view
        allow_unassigned = not limited
    labels = {target.id: target.name for target in kept}
    hidden = frozenset(target.id for target in targets if target.id not in labels)
    return _Visibility(labels=labels, hidden=hidden, allow_unassigned=allow_unassigned)


async def _load_root(
    session: AsyncSession, tenant_id: uuid.UUID, node_id: uuid.UUID, visibility: _Visibility
) -> _Found:
    row = (
        await session.execute(
            sa.select(GraphNode.id, GraphNode.kind, GraphNode.name, GraphNode.target_id).where(
                GraphNode.id == node_id, *_live_node(tenant_id, visibility)
            )
        )
    ).one_or_none()
    if row is None:
        raise FocusNodeNotFoundError
    return _Found(row.id, row.kind, row.name, row.target_id)


async def _walk(
    read: FocusRead,
    root: _Found,
    side: _Side,
    hops: int,
    kinds: Collection[str] | None,
) -> _Walk:
    """Walk one side, one statement for each hop.

    The statement after the last hop adds no nodes. It gives the edges between
    the nodes of the last hop and the ones before, and shows whether there are
    nodes behind them.
    """
    walk = _Walk({root.id: root})
    frontier: list[uuid.UUID] = [root.id]
    for hop in range(1, hops + 2):
        rows = await _read(
            read.session,
            _step(
                read.tenant_id,
                side,
                frontier,
                walk.nodes.keys(),
                walk.edges.keys(),
                kinds,
                read.visibility,
            ),
            read.deadline,
        )
        if rows is None:
            walk.limit = "time_limit"
            break
        frontier = _take(walk, rows, root.id, hop, last=hop > hops)
        if walk.limit or not frontier:
            break
    return walk


async def _read(
    session: AsyncSession, statement: sa.Select[Any], deadline: float
) -> list[Row[Any]] | None:
    """The rows, or ``None`` when the time is up."""
    if session.get_bind().dialect.name == "postgresql":
        return await _execute_within_deadline(session, statement, {}, deadline)
    if time.monotonic() >= deadline:
        return None
    return list((await session.execute(statement)).all())


def _step(
    tenant_id: uuid.UUID,
    side: _Side,
    frontier: Collection[uuid.UUID],
    listed: Collection[uuid.UUID],
    seen_edges: Collection[uuid.UUID],
    kinds: Collection[str] | None,
    visibility: _Visibility,
) -> sa.Select[Any]:
    """Select the edges from the *frontier* one hop further, with the node at the far end.

    Edges to nodes that are *listed* already come first, then the new nodes by
    name. So a cut at the row limit never hides a loop behind new nodes.
    """
    start, end = GraphEdge.from_node_id, GraphEdge.to_node_id
    near, far = (start, end) if side == "upstream" else (end, start)
    unseen = [GraphEdge.id.not_in(seen_edges)] if seen_edges else []

    def leg(near: _IdColumn, far: _IdColumn, *only: sa.ColumnElement[bool]) -> sa.Select[Any]:
        return sa.select(
            GraphEdge.id.label("edge_id"),
            GraphEdge.kind.label("edge_kind"),
            GraphEdge.from_node_id,
            GraphEdge.to_node_id,
            near.label("near_id"),
            far.label("far_id"),
        ).where(*_live_edge(tenant_id), near.in_(frontier), *unseen, *only)

    legs = [leg(near, far, *([GraphEdge.kind.in_(kinds)] if kinds is not None else []))]
    if kinds is None or _SAME_AS in kinds:
        legs.append(leg(far, near, GraphEdge.kind == _SAME_AS, near.not_in(frontier)))
    steps = sa.union_all(*legs).subquery()
    return (
        sa.select(steps, GraphNode.kind, GraphNode.name, GraphNode.target_id)
        .join(GraphNode, GraphNode.id == steps.c.far_id)
        .where(*_live_node(tenant_id, visibility))
        .order_by(
            sa.case((GraphNode.id.in_(listed), 0), else_=1),
            GraphNode.name,
            GraphNode.id,
            steps.c.near_id,
            steps.c.edge_id,
        )
        .limit(MAX_FOCUS_EDGES + 1)
    )


def _live_node(tenant_id: uuid.UUID, visibility: _Visibility) -> tuple[sa.ColumnElement[bool], ...]:
    conditions: list[sa.ColumnElement[bool]] = [
        GraphNode.tenant_id == tenant_id,
        GraphNode.last_seen.is_not(None),
        NOT_LEGACY_SCOPE,
    ]
    scope_filter = visibility.node_condition()
    if scope_filter is not None:
        conditions.append(scope_filter)
    return tuple(conditions)


def _live_edge(tenant_id: uuid.UUID) -> list[sa.ColumnElement[bool]]:
    """What makes a ``graph_edge`` row part of a live answer, as in ``grouping.py``."""
    superseded_by = GraphEdge.properties["superseded_by"].as_string()
    conditions = [
        GraphEdge.tenant_id == tenant_id,
        GraphEdge.last_seen.is_not(None),
        sa.func.coalesce(superseded_by, "") == "",
    ]
    if not get_settings().topology_estate_graph:
        conditions.append(
            sa.or_(GraphEdge.source != "auto", GraphEdge.discovered_by != STITCH_DISCOVERED_BY)
        )
    return conditions


def _focus_edge(row: Row[Any]) -> FocusEdge:
    return FocusEdge(
        id=row.edge_id,
        from_node_id=row.from_node_id,
        to_node_id=row.to_node_id,
        kind=row.edge_kind,
        relation_class=relation_class_for(row.edge_kind) or "unknown",
    )


def _take(
    walk: _Walk, rows: Collection[Row[Any]], root_id: uuid.UUID, hop: int, *, last: bool
) -> list[uuid.UUID]:
    """Add the *rows* of one hop to *walk* until a limit applies. Gives the new nodes."""
    new: list[uuid.UUID] = []
    for row in rows:
        if row.far_id not in walk.nodes and (last or len(walk.nodes) > MAX_FOCUS_NODES):
            walk.limit = "hop_limit" if last else "node_limit"
            return new
        if row.edge_id not in walk.edges:
            if len(walk.edges) >= MAX_FOCUS_EDGES:
                walk.limit = "edge_limit"
                return new
            walk.edges[row.edge_id] = _focus_edge(row)
        if row.far_id == root_id and row.edge_kind != _SAME_AS:
            walk.root_in_loop = True
        if row.far_id not in walk.nodes:
            walk.nodes[row.far_id] = _Found(
                row.far_id,
                row.kind,
                row.name,
                row.target_id,
                hops=hop,
                via=walk.edges[row.edge_id],
                via_node_id=row.near_id,
            )
            new.append(row.far_id)
    if len(rows) > MAX_FOCUS_EDGES:
        walk.limit = "edge_limit"
    return new


def _side(walk: _Walk | None) -> FocusSide | None:
    if walk is None:
        return None
    return FocusSide(
        returned_count=len(walk.nodes) - 1,
        complete=walk.limit is None,
        limit_reason=walk.limit,
    )


def _nodes(
    root: _Found, walks: Mapping[_Side, _Walk], labels: Mapping[uuid.UUID, str]
) -> list[FocusNode]:
    """Every node of the *walks* once: the root, then by hops, name and id."""
    found: dict[uuid.UUID, _Found] = {}
    for walk in walks.values():
        for node in walk.nodes.values():
            if node.id not in found or node.hops < found[node.id].hops:
                found[node.id] = node

    def reach(side: _Side, node_id: uuid.UUID) -> FocusReach | None:
        walk = walks.get(side)
        node = walk.nodes.get(node_id) if walk else None
        if walk is None or node is None or node.via is None or node.via_node_id is None:
            return None
        return FocusReach(
            hops=node.hops,
            via_node_id=node.via_node_id,
            via_edge_id=node.via.id,
            explanation=_explain(walk.nodes, node, side, labels),
        )

    return [
        FocusNode(
            id=node.id,
            kind=node.kind,
            name=node.name,
            target_id=node.target_id if node.target_id in labels else None,
            target_name=labels.get(node.target_id) if node.target_id else None,
            upstream=reach("upstream", node.id),
            downstream=reach("downstream", node.id),
        )
        for node in sorted(found.values(), key=lambda n: (n.id != root.id, n.hops, n.name, n.id))
    ]


def _relation_words(kind: str) -> str:
    """An edge kind as words that stand between the names of its two nodes."""
    return _KIND_WORDS.get(kind) or kind.translate(_TO_SPACES)


def _explain(
    nodes: Mapping[uuid.UUID, _Found],
    node: _Found,
    side: _Side,
    labels: Mapping[uuid.UUID, str],
) -> str:
    """The chain between *node* and the root, read from the one that depends on the other.

    For example: ``vm "app-1" (vc-a) runs on host "esxi-1" (vc-a).``
    """
    chain = [_title(node, labels)]
    while node.via is not None and node.via_node_id is not None:
        words = _relation_words(node.via.kind)
        node = nodes[node.via_node_id]
        chain += [words, _title(node, labels)]
    if side == "upstream":
        chain.reverse()
    first, *steps = chain
    links = [f"{words} {title}" for words, title in zip(steps[::2], steps[1::2], strict=True)]
    return f"{first} {', which '.join(links)}."


def _title(node: _Named, labels: Mapping[uuid.UUID, str]) -> str:
    """Kind, name and target: many targets have a node with the same name."""
    target = labels.get(node.target_id) if node.target_id and node.kind != "target" else None
    return f'{node.kind} "{node.name}"' + (f" ({target})" if target else "")
