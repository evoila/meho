# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Deterministic cross-layer topology auto-stitching via ``graph_node_identity``.

Runs inside the same transaction as ``refresh_target_topology`` and
``upsert_observed_topology`` to correlate assets discovered by separate
targets/connectors into one connected estate graph.

Auto-stitching only matches on strong canonical identity keys:
``bios-uuid``, ``cloud-id``, ``serial``, ``mac``, and ``fqdn``.
Raw IP addresses are indexed in ``graph_node_identity`` for search/inspect
lookups, but an IP address alone NEVER stitches nodes across targets so
unrelated hosts behind shared NAT or overlapping private subnets are never
falsely joined.

Edge kinds produced:

* **Bare-metal underlay (``runs-on``):**
  - Hypervisor ``host``, ``node``, ``vm``, or ``target`` <-> physical server
    (``baremetal``, ``server``, or Hetzner Robot ``host``) ->
    ``guest --runs-on--> physical_server``.
* **Nested virtualization / VCF labs (``runs-on``):**
  - Inner ESXi ``host`` <-> outer vCenter ``vm`` sharing ``bios-uuid``,
    ``serial``, ``mac``, or ``fqdn`` -> ``host --runs-on--> vm``.
  - Appliance ``target`` (vCenter, NSX Manager, SDDC Manager, K8s cluster)
    <-> hosting ``vm`` sharing ``fqdn`` -> ``target --runs-on--> vm``.
  - K8s worker ``node`` or NSX ``edge-node`` <-> hypervisor ``vm`` sharing
    ``bios-uuid``, ``serial``, ``mac``, or ``fqdn`` -> ``node --runs-on--> vm``.
* **Cross-connector same physical asset (``same-as``):**
  - vCenter ESXi ``host`` <-> NSX ``HostNode`` (``host``) sharing
    ``bios-uuid``, ``serial``, ``mac``, or ``fqdn`` -> ``same-as``.
* **DNS resolution (``resolves-to``):**
  - ``dns-record`` <-> any live node sharing ``fqdn`` ->
    ``dns-record --resolves-to--> node``.

Safety guardrails:
* Never stitches two nodes belonging to the same ``target_id`` (intra-target
  edges belong to the connector itself).
* Never creates hairball cliques on shared addresses: an identity key
  that matches more than one peer node of the same kind inside the same
  target is treated as ambiguous and skipped.
* Never overwrites ``source='curated'`` operator assertions or clears
  operator conflict/supersede markers (``superseded_by``, ``conflicts_with``).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import (
    GraphEdge,
    GraphHistoryChangeKind,
    GraphNode,
    GraphNodeIdentity,
)
from meho_backplane.topology.history import edge_snapshot, record_edge_change

__all__ = [
    "STITCH_DISCOVERED_BY",
    "stitch_tenant_identities",
]

STITCH_DISCOVERED_BY: Final[str] = "stitcher"

#: Identity key priority (strongest hardware/UUID/FQDN matches only).
#: Raw IP addresses (both RFC1918 private IPs and shared NAT/egress public IPs)
#: are indexed in ``graph_node_identity`` for search/inspect lookups, but are
#: intentionally excluded from cross-target auto-stitching so unrelated hosts
#: behind a shared NAT or overlapping subnet are never falsely joined.
_KEY_PRIORITY: Final[dict[str, int]] = {
    "bios-uuid": 1,
    "cloud-id": 2,
    "serial": 3,
    "mac": 4,
    "fqdn": 5,
}

_STITCH_KEY_TYPES: Final[tuple[str, ...]] = tuple(_KEY_PRIORITY.keys())

#: Node ids or identity values per lookup. A statement lists them at most
#: twice, so it stays under the 32,767 bind parameters of a PostgreSQL statement.
_BATCH_SIZE: Final[int] = 10_000


def _batches[T](values: set[T]) -> list[list[T]]:
    """*values* in a fixed order, in batches of at most :data:`_BATCH_SIZE`."""
    ordered = sorted(values, key=str)
    return [ordered[i : i + _BATCH_SIZE] for i in range(0, len(ordered), _BATCH_SIZE)]


