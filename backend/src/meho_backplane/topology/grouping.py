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

Rows that are not part of a live answer are left out: rows of another
tenant, ``legacy:`` nodes, nodes and edges the latest refresh no longer
reported, edges an operator replaced (``superseded_by``), and, with
``TOPOLOGY_ESTATE_GRAPH`` off, the edges the stitcher made.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.settings import get_settings
from meho_backplane.topology.evidence import RelationClass, relation_class_for
from meho_backplane.topology.identity_mode import not_legacy_scope
from meho_backplane.topology.stitch import STITCH_DISCOVERED_BY

__all__ = [
    "SAME_AS",
    "UNASSIGNED_LABEL",
    "GroupedEdge",
    "GroupedNode",
    "ParentState",
    "TopologyGroup",
    "TopologyGrouping",
    "assets_by_node",
    "is_replaced",
    "live_edge_conditions",
    "live_node_conditions",
    "load_target_labels",
    "load_topology_grouping",
]

#: Label of the group for nodes without a target. Tell the group by
#: ``target_id is None``: a target may have this name too.
UNASSIGNED_LABEL: Final[str] = "Unassigned"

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
class _NodeRow:
    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None


def live_node_conditions(
    tenant_id: uuid.UUID, node: type[GraphNode] | AliasedClass[GraphNode] = GraphNode
) -> tuple[sa.ColumnElement[bool], ...]:
    """Which rows of *node* are part of a live answer of the tenant."""
    return (
        node.tenant_id == tenant_id,
        node.last_seen.is_not(None),
        not_legacy_scope(node.source_scope),
    )


def live_edge_conditions(tenant_id: uuid.UUID) -> tuple[sa.ColumnElement[bool], ...]:
    """Which edges are part of a live answer, apart from :func:`is_replaced`."""
    live = (GraphEdge.tenant_id == tenant_id, GraphEdge.last_seen.is_not(None))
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


async def _load_edges(session: AsyncSession, tenant_id: uuid.UUID) -> list[GroupedEdge]:
    """The tenant's live edges, also those with an end that is not a live node."""
    stmt = sa.select(
        GraphEdge.id,
        GraphEdge.from_node_id,
        GraphEdge.to_node_id,
        GraphEdge.kind,
        GraphEdge.properties,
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
        if not is_replaced(row.properties)
    ]


def _group(
    rows: list[_NodeRow], all_edges: list[GroupedEdge], labels: Mapping[uuid.UUID, str]
) -> TopologyGrouping:
    live = {row.id for row in rows}
    parents: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    hosts: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    lost_parent: set[uuid.UUID] = set()
    edges: list[GroupedEdge] = []
    for edge in all_edges:
        if edge.from_node_id not in live or edge.to_node_id not in live:
            if edge.relation_class == "containment":
                lost_parent.add(edge.from_node_id)
            continue
        edges.append(edge)
        if edge.relation_class == "containment":
            parents[edge.from_node_id].add(edge.to_node_id)
        elif edge.relation_class == "placement":
            hosts[edge.from_node_id].add(edge.to_node_id)

    only_parent = {nid: next(iter(found)) for nid, found in parents.items() if len(found) == 1}
    in_loop = _nodes_in_a_loop(only_parent)
    asset_of = assets_by_node(live, edges)

    def parent_state(node_id: uuid.UUID) -> ParentState:
        if node_id in in_loop:
            return "loop"
        if node_id in only_parent:
            return "one"
        if node_id in parents:
            return "many"
        return "missing" if node_id in lost_parent else "none"

    nodes: dict[uuid.UUID, GroupedNode] = {}
    for row in rows:
        state = parent_state(row.id)
        nodes[row.id] = GroupedNode(
            id=row.id,
            kind=row.kind,
            name=row.name,
            target_id=row.target_id if row.target_id in labels else None,
            asset_id=asset_of[row.id],
            parent_id=only_parent[row.id] if state == "one" else None,
            parent_state=state,
            parent_ids=tuple(sorted(parents.get(row.id, ()))),
            host_ids=tuple(sorted(hosts.get(row.id, ()))),
        )
    return TopologyGrouping(
        groups=_groups(nodes.values(), labels),
        nodes=nodes,
        edges=tuple(edges),
        asset_count=len(set(asset_of.values())),
    )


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
