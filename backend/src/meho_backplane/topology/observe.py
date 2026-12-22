# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Passive read-operation topology harvesting (non-destructive merge upsert).

Whenever an agent or operator runs a read operation through ``dispatch()``
(e.g. ``vmware.vm.list``, ``k8s.pod.list``, ``nsx.segment.list``), connectors
can register lightweight **read projectors** that turn the already-redacted
response payload into incremental :class:`~meho_backplane.connectors.schemas.TopologyHints`.

Unlike full ``refresh_target_topology`` sweeps:
* ``upsert_observed_topology`` **merges** new properties into existing auto
  nodes and **never soft-deletes** unseen sibling nodes.
* Curated nodes/edges are never overwritten (only ``last_seen`` bumps).
* Works even for Vault-backed targets where background schedulers have no
  user token, because the caller's own read just succeeded.
* Strictly fail-open: a projector error logs a warning and never affects the
  returned operation result.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphHistoryChangeKind,
    GraphNode,
    Target,
)
from meho_backplane.topology.history import (
    edge_snapshot,
    node_snapshot,
    record_edge_change,
    record_node_change,
)
from meho_backplane.topology.identity import (
    IdentityPair,
    extract_node_identities,
    sync_node_identities,
)
from meho_backplane.topology.identity_mode import read_identity_mode, scope_for_discovered_node
from meho_backplane.topology.stitch import stitch_tenant_identities

__all__ = [
    "ObserveResult",
    "ReadProjector",
    "build_target_root_hint",
    "clear_read_projectors_for_testing",
    "ensure_target_root_hint",
    "harvest_read_operation",
    "register_read_projector",
    "upsert_observed_topology",
]


def build_target_root_hint(target: Any) -> NodeHint:
    """Build the canonical ``kind='target'`` root :class:`NodeHint` for *target*."""
    props: dict[str, Any] = {}
    product = getattr(target, "product", None)
    if isinstance(product, str) and product.strip():
        props["product"] = product.strip()
    host = getattr(target, "host", None)
    if isinstance(host, str) and host.strip():
        props["host"] = host.strip()
    port = getattr(target, "port", None)
    if isinstance(port, int):
        props["port"] = port
    version = getattr(target, "version", None)
    if isinstance(version, str) and version.strip():
        props["version"] = version.strip()
    return NodeHint(kind="target", name=str(target.name), properties=props)


def ensure_target_root_hint(target: Any, hints: TopologyHints) -> TopologyHints:
    """Ensure *hints* includes the root ``kind='target'`` node for *target*."""
    target_name = getattr(target, "name", None)
    if not isinstance(target_name, str) or not target_name.strip():
        return hints
    if any(n.kind == "target" and n.name == target_name for n in hints.nodes):
        return hints
    return TopologyHints(
        nodes=(build_target_root_hint(target), *hints.nodes),
        edges=hints.edges,
        links=hints.links,
        discovered_at=hints.discovered_at,
    )


_log = structlog.get_logger(__name__)

ReadProjector = Callable[[Any, str, Any], TopologyHints | None]


@dataclass(frozen=True)
class ObserveResult:
    """Counts from one non-destructive observed-topology merge."""

    added_nodes: int = 0
    updated_nodes: int = 0
    added_edges: int = 0
    updated_edges: int = 0
    stitched_edges: int = 0
    truncated: bool = False
    dropped_nodes: int = 0


#: Registry keyed by ``(product_lower, op_id_prefix)`` -> projector callable.
_PROJECTORS: list[tuple[str, str, ReadProjector]] = []


def register_read_projector(
    product: str,
    op_id_prefix: str,
    projector: ReadProjector,
) -> None:
    """Register a passive read projector for *(product, op_id_prefix)*."""
    key = (product.strip().lower(), op_id_prefix.strip().lower())
    for idx, (existing_prod, existing_prefix, existing_fn) in enumerate(_PROJECTORS):
        if (existing_prod, existing_prefix) == key and existing_fn is projector:
            return
        if (existing_prod, existing_prefix) == key:
            _PROJECTORS[idx] = (key[0], key[1], projector)
            return
    _PROJECTORS.append((key[0], key[1], projector))