#: Kinds representing virtual guests / logical nodes that can run on a VM.
_GUEST_ON_VM_KINDS: Final[frozenset[str]] = frozenset(
    {"host", "node", "edge-node", "target", "gateway", "appliance"}
)

#: Kinds representing physical bare-metal servers (e.g. Hetzner Robot, iDRAC, iLO).
_PHYSICAL_SERVER_KINDS: Final[frozenset[str]] = frozenset({"baremetal", "server"})

#: Connector slugs that model physical bare-metal servers using ``kind='host'``.
_PHYSICAL_HOST_DISCOVERED_BY: Final[frozenset[str]] = frozenset(
    {"hetzner", "hetzner-robot", "hetzner_robot"}
)

#: Kinds that can run directly on a physical bare-metal server.
_HOST_ON_BAREMETAL_KINDS: Final[frozenset[str]] = frozenset(
    {"host", "node", "target", "vm", "gateway", "appliance"}
)

#: Load-balancer / firewall VIP & pool-member kinds that route traffic to compute nodes.
_LB_FRONTEND_KINDS: Final[frozenset[str]] = frozenset(
    {"virtual-service", "pool-member", "load-balancer", "vip"}
)

#: Compute / workload kinds that back a VIP, security agent, or backup client.
_COMPUTE_ASSET_KINDS: Final[frozenset[str]] = frozenset({"vm", "host", "node", "edge-node"})

#: Endpoint security / EDR agent kinds (e.g. CrowdStrike Falcon host).
_SECURITY_AGENT_KINDS: Final[frozenset[str]] = frozenset({"security-agent", "endpoint"})

#: Backup / data-protection client kinds (e.g. Dell NetWorker client).
_BACKUP_CLIENT_KINDS: Final[frozenset[str]] = frozenset({"backup-client"})


def _is_physical_server(node: GraphNode) -> bool:
    """Return ``True`` if *node* represents a physical bare-metal server."""
    if node.kind in _PHYSICAL_SERVER_KINDS:
        return True
    if node.kind == "host":
        discovered_by = (node.discovered_by or "").strip().lower()
        if discovered_by in _PHYSICAL_HOST_DISCOVERED_BY:
            return True
    return False


def _decide_stitched_edge(
    a: GraphNode,
    b: GraphNode,
) -> tuple[uuid.UUID, uuid.UUID, str] | None:
    """Return ``(from_node_id, to_node_id, edge_kind)`` for a cross-target pair."""
    ak, bk = a.kind, b.kind

    # 1. DNS record resolves-to any concrete asset
    if ak == "dns-record" and bk != "dns-record":
        return (a.id, b.id, "resolves-to")
    if bk == "dns-record" and ak != "dns-record":
        return (b.id, a.id, "resolves-to")

    # 2. Bare-metal physical underlay (e.g. outer ESXi host running on Hetzner server)
    a_phys = _is_physical_server(a)
    b_phys = _is_physical_server(b)
    if b_phys and not a_phys and ak in _HOST_ON_BAREMETAL_KINDS:
        return (a.id, b.id, "runs-on")
    if a_phys and not b_phys and bk in _HOST_ON_BAREMETAL_KINDS:
        return (b.id, a.id, "runs-on")

    # 3. Nested hypervisor / appliance / K8s node / NSX edge running as a VM
    if bk == "vm" and ak in _GUEST_ON_VM_KINDS:
        return (a.id, b.id, "runs-on")
    if ak == "vm" and bk in _GUEST_ON_VM_KINDS:
        return (b.id, a.id, "runs-on")

    # 4. Load-balancer / firewall VIP or pool member routing to compute backends
    if ak in _LB_FRONTEND_KINDS and bk in _COMPUTE_ASSET_KINDS:
        return (a.id, b.id, "routes-through")
    if bk in _LB_FRONTEND_KINDS and ak in _COMPUTE_ASSET_KINDS:
        return (b.id, a.id, "routes-through")

    # 5. Endpoint security / EDR agent correlated to the same VM/host
    if ak in _SECURITY_AGENT_KINDS and bk in _COMPUTE_ASSET_KINDS:
        return (a.id, b.id, "same-as")
    if bk in _SECURITY_AGENT_KINDS and ak in _COMPUTE_ASSET_KINDS:
        return (b.id, a.id, "same-as")

    # 6. Backup client protecting a VM, host, or database
    if ak in _BACKUP_CLIENT_KINDS and bk in (*_COMPUTE_ASSET_KINDS, "database"):
        return (a.id, b.id, "protects")
    if bk in _BACKUP_CLIENT_KINDS and ak in (*_COMPUTE_ASSET_KINDS, "database"):
        return (b.id, a.id, "protects")

    # 7. Same asset seen by two different controllers (e.g. vCenter host <-> NSX HostNode)
    if ak == bk and ak in ("host", "vm", "node", "edge-node", "baremetal", "server"):
        # Canonical direction by node UUID to avoid duplicate opposite edges
        if str(a.id) < str(b.id):
            return (a.id, b.id, "same-as")
        return (b.id, a.id, "same-as")

    # 8. Target node matching a discovered host or controller appliance
    # (e.g. SDDC Manager discovering vCenter / NSX Manager appliance that is also a Target)
    if ak == "target" and bk in ("host", "node", "appliance", "gateway"):
        return (a.id, b.id, "same-as")
    if bk == "target" and ak in ("host", "node", "appliance", "gateway"):
        return (b.id, a.id, "same-as")

    return None


