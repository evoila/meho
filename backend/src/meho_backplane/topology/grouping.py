# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How the topology graph is grouped and nested: one set of rules for every view.

A view (console map, API, agent answer) reads :func:`load_topology_grouping`
and draws the result. It does not work out groups or parents itself.

**Groups.** A node is in the group of its ``target_id``. The key is the
target's UUID, never its name: a deleted target and a new one with the same
name are two groups. ``source_scope`` is never the key: a target's own node
has the scope ``global`` but still belongs to that target. Before the scope
cut-over (:mod:`~meho_backplane.topology.identity_mode`), ``target_id`` names
the last target that reported the node. A node without a target of this
tenant (most nodes a person added) is in the group *Unassigned*. MEHO does
not guess a target from a name.

**Edges.** :func:`~meho_backplane.topology.evidence.relation_class_for` says
what an edge means. An edge ``A -> B`` reads:

* containment: A is inside B. B is a parent of A.
* placement: A runs on B. B is a host of A, never its parent.
* dependency or unknown: neither.

**Parents.** ``parent_ids`` holds every stated parent. ``parent_id`` is set
only when there is exactly one and following it upwards comes to an end, so
the ``parent_id`` links never form a loop. In every other case it is
``None`` and ``parent_state`` says why.

**Assets.** Nodes joined by ``same-as`` edges are one real thing that several
systems report. Each node stays in its own group, but they share one
``asset_id`` and count once in ``asset_count``. An asset that two targets
report counts in both groups, so the group counts can add up to more than
the total.

**Tree.** :func:`load_tree_part` gives each live node one place, so a view
can open the graph step by step without reading all of it. A node is under
its ``parent_id`` when that parent is in the same group. Every other node is
at the top of its group. So each node is in the tree exactly once, and never
outside its group.

Rows that are not part of a live answer are left out: rows of another
tenant, ``legacy:`` nodes, nodes and edges the latest refresh no longer
reported, edges an operator replaced (``superseded_by``), and, with
``TOPOLOGY_ESTATE_GRAPH`` off, the edges the stitcher made.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Set
from dataclasses import dataclass
from typing import Any, Final, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.settings import get_settings
from meho_backplane.topology.evidence import (
    RelationClass,
    relation_class_for,
    relation_class_kind_filter,
)
from meho_backplane.topology.identity_mode import not_legacy_scope
from meho_backplane.topology.stitch import STITCH_DISCOVERED_BY

__all__ = [
    "CONTAINMENT_KINDS",
    "SAME_AS",
    "UNASSIGNED_LABEL",
    "GroupedEdge",
    "GroupedNode",
    "ParentState",
    "TopologyGroup",
    "TopologyGrouping",
    "TreeNode",
    "TreePart",
    "TreePlace",
    "assets_by_node",
    "edge_not_replaced",
    "is_replaced",
    "live_edge_conditions",
    "live_node_conditions",
    "load_target_labels",
    "load_topology_grouping",
    "load_tree_part",
    "nodes_in_group",
]

#: Label of the group for nodes without a target. Tell the group by
#: ``target_id is None``: a target may have this name too.
UNASSIGNED_LABEL: Final[str] = "Unassigned"

#: The edge kinds that put one node inside another.
CONTAINMENT_KINDS: Final[tuple[str, ...]] = tuple(
    relation_class_kind_filter("containment")[0] or ()
)

#: Kind of the edge between two nodes that are one real thing.
SAME_AS: Final[str] = "same-as"

#: Why ``parent_id`` is set or not:
#:
#: * ``one`` -- exactly one parent; ``parent_id`` holds it.
#: * ``none`` -- no containment edge names a parent.
#: * ``many`` -- more than one parent; MEHO does not pick one.
#: * ``loop`` -- the node is inside itself, directly or through its parents.
#: * ``missing`` -- an edge names a parent, but that node is not in the live
#:   graph. The node must not be shown as if it had no parent.
ParentState = Literal["one", "none", "many", "loop", "missing"]


