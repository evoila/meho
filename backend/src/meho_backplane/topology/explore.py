# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Agent-native topology exploration: ``search``, ``inspect``, and ``impact``.

Extends the core recursive-CTE traversal verbs in ``topology/query.py`` with
three high-leverage investigative primitives that let an agent (or operator UI)
start from *any* clue — an IP address, a BIOS UUID, a partial VM name, a
degraded sensor, or a target — and immediately get full resource details,
attached live sensors, and cross-layer blast radius.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, GraphNodeIdentity, Target
from meho_backplane.topology.health import (
    NodeHealth,
    compute_propagated_health,
    load_tenant_node_health,
)
from meho_backplane.topology.identity import normalize_identity
from meho_backplane.topology.resolvers import AmbiguousNodeError, NodeNotFoundError, resolve_node

__all__ = [
    "analyze_impact",
    "compute_estate_health",
    "inspect_node",
    "search_nodes",
]

#: Maximum number of IDs per SQL ``IN (...)`` batch so PostgreSQL's 32,767
#: bind-parameter ceiling can never be exceeded on large tenants.
_SQL_IN_CHUNK_SIZE: Final[int] = 500

#: Identity key types normalized during free-text/identifier lookup.
_LOOKUP_KEY_TYPES: Final[tuple[str, ...]] = (
    "ip",
    "fqdn",
    "mac",
    "bios-uuid",
    "serial",
    "cloud-id",
    "moid",
)


def _chunked_ids(
    ids: Collection[uuid.UUID],
    *,
    chunk_size: int = _SQL_IN_CHUNK_SIZE,
) -> list[list[uuid.UUID]]:
    """Split *ids* into deterministic chunks of at most *chunk_size*."""
    ordered = list(ids)
    if not ordered:
        return []
    return [ordered[i : i + chunk_size] for i in range(0, len(ordered), chunk_size)]


async def _load_identities_for_nodes(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, list[dict[str, str]]]:
    """Load canonical identities for *node_ids* in bounded SQL ``IN`` chunks."""
    idents_by_node: dict[uuid.UUID, list[dict[str, str]]] = defaultdict(list)
    for chunk in _chunked_ids(node_ids):
        rows = (
            (
                await session.execute(
                    select(GraphNodeIdentity).where(
                        GraphNodeIdentity.tenant_id == tenant_id,
                        GraphNodeIdentity.node_id.in_(chunk),
                    )
                )
            )
            .scalars()
            .all()
        )
        for ident in rows:
            idents_by_node[ident.node_id].append(
                {"key_type": ident.key_type, "key_value": ident.key_value}
            )
    return idents_by_node


async def _load_nodes_by_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_ids: Collection[uuid.UUID],
    *,
    include_stale: bool = True,
    exclude_legacy: bool = False,
    target_id: uuid.UUID | None = None,
    kind: str | None = None,
) -> list[GraphNode]:
    """Load :class:`GraphNode` rows for *node_ids* in bounded SQL ``IN`` chunks."""
    out: list[GraphNode] = []
    for chunk in _chunked_ids(node_ids):
        stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.id.in_(chunk),
        )
        if not include_stale:
            stmt = stmt.where(GraphNode.last_seen.is_not(None))
        if exclude_legacy:
            stmt = stmt.where(
                or_(
                    GraphNode.source_scope.is_(None),
                    GraphNode.source_scope.not_like("legacy:%"),
                )
            )
        if target_id is not None:
            stmt = stmt.where(GraphNode.target_id == target_id)
        if kind:
            stmt = stmt.where(GraphNode.kind == kind)
        out.extend((await session.execute(stmt)).scalars().all())
    return out