_EdgeKey = tuple[uuid.UUID, uuid.UUID, str]
_Match = tuple[int, str, str]


async def _matching_identity_groups(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    updated_node_ids: set[uuid.UUID],
) -> dict[tuple[str, str], set[uuid.UUID]]:
    """Node IDs of the tenant by each stitchable identity the updated nodes carry."""
    key_values_by_type: dict[str, set[str]] = defaultdict(set)
    for batch in _batches(updated_node_ids):
        updated_identities = (
            await session.execute(
                select(GraphNodeIdentity).where(
                    GraphNodeIdentity.tenant_id == tenant_id,
                    GraphNodeIdentity.node_id.in_(batch),
                    GraphNodeIdentity.key_type.in_(_STITCH_KEY_TYPES),
                )
            )
        ).scalars()
        for ident_row in updated_identities:
            key_values_by_type[ident_row.key_type].add(ident_row.key_value)
    if not key_values_by_type:
        return {}
    nodes_by_key: dict[tuple[str, str], set[uuid.UUID]] = defaultdict(set)
    for kt, vals in key_values_by_type.items():
        for value_batch in _batches(vals):
            matching = (
                await session.execute(
                    select(GraphNodeIdentity).where(
                        GraphNodeIdentity.tenant_id == tenant_id,
                        GraphNodeIdentity.key_type == kt,
                        GraphNodeIdentity.key_value.in_(value_batch),
                    )
                )
            ).scalars()
            for ident in matching:
                nodes_by_key[(ident.key_type, ident.key_value)].add(ident.node_id)
    return nodes_by_key


async def _live_candidate_nodes(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_ids: set[uuid.UUID],
) -> dict[uuid.UUID, GraphNode]:
    """Live, non-``legacy:`` nodes of *node_ids*."""
    nodes: dict[uuid.UUID, GraphNode] = {}
    for batch in _batches(node_ids):
        rows = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.id.in_(batch),
                    GraphNode.last_seen.is_not(None),
                    or_(
                        GraphNode.source_scope.is_(None),
                        GraphNode.source_scope.not_like("legacy:%"),
                    ),
                )
            )
        ).scalars()
        nodes.update((n.id, n) for n in rows)
    return nodes


def _may_stitch(a: GraphNode, b: GraphNode, updated_node_ids: set[uuid.UUID]) -> bool:
    """Only across different targets (or distinct scopes), and touching an updated node."""
    same_source = a.target_id == b.target_id and (
        a.target_id is not None or a.source_scope == b.source_scope
    )
    return not same_source and (a.id in updated_node_ids or b.id in updated_node_ids)


