# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reusable contract test assertions for connector ``TopologyHints`` snapshots.

Every connector — built-in in ``evoila/meho`` or external in ``meho-connectors`` —
can call :func:`assert_valid_topology_hints` inside its unit tests to lock in:

1. No duplicate ``(kind, name)`` nodes within a snapshot.
2. Every edge's endpoints exist in the snapshot's ``nodes`` set (no dangling edges).
3. No self-loop edges (``from == to``).
4. Optional check that the root ``kind='target'`` node is present.
5. Every node's canonical identity extraction runs cleanly without error.
"""

from __future__ import annotations

from meho_backplane.connectors.schemas import TopologyHints
from meho_backplane.topology.identity import extract_node_identities

__all__ = ["assert_valid_topology_hints"]


def assert_valid_topology_hints(
    hints: TopologyHints,
    *,
    require_target_root: bool = False,
    allow_dangling_edges: bool = False,
) -> None:
    """Assert structural & identity invariants on a connector's :class:`TopologyHints`."""
    seen_nodes: set[tuple[str, str]] = set()
    for node in hints.nodes:
        key = (node.kind, node.name)
        assert key not in seen_nodes, f"Duplicate NodeHint in TopologyHints: {key!r}"
        seen_nodes.add(key)
        # Ensure identity extraction succeeds cleanly on every emitted node.
        extract_node_identities(node)

    if require_target_root:
        assert any(k == "target" for k, _ in seen_nodes), (
            "Expected a root NodeHint(kind='target', ...) in TopologyHints"
        )

    seen_edges: set[tuple[str, str, str, str, str]] = set()
    for edge in hints.edges:
        ekey = (edge.from_kind, edge.from_name, edge.to_kind, edge.to_name, edge.kind)
        assert ekey not in seen_edges, f"Duplicate EdgeHint in TopologyHints: {ekey!r}"
        seen_edges.add(ekey)
        assert (edge.from_kind, edge.from_name) != (edge.to_kind, edge.to_name), (
            f"Self-loop EdgeHint is not allowed: {ekey!r}"
        )
        if not allow_dangling_edges:
            assert (edge.from_kind, edge.from_name) in seen_nodes, (
                f"EdgeHint source {(edge.from_kind, edge.from_name)!r} missing from nodes"
            )
            assert (edge.to_kind, edge.to_name) in seen_nodes, (
                f"EdgeHint destination {(edge.to_kind, edge.to_name)!r} missing from nodes"
            )