def clear_read_projectors_for_testing() -> None:
    """Reset the module-level read-projector registry (tests only)."""
    _PROJECTORS.clear()


def _matching_projectors(product: str, op_id: str) -> list[ReadProjector]:
    prod_l = product.strip().lower()
    op_l = op_id.strip().lower()
    return [
        fn
        for reg_prod, reg_prefix, fn in _PROJECTORS
        if (reg_prod == "*" or reg_prod == prod_l)
        and (not reg_prefix or op_l == reg_prefix or op_l.startswith(f"{reg_prefix}."))
    ]


#: Reserved conflict/supersession keys owned by full reconcile, never overwritten
#: by passive observation payloads.
_RESERVED_MARKER_KEYS: tuple[str, ...] = ("superseded_by", "conflicts_with")

#: Hard cap on distinct nodes processed in a single passive read harvest so
#: huge list responses never stall ``call_operation`` or exceed SQLite bind limits.
_MAX_OBSERVED_NODES: int = 500


def _strip_reserved(properties: dict[str, Any]) -> dict[str, Any]:
    """Strip reserved reconcile markers and hide any secret-named fields."""
    from meho_backplane.operations._secret_values import hide_secret_values

    cleaned = {k: v for k, v in properties.items() if k not in _RESERVED_MARKER_KEYS}
    sanitized = hide_secret_values("", cleaned)
    return sanitized if isinstance(sanitized, dict) else cleaned