def _desired_edges(
    nodes_by_key: dict[tuple[str, str], set[uuid.UUID]],
    node_map: dict[uuid.UUID, GraphNode],
    updated_node_ids: set[uuid.UUID],
) -> dict[_EdgeKey, _Match]:
    """The best stitched edge per ``(from_id, to_id, kind)``, by key priority."""
    desired: dict[_EdgeKey, _Match] = {}
    for (key_type, key_value), nids in nodes_by_key.items():
        group_nodes = [node_map[nid] for nid in nids if nid in node_map]
        if len(group_nodes) < 2:
            continue
        # Ambiguity guard: if more than one node of the same kind within the
        # same target claims this key (e.g. a shared NAT/VIP IP), skip it.
        per_target_kind: dict[tuple[uuid.UUID | None, str], int] = defaultdict(int)
        for node in group_nodes:
            per_target_kind[(node.target_id, node.kind)] += 1
        if any(count > 1 for count in per_target_kind.values()):
            continue
        prio = _KEY_PRIORITY.get(key_type, 99)
        for i, node_a in enumerate(group_nodes):
            for node_b in group_nodes[i + 1 :]:
                if not _may_stitch(node_a, node_b, updated_node_ids):
                    continue
                decided = _decide_stitched_edge(node_a, node_b)
                if decided is None:
                    continue
                prev = desired.get(decided)
                if prev is None or prio < prev[0]:
                    desired[decided] = (prio, key_type, key_value)
    return desired


async def _existing_edges(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    updated_node_ids: set[uuid.UUID],
) -> dict[_EdgeKey, GraphEdge]:
    """Edges touching *updated_node_ids*, by ``(from_id, to_id, kind)``."""
    edges: dict[_EdgeKey, GraphEdge] = {}
    for batch in _batches(updated_node_ids):
        rows = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    or_(
                        GraphEdge.from_node_id.in_(batch),
                        GraphEdge.to_node_id.in_(batch),
                    ),
                )
            )
        ).scalars()
        edges.update(((e.from_node_id, e.to_node_id, e.kind), e) for e in rows)
    return edges


def _add_stitched_edge(
    session: AsyncSession,
    *,
    key: _EdgeKey,
    props: dict[str, Any],
    tenant_id: uuid.UUID,
    now: datetime,
    audit_id: uuid.UUID,
) -> None:
    from_id, to_id, edge_kind = key
    new_edge = GraphEdge(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        from_node_id=from_id,
        to_node_id=to_id,
        kind=edge_kind,
        source="auto",
        properties=props,
        discovered_by=STITCH_DISCOVERED_BY,
        first_seen=now,
        last_seen=now,
    )
    session.add(new_edge)
    record_edge_change(
        session,
        edge_id=new_edge.id,
        tenant_id=tenant_id,
        change_kind=GraphHistoryChangeKind.CREATED,
        before=None,
        after=edge_snapshot(new_edge),
        valid_from=now,
        audit_id=audit_id,
    )


def _refresh_stitched_edge(
    session: AsyncSession,
    *,
    edge_row: GraphEdge,
    props: dict[str, Any],
    tenant_id: uuid.UUID,
    now: datetime,
    audit_id: uuid.UUID,
) -> bool:
    """Apply a stitch to an existing edge; ``True`` when it wrote a change."""
    if edge_row.source == "curated":
        edge_row.last_seen = now
        return False
    if edge_row.discovered_by != STITCH_DISCOVERED_BY and edge_row.last_seen is not None:
        # A connector or a link reports this edge: it keeps the edge, its
        # properties and its history. The stitcher takes over an edge of
        # this pair only after its owner stopped reporting it.
        return False
    existing_props = dict(edge_row.properties or {})
    if existing_props.get("superseded_by"):
        # Operator superseded this auto edge via a curated annotation:
        # keep its operator-superseded properties untouched and never
        # clear ``superseded_by`` or revive a removed superseded edge.
        if edge_row.last_seen is not None:
            edge_row.last_seen = now
        return False
    if edge_row.discovered_by == STITCH_DISCOVERED_BY:
        base_props = existing_props
    else:
        # Taking over a removed edge of another owner: only the
        # operator's conflict mark stays from the old properties.
        base_props = {
            key: value for key, value in existing_props.items() if key == "conflicts_with"
        }
    merged_props = {**base_props, **props}
    was_removed = edge_row.last_seen is None
    changed = was_removed or existing_props != merged_props
    prior = edge_snapshot(edge_row) if changed else None
    edge_row.last_seen = now
    if not changed:
        return False
    edge_row.properties = merged_props
    edge_row.discovered_by = STITCH_DISCOVERED_BY
    record_edge_change(
        session,
        edge_id=edge_row.id,
        tenant_id=tenant_id,
        change_kind=(
            GraphHistoryChangeKind.CREATED if was_removed else GraphHistoryChangeKind.UPDATED
        ),
        before=prior,
        after=edge_snapshot(edge_row),
        valid_from=now,
        audit_id=audit_id,
    )
    return True


