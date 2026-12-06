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
from typing import Any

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
    "inspect_node",
    "search_nodes",
]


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

    node_ids = [n.id for n in all_nodes]
    ident_rows = (
        (
            await session.execute(
                select(GraphNodeIdentity).where(
                    GraphNodeIdentity.tenant_id == tenant_id,
                    GraphNodeIdentity.node_id.in_(node_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    idents_by_node: dict[uuid.UUID, list[dict[str, str]]] = defaultdict(list)
    for ident in ident_rows:
        idents_by_node[ident.node_id].append(
            {"key_type": ident.key_type, "key_value": ident.key_value}
        )

    # Load target-fallback health across all live non-legacy targets (not just
    # filtered search candidates) and full live id->name map for propagation.
    health_map = await load_tenant_node_health(session, tenant_id)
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
    compute_propagated_health(health_map, live_edges, {row.id: row.name for row in name_rows})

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
            node_idents = idents_by_node.get(node.id, [])
            ident_exact = any(i["key_value"] == q_clean for i in node_idents)
            ident_sub = any(q_clean in i["key_value"] for i in node_idents)
            if name_l == q_clean or ident_exact:
                score = 1
            elif q_clean in name_l:
                score = 2
            elif ident_sub:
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
                "health": nh.to_dict(include_sensors=False)
                if nh is not None
                else NodeHealth(node.id).to_dict(),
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
    if target_id is not None:
        # Target-scoped resolution: never fall back to a same-named node on another target.
        stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.target_id == target_id,
            GraphNode.name == name_or_ident.strip(),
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
    raw = name_or_ident.strip()
    candidate_vals = {raw.lower()}
    for kt in ("ip", "fqdn", "mac", "bios-uuid"):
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
    q = select(GraphNode).where(
        GraphNode.tenant_id == tenant_id,
        GraphNode.id.in_(ident_node_ids),
        GraphNode.last_seen.is_not(None),
        or_(
            GraphNode.source_scope.is_(None),
            GraphNode.source_scope.not_like("legacy:%"),
        ),
    )
    if target_id is not None:
        q = q.where(GraphNode.target_id == target_id)
    if kind:
        q = q.where(GraphNode.kind == kind)
    candidates = list((await session.execute(q)).scalars().all())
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
) -> dict[str, Any]:
    """Return full details, identities, live sensors, and 1-hop neighbors for one node."""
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

        edges = list(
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

        peer_ids = {e.to_node_id if e.from_node_id == node.id else e.from_node_id for e in edges}
        peer_ids.add(node.id)
        peer_nodes = list(
            (
                await session.execute(
                    select(GraphNode).where(
                        GraphNode.tenant_id == tenant_id,
                        GraphNode.id.in_(peer_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        peer_map = {n.id: n for n in peer_nodes}

        health_map = await load_tenant_node_health(session, tenant_id, nodes=peer_nodes)
        compute_propagated_health(health_map, edges, {n.id: n.name for n in peer_nodes})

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
            "health": node_health.to_dict(include_sensors=True),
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
        node_stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.id.in_(all_ids),
            or_(
                GraphNode.source_scope.is_(None),
                GraphNode.source_scope.not_like("legacy:%"),
            ),
        )
        if not include_stale:
            node_stmt = node_stmt.where(GraphNode.last_seen.is_not(None))
        node_rows = list((await session.execute(node_stmt)).scalars().all())
        health_map = await load_tenant_node_health(session, tenant_id)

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
            else NodeHealth(nid).to_dict(),
        }
        impacted_rows.append(entry)
        if nh is not None and nh.state in ("critical", "warning"):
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
                    "health": nh.to_dict(include_sensors=True),
                }
            )

    root_health = health_map.get(root.id) or NodeHealth(root.id)
    return {
        "root": {
            "id": str(root.id),
            "kind": root.kind,
            "name": root.name,
            "properties": dict(root.properties or {}),
            "health": root_health.to_dict(include_sensors=True),
        },
        "blast_radius_count": len(impacted_rows),
        "by_kind": dict(sorted(by_kind.items())),
        "high_risk_impacted": sorted(high_risk_impacted)[:50],
        "unhealthy_upstream_causes": upstream_causes[:25],
        "unhealthy_dependents": unhealthy_dependents[:25],
        "dependents": impacted_rows[:1000],
        "dependents_truncated": len(impacted_rows) > 1000,
    }