@dataclass(frozen=True, slots=True)
class GroupedNode:
    """One live node with its group, parents, hosts and asset."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None  #: Key of its group; ``None`` is Unassigned.
    asset_id: uuid.UUID  #: The same for all nodes joined by ``same-as``.
    parent_id: uuid.UUID | None
    parent_state: ParentState
    parent_ids: tuple[uuid.UUID, ...]
    host_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True, slots=True)
class GroupedEdge:
    """One live edge between two live nodes, with its relation class."""

    id: uuid.UUID
    from_node_id: uuid.UUID
    to_node_id: uuid.UUID
    kind: str
    relation_class: RelationClass


@dataclass(frozen=True, slots=True)
class TopologyGroup:
    """The nodes of one target, or the nodes without a target."""

    target_id: uuid.UUID | None
    label: str
    target_node_ids: tuple[uuid.UUID, ...]  #: The target's own node (``kind='target'``).
    node_ids: tuple[uuid.UUID, ...]
    asset_count: int


@dataclass(frozen=True, slots=True)
class TopologyGrouping:
    """The whole live graph of one tenant. Never cut short.

    ``groups`` is sorted by label and target id, with Unassigned last. A
    group exists only when it has nodes.
    """

    groups: tuple[TopologyGroup, ...]
    nodes: Mapping[uuid.UUID, GroupedNode]
    edges: tuple[GroupedEdge, ...]
    asset_count: int


@dataclass(frozen=True, slots=True)
class TreePlace:
    """Something that can be opened: a group, or a node with nodes inside it."""

    target_id: uuid.UUID | None  #: The group; ``None`` is Unassigned.
    node_id: uuid.UUID | None = None  #: ``None`` is the top of the group.


@dataclass(frozen=True, slots=True)
class TreeNode:
    """One live node and its one place in the tree."""

    id: uuid.UUID
    kind: str
    name: str
    place: TreePlace
    parent_state: ParentState


@dataclass(frozen=True, slots=True)
class TreePart:
    """Some live nodes of one tenant, and all that they are inside of.

    The place of each node is right. ``children`` holds only nodes of this
    part, so a place may have more of them.
    """

    nodes: Mapping[uuid.UUID, TreeNode]
    children: Mapping[TreePlace, tuple[uuid.UUID, ...]]  #: Sorted by node id.
    #: Live containment edges that the tree does not show: more than one
    #: parent, a loop, or a parent in another group.
    other_containment: tuple[GroupedEdge, ...]


@dataclass(frozen=True, slots=True)
class _NodeRow:
    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class _Parents:
    state: ParentState
    ids: tuple[uuid.UUID, ...]

    @property
    def one(self) -> uuid.UUID | None:
        return self.ids[0] if self.state == "one" else None


_NO_PARENTS: Final = _Parents("none", ())


def live_node_conditions(
    tenant_id: uuid.UUID, node: type[GraphNode] | AliasedClass[GraphNode] = GraphNode
) -> tuple[sa.ColumnElement[bool], ...]:
    """Which rows of *node* are part of a live answer of the tenant."""
    return (
        node.tenant_id == tenant_id,
        node.last_seen.is_not(None),
        not_legacy_scope(node.source_scope),
    )


def edge_not_replaced() -> sa.ColumnElement[bool]:
    """Whether no operator replaced the ``graph_edge`` row with another one."""
    superseded_by = GraphEdge.properties["superseded_by"].as_string()
    return sa.func.coalesce(superseded_by, "") == ""


def live_edge_conditions(
    tenant_id: uuid.UUID, *, with_replaced: bool = False
) -> tuple[sa.ColumnElement[bool], ...]:
    """What makes a ``graph_edge`` row part of a live answer.

    It does not look at the two nodes: they must be live too. *with_replaced*
    keeps the edges that an operator replaced. Only an answer that marks them
    as replaced may ask for them.
    """
    live: tuple[sa.ColumnElement[bool], ...] = (
        GraphEdge.tenant_id == tenant_id,
        GraphEdge.last_seen.is_not(None),
    )
    if not with_replaced:
        live = (*live, edge_not_replaced())
    if get_settings().topology_estate_graph:
        return live
    return (
        *live,
        sa.or_(GraphEdge.source != "auto", GraphEdge.discovered_by != STITCH_DISCOVERED_BY),
    )


def is_replaced(edge_properties: Mapping[str, Any] | None) -> bool:
    """Whether an operator replaced the edge with another one."""
    return bool((edge_properties or {}).get("superseded_by"))


async def load_target_labels(session: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """Name of every target of the tenant by id, deleted targets included.

    A deleted target keeps its nodes, so its group still needs a name.
    """
    rows = await session.execute(
        sa.select(Target.id, Target.name).where(Target.tenant_id == tenant_id)
    )
    return {row.id: row.name for row in rows}


async def load_topology_grouping(session: AsyncSession, tenant_id: uuid.UUID) -> TopologyGrouping:
    """Read the tenant's live graph and group it. A failed read raises."""
    node_rows = await session.execute(
        sa.select(GraphNode.id, GraphNode.kind, GraphNode.name, GraphNode.target_id)
        .where(*live_node_conditions(tenant_id))
        .order_by(GraphNode.kind, GraphNode.name, GraphNode.id)
    )
    # After the nodes: the target of every node read above already exists.
    nodes = [_NodeRow(row.id, row.kind, row.name, row.target_id) for row in node_rows]
    labels = await load_target_labels(session, tenant_id)
    return _group(nodes, await _load_edges(session, tenant_id), labels)