def _merge_properties(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for key, value in _strip_reserved(incoming).items():
        if value is not None:
            merged[key] = value
    return merged


async def upsert_observed_topology(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    target_id: uuid.UUID,
    discovered_by: str,
    hints: TopologyHints,
    audit_id: uuid.UUID,
    target_host: str | None = None,
) -> ObserveResult:
    """Merge *hints* into ``graph_node`` / ``graph_edge`` without soft-deleting."""
    if not hints.nodes and not hints.edges:
        return ObserveResult()

    scoped = await read_identity_mode(session, lock=True) == "scoped"
    now = hints.discovered_at or datetime.now(UTC)

    # Deduplicate incoming hints by (kind, name), merging properties & identities
    # and enforcing a per-harvest bound so large lists stay fast.
    node_hints: dict[tuple[str, str], NodeHint] = {}
    dropped_nodes = 0
    for nh in hints.nodes:
        key = (nh.kind, nh.name)
        existing = node_hints.get(key)
        if existing is None:
            if len(node_hints) >= _MAX_OBSERVED_NODES:
                dropped_nodes += 1
                continue
            node_hints[key] = nh
        else:
            merged_props = {**existing.properties, **nh.properties}
            seen_ids = {(i.key_type, i.key_value) for i in existing.identities}
            merged_ids = list(existing.identities)
            for ident in nh.identities:
                pair = (ident.key_type, ident.key_value)
                if pair not in seen_ids:
                    seen_ids.add(pair)
                    merged_ids.append(ident)
            node_hints[key] = NodeHint(
                kind=nh.kind,
                name=nh.name,
                properties=merged_props,
                identities=tuple(merged_ids),
            )

    if dropped_nodes:
        _log.warning(
            "topology_observe_truncated",
            tenant_id=str(tenant_id),
            target_id=str(target_id),
            discovered_by=discovered_by,
            cap=_MAX_OBSERVED_NODES,
            dropped_nodes=dropped_nodes,
        )

    if not node_hints:
        return ObserveResult()

    names = sorted({name for _kind, name in node_hints})
    kinds = sorted({kind for kind, _name in node_hints})

    existing_nodes = (
        (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.kind.in_(kinds),
                    GraphNode.name.in_(names),
                )
            )
        )
        .scalars()
        .all()
    )

    existing_by_key: dict[tuple[str, str], GraphNode] = {}
    for existing_node in existing_nodes:
        expected_scope = (
            scope_for_discovered_node(target_id, existing_node.kind) if scoped else None
        )
        if scoped and existing_node.source_scope != expected_scope:
            continue
        existing_by_key[(existing_node.kind, existing_node.name)] = existing_node

    added_nodes = updated_nodes = 0
    key_to_id: dict[tuple[str, str], uuid.UUID] = {}
    identities_by_node: dict[uuid.UUID, set[IdentityPair]] = {}

    for (kind, name), nh in node_hints.items():
        props = _strip_reserved(dict(nh.properties))
        node_row = existing_by_key.get((kind, name))
        if node_row is None:
            new_node = GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kind=kind,
                name=name,
                target_id=target_id,
                source="auto",
                properties=props,
                discovered_by=discovered_by,
                first_seen=now,
                last_seen=now,
                source_scope=scope_for_discovered_node(target_id, kind) if scoped else None,
                source_scope_provenance="refresh" if scoped else None,
            )
            session.add(new_node)
            record_node_change(
                session,
                node_id=new_node.id,
                tenant_id=tenant_id,
                change_kind=GraphHistoryChangeKind.CREATED,
                before=None,
                after=node_snapshot(new_node),
                valid_from=now,
                audit_id=audit_id,
            )
            key_to_id[(kind, name)] = new_node.id
            added_nodes += 1
            node_id = new_node.id
        else:
            key_to_id[(kind, name)] = node_row.id
            node_id = node_row.id
            if node_row.source == "curated":
                node_row.last_seen = now
            else:
                was_removed = node_row.last_seen is None
                merged_props = _merge_properties(dict(node_row.properties or {}), props)
                changed = was_removed or merged_props != dict(node_row.properties or {})
                before = node_snapshot(node_row) if changed else None
                node_row.last_seen = now
                if node_row.target_id is None:
                    node_row.target_id = target_id
                if changed:
                    node_row.properties = merged_props
                    node_row.discovered_by = discovered_by
                    record_node_change(
                        session,
                        node_id=node_row.id,
                        tenant_id=tenant_id,
                        change_kind=(
                            GraphHistoryChangeKind.CREATED
                            if was_removed
                            else GraphHistoryChangeKind.UPDATED
                        ),
                        before=before,
                        after=node_snapshot(node_row),
                        valid_from=now,
                        audit_id=audit_id,
                    )
                    updated_nodes += 1

        extracted = extract_node_identities(
            nh,
            target_host=target_host if kind == "target" else None,
        )
        if extracted:
            identities_by_node[node_id] = extracted

    await session.flush()

    if identities_by_node:
        await sync_node_identities(
            session,
            tenant_id=tenant_id,
            node_identities=identities_by_node,
            now=now,
            prune_missing=False,
        )

    # Upsert edges whose endpoints are present in key_to_id
    added_edges = updated_edges = 0
    if hints.edges and key_to_id:
        node_ids = set(key_to_id.values())
        existing_edges = (
            (
                await session.execute(
                    select(GraphEdge).where(
                        GraphEdge.tenant_id == tenant_id,
                        GraphEdge.from_node_id.in_(node_ids),
                        GraphEdge.to_node_id.in_(node_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        edge_map: dict[tuple[uuid.UUID, uuid.UUID, str], GraphEdge] = {
            (e.from_node_id, e.to_node_id, e.kind): e for e in existing_edges
        }
        seen_edge_keys: set[tuple[uuid.UUID, uuid.UUID, str]] = set()
        for eh in hints.edges:
            from_id = key_to_id.get((eh.from_kind, eh.from_name))
            to_id = key_to_id.get((eh.to_kind, eh.to_name))
            if from_id is None or to_id is None or from_id == to_id:
                continue
            ek = (from_id, to_id, eh.kind)
            if ek in seen_edge_keys:
                continue
            seen_edge_keys.add(ek)
            props = _strip_reserved(dict(eh.properties))
            edge_row = edge_map.get(ek)
            if edge_row is None:
                new_edge = GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    from_node_id=from_id,
                    to_node_id=to_id,
                    kind=eh.kind,
                    source="auto",
                    properties=props,
                    discovered_by=discovered_by,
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
                added_edges += 1
            elif edge_row.source == "curated":
                edge_row.last_seen = now
            else:
                was_removed = edge_row.last_seen is None
                merged_props = _merge_properties(dict(edge_row.properties or {}), props)
                changed = was_removed or merged_props != dict(edge_row.properties or {})
                before = edge_snapshot(edge_row) if changed else None
                edge_row.last_seen = now
                if changed:
                    edge_row.properties = merged_props
                    edge_row.discovered_by = discovered_by
                    record_edge_change(
                        session,
                        edge_id=edge_row.id,
                        tenant_id=tenant_id,
                        change_kind=(
                            GraphHistoryChangeKind.CREATED
                            if was_removed
                            else GraphHistoryChangeKind.UPDATED
                        ),
                        before=before,
                        after=edge_snapshot(edge_row),
                        valid_from=now,
                        audit_id=audit_id,
                    )
                    updated_edges += 1

    stitched_added, stitched_updated, _ = await stitch_tenant_identities(
        session,
        tenant_id=tenant_id,
        updated_node_ids=set(identities_by_node.keys()),
        now=now,
        audit_id=audit_id,
    )

    return ObserveResult(
        added_nodes=added_nodes,
        updated_nodes=updated_nodes,
        added_edges=added_edges,
        updated_edges=updated_edges,
        stitched_edges=stitched_added + stitched_updated,
        truncated=dropped_nodes > 0,
        dropped_nodes=dropped_nodes,
    )


async def _registered_target_address(
    session: AsyncSession, tenant_id: uuid.UUID, target_id: uuid.UUID
) -> str | None:
    """The address stored on the target row; a one-call address override never counts."""
    stored = await session.get(Target, target_id)
    if stored is None or stored.tenant_id != tenant_id:
        return None
    address = stored.fqdn or stored.host
    return address if isinstance(address, str) and address else None


async def harvest_read_operation(
    *,
    operator: Operator,
    target: Any,
    op_id: str,
    payload: Any,
    audit_id: uuid.UUID,
) -> ObserveResult | None:
    """Run matching read projectors for a completed read op (fail-open)."""
    if target is None or payload is None:
        return None
    target_id = getattr(target, "id", None)
    product = getattr(target, "product", None)
    if not isinstance(target_id, uuid.UUID) or not isinstance(product, str) or not product:
        return None
    projectors = _matching_projectors(product, op_id)
    if not projectors:
        return None

    combined_nodes: list[NodeHint] = []
    combined_edges: list[EdgeHint] = []
    for projector in projectors:
        try:
            projected = projector(target, op_id, payload)
        except Exception:
            _log.warning(
                "topology_read_projector_failed",
                product=product,
                op_id=op_id,
                exc_info=True,
            )
            continue
        if projected is not None:
            combined_nodes.extend(projected.nodes)
            combined_edges.extend(projected.edges)

    if not combined_nodes and not combined_edges:
        return None

    hints = TopologyHints(
        nodes=tuple(combined_nodes),
        edges=tuple(combined_edges),
        discovered_at=datetime.now(UTC),
    )
    try:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            return await upsert_observed_topology(
                session,
                tenant_id=operator.tenant_id,
                target_id=target_id,
                discovered_by=product,
                hints=hints,
                audit_id=audit_id,
                target_host=await _registered_target_address(
                    session, operator.tenant_id, target_id
                ),
            )
    except Exception:
        _log.warning(
            "topology_read_harvest_commit_failed",
            product=product,
            op_id=op_id,
            target_id=str(target_id),
            exc_info=True,
        )
        return None
