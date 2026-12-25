# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Cut three pictures of 150 to 250 nodes out of the 10,000-node test estate.

The groups and parents come from the product's own rules
(:mod:`meho_backplane.topology.grouping`), so the nested scene is nested the
way the real map will be. A scene holds only names, kinds, health and links.

* ``flat`` -- 150 nodes, no boxes: things a person added, and what they need.
* ``dense`` -- 200 nodes and 1,900 links: ten clusters, all linked to all.
* ``nested`` -- 250 nodes in boxes up to five deep: two targets.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Callable
from typing import Any, Final

from tests.fixtures.topology_estate_10k import Estate

from meho_backplane.topology.evidence import relation_class_for
from meho_backplane.topology.grouping import GroupedEdge, TopologyGrouping, _group, _NodeRow

SCENES: Final = ("flat", "dense", "nested")
_MACHINES_PER_TARGET = 100

Scene = dict[str, Any]


def build_scene(estate: Estate, name: str) -> Scene:
    """Build one of :data:`SCENES`. Raises on any other name."""
    keep = _FILTERS[name](estate)
    grouping = _grouping(estate)
    health = {s["graph_node_id"]: s["last_state"] for s in estate.sensors}
    nodes: list[dict[str, Any]] = []
    parent_of: dict[uuid.UUID, uuid.UUID | None] = {}
    if name == "nested":
        for group in grouping.groups:
            if group.target_id and keep.intersection(group.node_ids):
                nodes.append(_node(group.target_id, group.label, "group", "none", None))
    for node in grouping.nodes.values():
        if node.id not in keep:
            continue
        parent = node.parent_id if node.parent_id in keep else None
        if parent is None and name == "nested":
            parent = node.target_id
        parent_of[node.id] = parent
        nodes.append(_node(node.id, node.name, node.kind, health.get(node.id, "none"), parent))
    edges = [
        {
            "id": str(edge.id),
            "from": str(edge.from_node_id),
            "to": str(edge.to_node_id),
            "kind": edge.kind,
        }
        for edge in grouping.edges
        # A box around a node already shows this link.
        if {edge.from_node_id, edge.to_node_id} <= keep
        and parent_of[edge.from_node_id] != edge.to_node_id
    ]
    return {"name": name, "complete": True, "nodes": nodes, "edges": edges}


def _node(
    node_id: uuid.UUID, name: str, kind: str, health: str, parent: uuid.UUID | None
) -> dict[str, Any]:
    return {
        "id": str(node_id),
        "name": name,
        "kind": kind,
        "health": health,
        "parent": str(parent) if parent else None,
    }


def _grouping(estate: Estate) -> TopologyGrouping:
    rows = [
        _NodeRow(n["id"], n["kind"], n["name"], n["target_id"])
        for n in estate.nodes
        if n["last_seen"] is not None
    ]
    edges = [
        GroupedEdge(
            e["id"],
            e["from_node_id"],
            e["to_node_id"],
            e["kind"],
            relation_class_for(e["kind"]) or "unknown",
        )
        for e in estate.edges
    ]
    return _group(rows, edges, {t["id"]: t["name"] for t in estate.targets})


def _flat(estate: Estate) -> set[uuid.UUID]:
    hosts = {n["id"] for n in estate.named("host-") if n["name"].endswith("-0")}
    cycles = {n["id"] for n in estate.named("cycle-")}
    added = estate.named("curated-")[: 150 - len(hosts) - len(cycles)]
    return hosts | cycles | {n["id"] for n in added}


def _dense(estate: Estate) -> set[uuid.UUID]:
    return {n["id"] for n in estate.named("dense-")[:200]}


def _nested(estate: Estate) -> set[uuid.UUID]:
    keep: set[uuid.UUID] = set()
    for target in estate.targets[:2]:
        live = [n for n in estate.nodes if n["target_id"] == target["id"] and n["last_seen"]]
        shared = [
            n["id"]
            for n in live
            if not n["name"].startswith(("vm-", "dense-", "stranded-", "cycle-"))
        ]
        machines = (n["id"] for n in live if n["name"].startswith("vm-"))
        # One place is for the box of the target itself.
        room = min(_MACHINES_PER_TARGET, 125 - 1 - len(shared))
        keep.update(shared, itertools.islice(machines, room))
    return keep


_FILTERS: Final[dict[str, Callable[[Estate], set[uuid.UUID]]]] = {
    "flat": _flat,
    "dense": _dense,
    "nested": _nested,
}