async def load_tree_part(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    labels: Mapping[uuid.UUID, str],
    *starts: sa.Select[tuple[uuid.UUID]],
    limited: bool = False,
) -> TreePart:
    """Read where some nodes are in the tree. A failed read raises.

    Each of *starts* selects node ids. *labels* is what
    :func:`load_target_labels` gives. The place of a node depends on
    everything above it, because the parents may form a loop. So this reads
    the start nodes and all their parents, however many steps up.

    *limited* says that a view or a read scope limits the caller. A node that
    names a target without a label is then left out: it is on no visible target
    (:mod:`~meho_backplane.topology.visibility`). For any other caller it is in
    Unassigned.
    """
    contained = sa.and_(*live_edge_conditions(tenant_id), GraphEdge.kind.in_(CONTAINMENT_KINDS))
    first = sa.union(*starts).subquery()
    above = sa.select(first.c[0].label("id")).cte("above", recursive=True)
    # UNION drops ids it has already, so a loop comes to an end.
    above = above.union(
        sa.select(GraphEdge.to_node_id)
        .join(above, GraphEdge.from_node_id == above.c.id)
        .where(contained)
    )
    rows = await session.execute(
        sa.select(
            GraphNode.id,
            GraphNode.kind,
            GraphNode.name,
            GraphNode.target_id,
            GraphEdge.id.label("edge_id"),
            GraphEdge.to_node_id,
            GraphEdge.kind.label("edge_kind"),
        )
        .join(above, GraphNode.id == above.c.id)
        .outerjoin(GraphEdge, sa.and_(GraphEdge.from_node_id == GraphNode.id, contained))
        .where(*live_node_conditions(tenant_id))
        .order_by(GraphNode.id, GraphEdge.id)
    )
    nodes: dict[uuid.UUID, _NodeRow] = {}
    containment: list[GroupedEdge] = []
    for row in rows:
        if limited and row.target_id is not None and row.target_id not in labels:
            continue
        nodes[row.id] = _NodeRow(row.id, row.kind, row.name, row.target_id)
        if row.edge_id is not None:
            containment.append(
                GroupedEdge(row.edge_id, row.id, row.to_node_id, row.edge_kind, "containment")
            )
    return _tree(nodes.values(), containment, labels)


def nodes_in_group(
    tenant_id: uuid.UUID, target_id: uuid.UUID | None
) -> sa.Select[tuple[uuid.UUID]]:
    """Select the ids of one group's nodes; ``None`` is Unassigned."""
    if target_id is not None:
        in_group: sa.ColumnElement[bool] = GraphNode.target_id == target_id
    else:
        of_tenant = sa.select(Target.id).where(Target.tenant_id == tenant_id)
        in_group = sa.or_(GraphNode.target_id.is_(None), GraphNode.target_id.not_in(of_tenant))
    return sa.select(GraphNode.id).where(*live_node_conditions(tenant_id), in_group)


async def _load_edges(session: AsyncSession, tenant_id: uuid.UUID) -> list[GroupedEdge]:
    """The tenant's live edges, also those with an end that is not a live node."""
    stmt = sa.select(
        GraphEdge.id,
        GraphEdge.from_node_id,
        GraphEdge.to_node_id,
        GraphEdge.kind,
    ).where(*live_edge_conditions(tenant_id))
    return [
        GroupedEdge(
            row.id,
            row.from_node_id,
            row.to_node_id,
            row.kind,
            relation_class_for(row.kind) or "unknown",
        )
        for row in await session.execute(stmt.order_by(GraphEdge.id))
    ]


def _group(
    rows: list[_NodeRow], all_edges: list[GroupedEdge], labels: Mapping[uuid.UUID, str]
) -> TopologyGrouping:
    live = {row.id for row in rows}
    edges = [e for e in all_edges if e.from_node_id in live and e.to_node_id in live]
    hosts: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for edge in edges:
        if edge.relation_class == "placement":
            hosts[edge.from_node_id].add(edge.to_node_id)
    parents = _find_parents(live, all_edges)
    asset_of = assets_by_node(live, edges)

    nodes: dict[uuid.UUID, GroupedNode] = {}
    for row in rows:
        found = parents.get(row.id, _NO_PARENTS)
        nodes[row.id] = GroupedNode(
            id=row.id,
            kind=row.kind,
            name=row.name,
            target_id=row.target_id if row.target_id in labels else None,
            asset_id=asset_of[row.id],
            parent_id=found.one,
            parent_state=found.state,
            parent_ids=found.ids,
            host_ids=tuple(sorted(hosts.get(row.id, ()))),
        )
    return TopologyGrouping(
        groups=_groups(nodes.values(), labels),
        nodes=nodes,
        edges=tuple(edges),
        asset_count=len(set(asset_of.values())),
    )