def _prune_stitched_edges(
    session: AsyncSession,
    *,
    existing_map: dict[_EdgeKey, GraphEdge],
    desired: dict[_EdgeKey, _Match],
    tenant_id: uuid.UUID,
    now: datetime,
    audit_id: uuid.UUID,
) -> int:
    """Mark gone the live stitched edges no shared identity backs any more."""
    removed = 0
    for key, edge_row in existing_map.items():
        if key in desired:
            continue
        if (
            edge_row.source != "auto"
            or edge_row.discovered_by != STITCH_DISCOVERED_BY
            or edge_row.last_seen is None
        ):
            continue
        prior = edge_snapshot(edge_row)
        edge_row.last_seen = None
        record_edge_change(
            session,
            edge_id=edge_row.id,
            tenant_id=tenant_id,
            change_kind=GraphHistoryChangeKind.REMOVED,
            before=prior,
            after=None,
            valid_from=now,
            audit_id=audit_id,
        )
        removed += 1
    return removed


async def stitch_tenant_identities(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    updated_node_ids: set[uuid.UUID],
    now: datetime,
    audit_id: uuid.UUID,
    prune_stale: bool = False,
) -> tuple[int, int, int]:
    """Correlate *updated_node_ids* with peer live nodes across targets.

    When *prune_stale* is ``True`` (used during full target refreshes), any
    live auto-stitched edge touching *updated_node_ids* that is no longer
    backed by a shared canonical identity is soft-deleted. The stitcher
    never changes an edge a connector or a link reports.

    Returns ``(added, updated, removed)`` counts for stitched edges.
    """
    if not updated_node_ids:
        return 0, 0, 0

    nodes_by_key = await _matching_identity_groups(session, tenant_id, updated_node_ids)
    candidate_ids = set().union(*nodes_by_key.values()) if nodes_by_key else set()
    desired: dict[_EdgeKey, _Match] = {}
    if len(candidate_ids) >= 2:
        node_map = await _live_candidate_nodes(session, tenant_id, candidate_ids)
        desired = _desired_edges(nodes_by_key, node_map, updated_node_ids)

    if not desired and not prune_stale:
        return 0, 0, 0

    existing_map = await _existing_edges(session, tenant_id, updated_node_ids)
    added = updated = 0
    for key, (_prio, key_type, key_value) in desired.items():
        props: dict[str, Any] = {
            "stitched": True,
            "stitched_by": key_type,
            "matched_value": key_value,
        }
        edge_row = existing_map.get(key)
        if edge_row is None:
            _add_stitched_edge(
                session, key=key, props=props, tenant_id=tenant_id, now=now, audit_id=audit_id
            )
            added += 1
        elif _refresh_stitched_edge(
            session, edge_row=edge_row, props=props, tenant_id=tenant_id, now=now, audit_id=audit_id
        ):
            updated += 1

    removed = (
        _prune_stitched_edges(
            session,
            existing_map=existing_map,
            desired=desired,
            tenant_id=tenant_id,
            now=now,
            audit_id=audit_id,
        )
        if prune_stale
        else 0
    )
    return added, updated, removed