async def _find_identity_matching_node_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    q_clean: str,
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Query ``graph_node_identity`` directly for exact and substring matches on *q_clean*."""
    candidate_vals = {q_clean}
    for kt in _LOOKUP_KEY_TYPES:
        norm = normalize_identity(kt, q_clean)
        if norm is not None:
            candidate_vals.add(norm[1])

    escaped_q = q_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = (
        await session.execute(
            select(GraphNodeIdentity.node_id, GraphNodeIdentity.key_value).where(
                GraphNodeIdentity.tenant_id == tenant_id,
                or_(
                    GraphNodeIdentity.key_value.in_(candidate_vals),
                    GraphNodeIdentity.key_value.ilike(f"%{escaped_q}%", escape="\\"),
                ),
            )
        )
    ).all()

    exact_ids: set[uuid.UUID] = set()
    sub_ids: set[uuid.UUID] = set()
    for node_id, key_value in rows:
        if key_value in candidate_vals:
            exact_ids.add(node_id)
        if q_clean in key_value:
            sub_ids.add(node_id)
    return exact_ids, sub_ids


async def compute_estate_health(
    session: AsyncSession,
    tenant_id: uuid.UUID,
) -> dict[uuid.UUID, NodeHealth]:
    """Compute direct + 4-hop propagated health consistently across all explore facets.

    Shared by :func:`search_nodes`, :func:`inspect_node`, and
    :func:`analyze_impact` so every facet sees identical 4-hop propagated
    health over the tenant's live non-superseded edges and live non-legacy nodes.
    """
    health_map = await load_tenant_node_health(session, tenant_id)
    if not health_map:
        return health_map
    name_rows = (
        await session.execute(
            select(GraphNode.id, GraphNode.name).where(
                GraphNode.tenant_id == tenant_id,
                GraphNode.last_seen.is_not(None),
                or_(
                    GraphNode.source_scope.is_(None),
                    GraphNode.source_scope.not_like("legacy:%"),
                ),
            )
        )
    ).all()
    node_names = {row.id: row.name for row in name_rows}
    live_edges = list(
        (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    GraphEdge.last_seen.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    active_edges = [
        edge
        for edge in live_edges
        if not (edge.properties or {}).get("superseded_by")
        and edge.from_node_id in node_names
        and edge.to_node_id in node_names
    ]
    return compute_propagated_health(health_map, active_edges, node_names)


def _property_matches(
    properties: dict[str, Any],
    *,
    q_lower: str | None,
    prop_key: str | None,
    prop_val_lower: str | None,
) -> bool:
    if prop_key:
        if prop_key not in properties:
            return False
        if prop_val_lower is not None:
            actual = properties.get(prop_key)
            if isinstance(actual, (list, dict)):
                if prop_val_lower not in json.dumps(actual, default=str).lower():
                    return False
            elif str(actual).lower() != prop_val_lower:
                return False
    if q_lower:
        blob = json.dumps(properties, default=str).lower()
        return q_lower in blob
    return True


async def search_nodes(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    q: str | None = None,
    kind: str | None = None,
    target_name: str | None = None,
    health: str | None = None,
    property_key: str | None = None,
    property_value: str | None = None,
    include_stale: bool = False,
    limit: int = 50,
    include_sensor_details: bool = False,
) -> dict[str, Any]:
    """Search topology nodes by name, identity (IP/MAC/FQDN/UUID), property, or health."""
    capped_limit = max(1, min(limit, 200))
    q_clean = q.strip().lower() if isinstance(q, str) and q.strip() else None
    kind_clean = kind.strip().lower() if isinstance(kind, str) and kind.strip() else None
    health_clean = health.strip().lower() if isinstance(health, str) and health.strip() else None
    prop_key_clean = (
        property_key.strip() if isinstance(property_key, str) and property_key.strip() else None
    )
    prop_val_clean = (
        property_value.strip().lower()
        if isinstance(property_value, str) and property_value.strip()
        else None
    )

    stmt = select(GraphNode).where(
        GraphNode.tenant_id == tenant_id,
        or_(
            GraphNode.source_scope.is_(None),
            GraphNode.source_scope.not_like("legacy:%"),
        ),
    )
    if not include_stale:
        stmt = stmt.where(GraphNode.last_seen.is_not(None))
    if kind_clean:
        stmt = stmt.where(GraphNode.kind == kind_clean)

    if target_name and target_name.strip():
        target_rows = (
            (
                await session.execute(
                    select(Target.id).where(
                        Target.tenant_id == tenant_id,
                        Target.name == target_name.strip(),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not target_rows:
            return {"nodes": [], "total_matched": 0, "truncated": False}
        stmt = stmt.where(GraphNode.target_id.in_(target_rows))

    all_nodes = list((await session.execute(stmt)).scalars().all())
    if not all_nodes:
        return {"nodes": [], "total_matched": 0, "truncated": False}

    # Query GraphNodeIdentity directly in SQL when a query string is provided
    # instead of passing all tenant node IDs into a single huge IN (...) clause.
    ident_exact_ids: set[uuid.UUID] = set()
    ident_sub_ids: set[uuid.UUID] = set()
    if q_clean:
        ident_exact_ids, ident_sub_ids = await _find_identity_matching_node_ids(
            session, tenant_id, q_clean
        )

    health_map = await compute_estate_health(session, tenant_id)

    matched: list[tuple[int, GraphNode]] = []
    for node in all_nodes:
        nh = health_map.get(node.id)
        eff_state = nh.effective_state if nh is not None else "none"
        if health_clean:
            if health_clean == "unhealthy":
                if eff_state not in ("critical", "warning"):
                    continue
            else:
                expected_health = "warning" if health_clean == "degraded" else health_clean
                if eff_state != expected_health:
                    continue

        props = dict(node.properties or {})
        if prop_key_clean and not _property_matches(
            props, q_lower=None, prop_key=prop_key_clean, prop_val_lower=prop_val_clean
        ):
            continue

        score = 10
        if q_clean:
            name_l = node.name.lower()
            if name_l == q_clean or node.id in ident_exact_ids:
                score = 1
            elif q_clean in name_l:
                score = 2
            elif node.id in ident_sub_ids:
                score = 3
            elif _property_matches(props, q_lower=q_clean, prop_key=None, prop_val_lower=None):
                score = 4
            else:
                continue

        matched.append((score, node))

    matched.sort(
        key=lambda item: (
            item[0],
            0
            if (health_map.get(item[1].id) and health_map[item[1].id].effective_state == "critical")
            else 1,
            item[1].kind,
            item[1].name.lower(),
        )
    )
    total = len(matched)
    page = matched[:capped_limit]
    page_ids = [node.id for _score, node in page]
    idents_by_node = await _load_identities_for_nodes(session, tenant_id, page_ids)

    rows: list[dict[str, Any]] = []
    for _score, node in page:
        nh = health_map.get(node.id)
        rows.append(
            {
                "id": str(node.id),
                "kind": node.kind,
                "name": node.name,
                "source": node.source,
                "discovered_by": node.discovered_by,
                "target_id": str(node.target_id) if node.target_id else None,
                "last_seen": node.last_seen.isoformat() if node.last_seen else None,
                "properties": dict(node.properties or {}),
                "identities": idents_by_node.get(node.id, []),
                "health": nh.to_dict(include_sensors=include_sensor_details)
                if nh is not None
                else NodeHealth(node.id).to_dict(include_sensors=include_sensor_details),
            }
        )
    return {
        "nodes": rows,
        "total_matched": total,
        "truncated": total > capped_limit,
    }


async def _resolve_node_or_identity(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    name_or_ident: str,
    *,
    kind: str | None = None,
    target_id: uuid.UUID | None = None,
) -> GraphNode:
    raw = name_or_ident.strip()

    # 1. Direct tenant-scoped UUID lookup FIRST so ambiguous names returned by
    # ``search`` (e.g. two ``default`` K8s namespaces) can be opened via ``id``.
    try:
        parsed_uuid = uuid.UUID(raw)
    except ValueError:
        parsed_uuid = None

    if parsed_uuid is not None:
        id_stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.id == parsed_uuid,
            GraphNode.last_seen.is_not(None),
            or_(
                GraphNode.source_scope.is_(None),
                GraphNode.source_scope.not_like("legacy:%"),
            ),
        )
        if target_id is not None:
            id_stmt = id_stmt.where(GraphNode.target_id == target_id)
        if kind:
            id_stmt = id_stmt.where(GraphNode.kind == kind)
        by_id = (await session.execute(id_stmt)).scalar_one_or_none()
        if by_id is not None:
            return by_id

    if target_id is not None:
        # Target-scoped resolution: never fall back to a same-named node on another target.
        stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.target_id == target_id,
            GraphNode.name == raw,
            GraphNode.last_seen.is_not(None),
            or_(
                GraphNode.source_scope.is_(None),
                GraphNode.source_scope.not_like("legacy:%"),
            ),
        )
        if kind:
            stmt = stmt.where(GraphNode.kind == kind)
        direct = list((await session.execute(stmt)).scalars().all())
        if len(direct) == 1:
            return direct[0]
        if len(direct) > 1:
            raise AmbiguousNodeError(
                name_or_ident,
                kinds=sorted({c.kind for c in direct}),
            )
    else:
        try:
            return await resolve_node(session, tenant_id, name_or_ident, kind=kind)
        except NodeNotFoundError:
            pass

    # Fallback: look up by exact canonical identity (e.g. IP, FQDN, MAC, BIOS UUID)
    candidate_vals = {raw.lower()}
    for kt in _LOOKUP_KEY_TYPES:
        norm = normalize_identity(kt, raw)
        if norm is not None:
            candidate_vals.add(norm[1])
    ident_node_ids = list(
        (
            await session.execute(
                select(GraphNodeIdentity.node_id)
                .where(
                    GraphNodeIdentity.tenant_id == tenant_id,
                    GraphNodeIdentity.key_value.in_(candidate_vals),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not ident_node_ids:
        raise NodeNotFoundError(name_or_ident, kind=kind)
    candidates = await _load_nodes_by_ids(
        session,
        tenant_id,
        ident_node_ids,
        include_stale=False,
        exclude_legacy=True,
        target_id=target_id,
        kind=kind,
    )
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise AmbiguousNodeError(
            name_or_ident,
            kinds=sorted({c.kind for c in candidates}),
        ) from None
    raise NodeNotFoundError(name_or_ident, kind=kind)


async def inspect_node(
    operator: Operator,
    name_or_ident: str,
    *,
    kind: str | None = None,
    include_sensor_details: bool = False,
) -> dict[str, Any]:
    """Return full details, identities, live health, and 1-hop neighbors for one node."""
    tenant_id = operator.tenant_id
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        node = await _resolve_node_or_identity(session, tenant_id, name_or_ident, kind=kind)

        ident_rows = (
            (
                await session.execute(
                    select(GraphNodeIdentity).where(
                        GraphNodeIdentity.tenant_id == tenant_id,
                        GraphNodeIdentity.node_id == node.id,
                    )
                )
            )
            .scalars()
            .all()
        )

        raw_edges = list(
            (
                await session.execute(
                    select(GraphEdge).where(
                        GraphEdge.tenant_id == tenant_id,
                        GraphEdge.last_seen.is_not(None),
                        or_(
                            GraphEdge.from_node_id == node.id,
                            GraphEdge.to_node_id == node.id,
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        edges = [e for e in raw_edges if not (e.properties or {}).get("superseded_by")]

        peer_ids = {e.to_node_id if e.from_node_id == node.id else e.from_node_id for e in edges}
        peer_ids.add(node.id)
        peer_nodes = await _load_nodes_by_ids(session, tenant_id, peer_ids)
        peer_map = {n.id: n for n in peer_nodes}

        health_map = await compute_estate_health(session, tenant_id)

        outgoing: list[dict[str, Any]] = []
        incoming: list[dict[str, Any]] = []
        for edge in edges:
            if edge.from_node_id == node.id:
                peer = peer_map.get(edge.to_node_id)
                if peer is None:
                    continue
                p_health = health_map.get(peer.id)
                outgoing.append(
                    {
                        "edge_kind": edge.kind,
                        "source": edge.source,
                        "stitched": bool((edge.properties or {}).get("stitched")),
                        "node": {
                            "id": str(peer.id),
                            "kind": peer.kind,
                            "name": peer.name,
                            "health": (
                                p_health.effective_state if p_health is not None else "none"
                            ),
                        },
                    }
                )
            else:
                peer = peer_map.get(edge.from_node_id)
                if peer is None:
                    continue
                p_health = health_map.get(peer.id)
                incoming.append(
                    {
                        "edge_kind": edge.kind,
                        "source": edge.source,
                        "stitched": bool((edge.properties or {}).get("stitched")),
                        "node": {
                            "id": str(peer.id),
                            "kind": peer.kind,
                            "name": peer.name,
                            "health": (
                                p_health.effective_state if p_health is not None else "none"
                            ),
                        },
                    }
                )

        node_health = health_map.get(node.id) or NodeHealth(node.id)
        return {
            "node": {
                "id": str(node.id),
                "kind": node.kind,
                "name": node.name,
                "source": node.source,
                "discovered_by": node.discovered_by,
                "target_id": str(node.target_id) if node.target_id else None,
                "first_seen": node.first_seen.isoformat() if node.first_seen else None,
                "last_seen": node.last_seen.isoformat() if node.last_seen else None,
                "properties": dict(node.properties or {}),
            },
            "identities": [
                {"key_type": r.key_type, "key_value": r.key_value}
                for r in sorted(ident_rows, key=lambda r: (r.key_type, r.key_value))
            ],
            "health": node_health.to_dict(include_sensors=include_sensor_details),
            "dependencies": outgoing,
            "dependents": incoming,
        }


def _bfs_closure(
    root_id: uuid.UUID,
    edges: list[GraphEdge],
    *,
    direction: str,
    max_depth: int,
) -> list[tuple[uuid.UUID, int, str]]:
    """Portable BFS traversal returning ``[(node_id, depth, via_edge_kind)]``.

    Walks ``same-as`` edges bidirectionally so cross-controller identity seams
    (e.g. vCenter ESXi host <-> NSX HostNode) carry blast radius seamlessly.
    """
    adj: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = defaultdict(list)
    for edge in edges:
        if direction == "dependents":
            adj[edge.to_node_id].append((edge.from_node_id, edge.kind))
            if edge.kind == "same-as":
                adj[edge.from_node_id].append((edge.to_node_id, edge.kind))
        else:
            adj[edge.from_node_id].append((edge.to_node_id, edge.kind))
            if edge.kind == "same-as":
                adj[edge.to_node_id].append((edge.from_node_id, edge.kind))

    visited: set[uuid.UUID] = {root_id}
    frontier: list[uuid.UUID] = [root_id]
    found: list[tuple[uuid.UUID, int, str]] = []
    for hop in range(1, max(1, max_depth) + 1):
        next_frontier: list[uuid.UUID] = []
        for current in frontier:
            for neighbor, edge_kind in adj.get(current, ()):
                if neighbor in visited:
                    continue
                visited.add(neighbor)
                next_frontier.append(neighbor)
                found.append((neighbor, hop, edge_kind))
        frontier = next_frontier
        if not frontier:
            break
    return found


async def analyze_impact(
    operator: Operator,
    name: str,
    *,
    kind: str | None = None,
    target_id: uuid.UUID | None = None,
    depth: int = 8,
    include_stale: bool = False,
    include_sensor_details: bool = False,
) -> dict[str, Any]:
    """Compute blast-radius dependents + upstream causes enriched with live sensor health."""
    tenant_id = operator.tenant_id

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        root = await _resolve_node_or_identity(
            session, tenant_id, name, kind=kind, target_id=target_id
        )

        live_node_stmt = select(GraphNode.id).where(
            GraphNode.tenant_id == tenant_id,
            or_(
                GraphNode.source_scope.is_(None),
                GraphNode.source_scope.not_like("legacy:%"),
            ),
        )
        if not include_stale:
            live_node_stmt = live_node_stmt.where(GraphNode.last_seen.is_not(None))
        allowed_node_ids = set((await session.execute(live_node_stmt)).scalars().all())
        allowed_node_ids.add(root.id)

        edge_stmt = select(GraphEdge).where(GraphEdge.tenant_id == tenant_id)
        if not include_stale:
            edge_stmt = edge_stmt.where(GraphEdge.last_seen.is_not(None))
        tenant_edges = list((await session.execute(edge_stmt)).scalars().all())
        active_edges = [
            e
            for e in tenant_edges
            if not (e.properties or {}).get("superseded_by")
            and e.from_node_id in allowed_node_ids
            and e.to_node_id in allowed_node_ids
        ]

        dep_hits = _bfs_closure(root.id, active_edges, direction="dependents", max_depth=depth)
        up_hits = _bfs_closure(root.id, active_edges, direction="dependencies", max_depth=depth)

        all_ids = {root.id} | {nid for nid, _, _ in dep_hits} | {nid for nid, _, _ in up_hits}
        node_rows = await _load_nodes_by_ids(
            session,
            tenant_id,
            all_ids,
            include_stale=include_stale,
            exclude_legacy=True,
        )
        health_map = await compute_estate_health(session, tenant_id)

        high_risk_target_ids = set(
            (
                await session.execute(
                    select(Target.id).where(
                        Target.tenant_id == tenant_id,
                        Target.high_risk.is_(True),
                        Target.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )

    node_row_map = {n.id: n for n in node_rows}
    by_kind: Counter[str] = Counter()

    impacted_rows: list[dict[str, Any]] = []
    unhealthy_dependents: list[dict[str, Any]] = []
    high_risk_impacted: list[str] = []

    for nid, hop_depth, via_edge_kind in dep_hits:
        orm_row = node_row_map.get(nid)
        if orm_row is None:
            continue
        by_kind[orm_row.kind] += 1
        nh = health_map.get(nid)
        is_hr = bool(orm_row.target_id in high_risk_target_ids)
        if is_hr and orm_row.name not in high_risk_impacted:
            high_risk_impacted.append(orm_row.name)
        entry = {
            "id": str(nid),
            "kind": orm_row.kind,
            "name": orm_row.name,
            "depth": hop_depth,
            "edge_kind": via_edge_kind,
            "high_risk": is_hr,
            "health": nh.to_dict(include_sensors=False)
            if nh is not None
            else NodeHealth(nid).to_dict(include_sensors=False),
        }
        impacted_rows.append(entry)
        if nh is not None and nh.effective_state in ("critical", "warning"):
            unhealthy_dependents.append(entry)

    upstream_causes: list[dict[str, Any]] = []
    for nid, hop_depth, via_edge_kind in up_hits:
        orm_row = node_row_map.get(nid)
        nh = health_map.get(nid)
        if orm_row is not None and nh is not None and nh.state in ("critical", "warning"):
            upstream_causes.append(
                {
                    "id": str(nid),
                    "kind": orm_row.kind,
                    "name": orm_row.name,
                    "depth": hop_depth,
                    "edge_kind": via_edge_kind,
                    "health": nh.to_dict(include_sensors=include_sensor_details),
                }
            )

    root_health = health_map.get(root.id) or NodeHealth(root.id)
    return {
        "root": {
            "id": str(root.id),
            "kind": root.kind,
            "name": root.name,
            "properties": dict(root.properties or {}),
            "health": root_health.to_dict(include_sensors=include_sensor_details),
        },
        "blast_radius_count": len(impacted_rows),
        "by_kind": dict(sorted(by_kind.items())),
        "high_risk_impacted": sorted(high_risk_impacted)[:50],
        "unhealthy_upstream_causes": upstream_causes[:25],
        "unhealthy_dependents": unhealthy_dependents[:25],
        "dependents": impacted_rows[:1000],
        "dependents_truncated": len(impacted_rows) > 1000,
    }