def _tree(
    rows: Collection[_NodeRow], containment: list[GroupedEdge], labels: Mapping[uuid.UUID, str]
) -> TreePart:
    """Give each of *rows* its place. The rows are in the order of their id."""
    group_of = {row.id: row.target_id if row.target_id in labels else None for row in rows}
    parents = _find_parents(group_of.keys(), containment)

    nodes: dict[uuid.UUID, TreeNode] = {}
    children: dict[TreePlace, list[uuid.UUID]] = defaultdict(list)
    for row in rows:
        found = parents.get(row.id, _NO_PARENTS)
        group = group_of[row.id]
        inside = found.one if found.one and group_of[found.one] == group else None
        place = TreePlace(group, inside)
        nodes[row.id] = TreeNode(row.id, row.kind, row.name, place, found.state)
        children[place].append(row.id)
    return TreePart(
        nodes=nodes,
        children={place: tuple(ids) for place, ids in children.items()},
        other_containment=tuple(
            edge
            for edge in containment
            if edge.from_node_id in nodes
            and edge.to_node_id in nodes
            and nodes[edge.from_node_id].place.node_id != edge.to_node_id
        ),
    )


def _find_parents(live: Set[uuid.UUID], edges: Iterable[GroupedEdge]) -> dict[uuid.UUID, _Parents]:
    """The parents of each node that has a containment edge; the others have none."""
    stated: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for edge in edges:
        if edge.relation_class == "containment" and edge.from_node_id in live:
            found = stated[edge.from_node_id]  # Stays empty when no parent is live.
            if edge.to_node_id in live:
                found.add(edge.to_node_id)
    in_loop = _nodes_in_a_loop({n: next(iter(p)) for n, p in stated.items() if len(p) == 1})

    def state(node_id: uuid.UUID, found: set[uuid.UUID]) -> ParentState:
        if node_id in in_loop:
            return "loop"
        return "missing" if not found else "one" if len(found) == 1 else "many"

    return {n: _Parents(state(n, found), tuple(sorted(found))) for n, found in stated.items()}


def _groups(
    nodes: Iterable[GroupedNode], labels: Mapping[uuid.UUID, str]
) -> tuple[TopologyGroup, ...]:
    members: dict[uuid.UUID | None, list[GroupedNode]] = defaultdict(list)
    for node in nodes:
        members[node.target_id].append(node)
    groups = [
        TopologyGroup(
            target_id=target_id,
            label=UNASSIGNED_LABEL if target_id is None else labels[target_id],
            target_node_ids=(
                ()
                if target_id is None
                else tuple(node.id for node in found if node.kind == "target")
            ),
            node_ids=tuple(node.id for node in found),
            asset_count=len({node.asset_id for node in found}),
        )
        for target_id, found in members.items()
    ]
    return tuple(sorted(groups, key=lambda g: (g.target_id is None, g.label, str(g.target_id))))


def _nodes_in_a_loop(only_parent: Mapping[uuid.UUID, uuid.UUID]) -> set[uuid.UUID]:
    """Nodes that come back to themselves when each step goes to the one parent."""
    in_loop: set[uuid.UUID] = set()
    done: set[uuid.UUID] = set()
    for start in only_parent:
        path: list[uuid.UUID] = []
        on_path: set[uuid.UUID] = set()
        node: uuid.UUID | None = start
        while node is not None and node not in done and node not in on_path:
            path.append(node)
            on_path.add(node)
            node = only_parent.get(node)
        if node is not None and node in on_path:
            in_loop.update(path[path.index(node) :])
        done |= on_path
    return in_loop


def assets_by_node(
    node_ids: Iterable[uuid.UUID], edges: Iterable[GroupedEdge]
) -> dict[uuid.UUID, uuid.UUID]:
    """Map each node to its asset: the lowest node id that ``same-as`` edges reach."""
    peers: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for edge in edges:
        if edge.kind == SAME_AS:
            peers[edge.from_node_id].add(edge.to_node_id)
            peers[edge.to_node_id].add(edge.from_node_id)
    asset_of: dict[uuid.UUID, uuid.UUID] = {}
    for asset_id in sorted(node_ids):
        todo = [asset_id]
        while todo:
            node = todo.pop()
            if node not in asset_of:
                asset_of[node] = asset_id
                todo.extend(peers.get(node, ()))
    return asset_of
