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
from collections.abc import Collection, Mapping
from typing import Any, Final

from sqlalchemy import ColumnElement, Select, and_, or_, select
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
from meho_backplane.topology.resolvers import (
    AmbiguousNodeError,
    NodeNotFoundError,
    pick_unique_node,
)

__all__ = [
    "analyze_impact",
    "compute_estate_health",
    "exact_identity_condition",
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
    "nsx-id",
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


def _identity_pairs(raw: str) -> set[tuple[str, str]]:
    """The normalized ``(key_type, key_value)`` pairs *raw* can stand for."""
    pairs: set[tuple[str, str]] = set()
    for kt in _LOOKUP_KEY_TYPES:
        norm = normalize_identity(kt, raw)
        if norm is not None:
            pairs.add(norm)
    return pairs


def exact_identity_condition(raw: str) -> ColumnElement[bool] | None:
    """The identity rows that equal *raw*, by the indexed key type and value.

    ``None`` when *raw* cannot be an identity of any type.
    """
    pairs = _identity_pairs(raw)
    if not pairs:
        return None
    return or_(
        *(
            and_(GraphNodeIdentity.key_type == key_type, GraphNodeIdentity.key_value == key_value)
            for key_type, key_value in sorted(pairs)
        )
    )


async def _exact_identity_node_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    raw: str,
) -> set[uuid.UUID]:
    """Node IDs whose canonical identity equals *raw*."""
    matches = exact_identity_condition(raw)
    if matches is None:
        return set()
    rows = (
        await session.execute(
            select(GraphNodeIdentity.node_id)
            .where(GraphNodeIdentity.tenant_id == tenant_id, matches)
            .distinct()
        )
    ).scalars()
    return set(rows)


async def _substring_identity_node_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    q_clean: str,
) -> set[uuid.UUID]:
    """Node IDs with a canonical identity that contains *q_clean*."""
    escaped_q = q_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = (
        await session.execute(
            select(GraphNodeIdentity.node_id)
            .where(
                GraphNodeIdentity.tenant_id == tenant_id,
                GraphNodeIdentity.key_value.ilike(f"%{escaped_q}%", escape="\\"),
            )
            .distinct()
        )
    ).scalars()
    return set(rows)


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


def _clean(value: str | None, *, lower: bool = True) -> str | None:
    """*value* trimmed (and lower-cased), or ``None`` when it is blank."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().lower() if lower else value.strip()


async def _search_statement(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    kind: str | None,
    target_name: str | None,
    include_stale: bool,
) -> Select[tuple[GraphNode]] | None:
    """The candidate query of :func:`search_nodes`, or ``None`` for an unknown target."""
    stmt = select(GraphNode).where(
        GraphNode.tenant_id == tenant_id,
        or_(
            GraphNode.source_scope.is_(None),
            GraphNode.source_scope.not_like("legacy:%"),
        ),
    )
    if not include_stale:
        stmt = stmt.where(GraphNode.last_seen.is_not(None))
    if kind:
        stmt = stmt.where(GraphNode.kind == kind)
    if target_name:
        target_ids = (
            await session.execute(
                select(Target.id).where(Target.tenant_id == tenant_id, Target.name == target_name)
            )
        ).scalars()
        ids = list(target_ids)
        if not ids:
            return None
        stmt = stmt.where(GraphNode.target_id.in_(ids))
    return stmt


async def _search_candidates(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    stmt: Select[tuple[GraphNode]],
    q_clean: str | None,
) -> tuple[list[GraphNode], set[uuid.UUID], set[uuid.UUID]]:
    """``(nodes, exact identity IDs, substring identity IDs)`` for a search.

    An exact identity match (one IP, MAC, FQDN, BIOS UUID ...) that passes
    the target and live-node filters of *stmt* loads only the matching
    nodes; otherwise *stmt* selects the candidates.
    """
    exact_ids = await _exact_identity_node_ids(session, tenant_id, q_clean) if q_clean else set()
    nodes: list[GraphNode] = []
    for chunk in _chunked_ids(exact_ids):
        nodes.extend((await session.execute(stmt.where(GraphNode.id.in_(chunk)))).scalars())
    if nodes:
        return nodes, {n.id for n in nodes}, set()
    exact_ids = set()
    nodes = list((await session.execute(stmt)).scalars().all())
    sub_ids = (
        await _substring_identity_node_ids(session, tenant_id, q_clean)
        if q_clean and nodes
        else set()
    )
    return nodes, exact_ids, sub_ids


def _health_matches(effective_state: str, wanted: str | None) -> bool:
    if wanted is None:
        return True
    if wanted == "unhealthy":
        return effective_state in ("critical", "warning")
    return effective_state == ("warning" if wanted == "degraded" else wanted)


def _search_score(
    node: GraphNode,
    props: dict[str, Any],
    q_clean: str | None,
    exact_ids: set[uuid.UUID],
    sub_ids: set[uuid.UUID],
) -> int | None:
    """Rank of *node* for *q_clean* (lower is better), or ``None`` when it does not match."""
    if not q_clean:
        return 10
    name_l = node.name.lower()
    if name_l == q_clean or node.id in exact_ids:
        return 1
    if q_clean in name_l:
        return 2
    if node.id in sub_ids:
        return 3
    if _property_matches(props, q_lower=q_clean, prop_key=None, prop_val_lower=None):
        return 4
    return None


def _search_row(
    node: GraphNode, health: NodeHealth | None, identities: list[dict[str, str]]
) -> dict[str, Any]:
    return {
        "id": str(node.id),
        "kind": node.kind,
        "name": node.name,
        "source": node.source,
        "discovered_by": node.discovered_by,
        "target_id": str(node.target_id) if node.target_id else None,
        "last_seen": node.last_seen.isoformat() if node.last_seen else None,
        "properties": dict(node.properties or {}),
        "identities": identities,
        "health": (health or NodeHealth(node.id)).to_dict(include_sensors=False),
    }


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
    """Search topology nodes by name, identity (IP/MAC/FQDN/UUID), property, or health.

    Health carries counts and states only, never sensor rows.
    """
    empty: dict[str, Any] = {"nodes": [], "total_matched": 0, "truncated": False}
    capped_limit = max(1, min(limit, 200))
    q_clean = _clean(q)
    health_clean = _clean(health)
    prop_key_clean = _clean(property_key, lower=False)
    prop_val_clean = _clean(property_value)

    stmt = await _search_statement(
        session,
        tenant_id,
        kind=_clean(kind),
        target_name=_clean(target_name, lower=False),
        include_stale=include_stale,
    )
    if stmt is None:
        return empty
    all_nodes, exact_ids, sub_ids = await _search_candidates(session, tenant_id, stmt, q_clean)
    if not all_nodes:
        return empty

    health_map = await compute_estate_health(session, tenant_id)

    matched: list[tuple[int, GraphNode]] = []
    for node in all_nodes:
        nh = health_map.get(node.id)
        if not _health_matches(nh.effective_state if nh is not None else "none", health_clean):
            continue
        props = dict(node.properties or {})
        if prop_key_clean and not _property_matches(
            props, q_lower=None, prop_key=prop_key_clean, prop_val_lower=prop_val_clean
        ):
            continue
        score = _search_score(node, props, q_clean, exact_ids, sub_ids)
        if score is not None:
            matched.append((score, node))

    def _critical_first(node: GraphNode) -> int:
        nh = health_map.get(node.id)
        return 0 if nh is not None and nh.effective_state == "critical" else 1

    matched.sort(
        key=lambda item: (item[0], _critical_first(item[1]), item[1].kind, item[1].name.lower())
    )
    total = len(matched)
    page = [node for _score, node in matched[:capped_limit]]
    idents_by_node = await _load_identities_for_nodes(session, tenant_id, [n.id for n in page])
    return {
        "nodes": [
            _search_row(node, health_map.get(node.id), idents_by_node.get(node.id, []))
            for node in page
        ],
        "total_matched": total,
        "truncated": total > capped_limit,
    }


def _live_scoped(
    stmt: Select[tuple[GraphNode]],
    *,
    include_stale: bool,
    target_id: uuid.UUID | None,
    kind: str | None,
) -> Select[tuple[GraphNode]]:
    """*stmt* limited to non-``legacy:`` nodes, live ones unless *include_stale*."""
    stmt = stmt.where(
        or_(
            GraphNode.source_scope.is_(None),
            GraphNode.source_scope.not_like("legacy:%"),
        )
    )
    if not include_stale:
        stmt = stmt.where(GraphNode.last_seen.is_not(None))
    if target_id is not None:
        stmt = stmt.where(GraphNode.target_id == target_id)
    if kind:
        stmt = stmt.where(GraphNode.kind == kind)
    return stmt


def _only_candidate(candidates: list[GraphNode], name_or_ident: str) -> GraphNode | None:
    """The one node of *candidates*, ``None`` for none, the ambiguity error for several."""
    if len(candidates) > 1:
        raise AmbiguousNodeError(name_or_ident, kinds=sorted({c.kind for c in candidates}))
    return candidates[0] if candidates else None


async def _resolve_live_name(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    name: str,
    *,
    kind: str | None,
    include_stale: bool,
) -> GraphNode | None:
    """The node *name* resolves to, under the same live-node rule as the other lookups.

    Retired rows leave the candidates before the check that the name is unique.
    """
    stmt = _live_scoped(
        select(GraphNode).where(GraphNode.tenant_id == tenant_id, GraphNode.name == name),
        include_stale=include_stale,
        target_id=None,
        kind=kind,
    )
    rows = list((await session.execute(stmt)).scalars().all())
    return pick_unique_node(rows, name, kind) if rows else None


async def _resolve_node_or_identity(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    name_or_ident: str,
    *,
    kind: str | None = None,
    target_id: uuid.UUID | None = None,
    include_stale: bool = False,
) -> GraphNode:
    raw = name_or_ident.strip()

    def scoped(stmt: Select[tuple[GraphNode]]) -> Select[tuple[GraphNode]]:
        return _live_scoped(stmt, include_stale=include_stale, target_id=target_id, kind=kind)

    # 1. Direct tenant-scoped UUID lookup FIRST so ambiguous names returned by
    # ``search`` (e.g. two ``default`` K8s namespaces) can be opened via ``id``.
    try:
        parsed_uuid: uuid.UUID | None = uuid.UUID(raw)
    except ValueError:
        parsed_uuid = None
    if parsed_uuid is not None:
        id_stmt = select(GraphNode).where(
            GraphNode.tenant_id == tenant_id, GraphNode.id == parsed_uuid
        )
        by_id = (await session.execute(scoped(id_stmt))).scalar_one_or_none()
        if by_id is not None:
            return by_id

    if target_id is not None:
        # Target-scoped resolution: never fall back to a same-named node on another target.
        name_stmt = select(GraphNode).where(GraphNode.tenant_id == tenant_id, GraphNode.name == raw)
        direct = list((await session.execute(scoped(name_stmt))).scalars().all())
        found = _only_candidate(direct, name_or_ident)
        if found is not None:
            return found
    else:
        by_name = await _resolve_live_name(
            session, tenant_id, name_or_ident, kind=kind, include_stale=include_stale
        )
        if by_name is not None:
            return by_name

    # Fallback: look up by exact canonical identity (e.g. IP, FQDN, MAC, BIOS UUID)
    ident_node_ids = await _exact_identity_node_ids(session, tenant_id, raw)
    candidates = (
        await _load_nodes_by_ids(
            session,
            tenant_id,
            ident_node_ids,
            include_stale=include_stale,
            exclude_legacy=True,
            target_id=target_id,
            kind=kind,
        )
        if ident_node_ids
        else []
    )
    found = _only_candidate(candidates, name_or_ident)
    if found is None:
        raise NodeNotFoundError(name_or_ident, kind=kind)
    return found


async def _active_edges_of(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    *,
    include_stale: bool,
) -> list[GraphEdge]:
    """Edges into and out of *node_id* that no curated edge superseded."""
    stmt = select(GraphEdge).where(
        GraphEdge.tenant_id == tenant_id,
        or_(GraphEdge.from_node_id == node_id, GraphEdge.to_node_id == node_id),
    )
    if not include_stale:
        stmt = stmt.where(GraphEdge.last_seen.is_not(None))
    rows = (await session.execute(stmt)).scalars().all()
    return [e for e in rows if not (e.properties or {}).get("superseded_by")]


def _neighbor_row(edge: GraphEdge, peer: GraphNode, health: NodeHealth | None) -> dict[str, Any]:
    return {
        "edge_kind": edge.kind,
        "source": edge.source,
        "stitched": bool((edge.properties or {}).get("stitched")),
        "node": {
            "id": str(peer.id),
            "kind": peer.kind,
            "name": peer.name,
            "health": health.effective_state if health is not None else "none",
        },
    }


async def inspect_node(
    operator: Operator,
    name_or_ident: str,
    *,
    kind: str | None = None,
    include_stale: bool = False,
    include_sensor_details: bool = False,
) -> dict[str, Any]:
    """Return full details, identities, live health, and 1-hop neighbors for one node.

    Neighbors pass the same filters as :func:`search_nodes` and
    :func:`analyze_impact`: no ``legacy:`` scope, and live nodes and edges
    unless *include_stale* is set.
    """
    tenant_id = operator.tenant_id
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        node = await _resolve_node_or_identity(
            session, tenant_id, name_or_ident, kind=kind, include_stale=include_stale
        )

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

        edges = await _active_edges_of(session, tenant_id, node.id, include_stale=include_stale)
        peer_ids = {e.to_node_id if e.from_node_id == node.id else e.from_node_id for e in edges}
        peer_nodes = await _load_nodes_by_ids(
            session,
            tenant_id,
            peer_ids,
            include_stale=include_stale,
            exclude_legacy=True,
        )
        peer_map = {n.id: n for n in peer_nodes}

        health_map = await compute_estate_health(session, tenant_id)

        outgoing: list[dict[str, Any]] = []
        incoming: list[dict[str, Any]] = []
        for edge in edges:
            is_outgoing = edge.from_node_id == node.id
            peer = peer_map.get(edge.to_node_id if is_outgoing else edge.from_node_id)
            if peer is None:
                continue
            (outgoing if is_outgoing else incoming).append(
                _neighbor_row(edge, peer, health_map.get(peer.id))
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
) -> tuple[list[tuple[uuid.UUID, int, str]], bool]:
    """Portable BFS traversal returning ``([(node_id, depth, via_edge_kind)], more)``.

    ``more`` is ``True`` when another node lies one hop past *max_depth*, so
    the walk stopped at the depth limit. Walks ``same-as`` edges
    bidirectionally so cross-controller identity seams (e.g. vCenter ESXi
    host <-> NSX HostNode) carry blast radius seamlessly.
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
    more = any(
        neighbor not in visited for current in frontier for neighbor, _kind in adj.get(current, ())
    )
    return found, more


async def _impact_edges(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    root_id: uuid.UUID,
    *,
    include_stale: bool,
) -> list[GraphEdge]:
    """The tenant's non-superseded edges between non-``legacy:`` (live) nodes."""
    live_node_stmt = select(GraphNode.id).where(
        GraphNode.tenant_id == tenant_id,
        or_(
            GraphNode.source_scope.is_(None),
            GraphNode.source_scope.not_like("legacy:%"),
        ),
    )
    edge_stmt = select(GraphEdge).where(GraphEdge.tenant_id == tenant_id)
    if not include_stale:
        live_node_stmt = live_node_stmt.where(GraphNode.last_seen.is_not(None))
        edge_stmt = edge_stmt.where(GraphEdge.last_seen.is_not(None))
    allowed = set((await session.execute(live_node_stmt)).scalars().all()) | {root_id}
    return [
        e
        for e in (await session.execute(edge_stmt)).scalars().all()
        if not (e.properties or {}).get("superseded_by")
        and e.from_node_id in allowed
        and e.to_node_id in allowed
    ]


def _upstream_causes(
    up_hits: list[tuple[uuid.UUID, int, str]],
    node_row_map: dict[uuid.UUID, GraphNode],
    health_map: dict[uuid.UUID, NodeHealth],
) -> list[dict[str, Any]]:
    """The unhealthy dependencies of the root, with counts and states only."""
    causes: list[dict[str, Any]] = []
    for nid, hop_depth, via_edge_kind in up_hits:
        orm_row = node_row_map.get(nid)
        nh = health_map.get(nid)
        if orm_row is not None and nh is not None and nh.state in ("critical", "warning"):
            causes.append(
                {
                    "id": str(nid),
                    "kind": orm_row.kind,
                    "name": orm_row.name,
                    "depth": hop_depth,
                    "edge_kind": via_edge_kind,
                    "health": nh.to_dict(include_sensors=False),
                }
            )
    return causes


def _dependent_rows(
    dep_hits: list[tuple[uuid.UUID, int, str]],
    node_row_map: dict[uuid.UUID, GraphNode],
    health_map: dict[uuid.UUID, NodeHealth],
    high_risk_targets: Mapping[uuid.UUID, str],
) -> tuple[list[dict[str, Any]], Counter[str], list[str]]:
    """``(rows, count by kind, high-risk examples)`` of the dependents, in walk order.

    Each high-risk dependent node counts once by its id, and its example
    names its target: ``<node name> on <target name>``.
    """
    by_kind: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    high_risk: list[str] = []
    for nid, hop_depth, via_edge_kind in dep_hits:
        orm_row = node_row_map.get(nid)
        if orm_row is None:
            continue
        by_kind[orm_row.kind] += 1
        hr_target = high_risk_targets.get(orm_row.target_id) if orm_row.target_id else None
        is_hr = hr_target is not None
        if is_hr:
            high_risk.append(f"{orm_row.name} on {hr_target}")
        rows.append(
            {
                "id": str(nid),
                "kind": orm_row.kind,
                "name": orm_row.name,
                "depth": hop_depth,
                "edge_kind": via_edge_kind,
                "high_risk": is_hr,
                "health": (health_map.get(nid) or NodeHealth(nid)).to_dict(include_sensors=False),
            }
        )
    return rows, by_kind, high_risk


async def analyze_impact(
    operator: Operator,
    name: str,
    *,
    kind: str | None = None,
    target_id: uuid.UUID | None = None,
    depth: int = 8,
    include_stale: bool = False,
    include_walk_targets: bool = False,
) -> dict[str, Any]:
    """Compute blast-radius dependents + upstream causes enriched with live sensor health.

    With *include_walk_targets* the result also holds ``walk_target_ids``:
    the targets of every node the walk read, with ``None`` for a node with
    no target (for a caller's read-scope check).

    Health carries counts and states only, never sensor rows.
    ``depth_limit_reached`` is ``True`` when another dependent lies past
    *depth*, so ``blast_radius_count`` counts the dependents up to *depth*.
    """
    tenant_id = operator.tenant_id

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        root = await _resolve_node_or_identity(
            session,
            tenant_id,
            name,
            kind=kind,
            target_id=target_id,
            include_stale=include_stale,
        )

        active_edges = await _impact_edges(session, tenant_id, root.id, include_stale=include_stale)
        dep_hits, depth_limit_reached = _bfs_closure(
            root.id, active_edges, direction="dependents", max_depth=depth
        )
        up_hits, _ = _bfs_closure(root.id, active_edges, direction="dependencies", max_depth=depth)

        all_ids = {root.id} | {nid for nid, _, _ in dep_hits} | {nid for nid, _, _ in up_hits}
        node_rows = await _load_nodes_by_ids(
            session,
            tenant_id,
            all_ids,
            include_stale=include_stale,
            exclude_legacy=True,
        )
        health_map = await compute_estate_health(session, tenant_id)

        high_risk_targets = {
            row.id: row.name
            for row in await session.execute(
                select(Target.id, Target.name).where(
                    Target.tenant_id == tenant_id,
                    Target.high_risk.is_(True),
                    Target.deleted_at.is_(None),
                )
            )
        }

    node_row_map = {n.id: n for n in node_rows}
    impacted_rows, by_kind, high_risk_impacted = _dependent_rows(
        dep_hits, node_row_map, health_map, high_risk_targets
    )
    unhealthy_dependents = [
        row for row in impacted_rows if row["health"]["effective_state"] in ("critical", "warning")
    ]
    upstream_causes = _upstream_causes(up_hits, node_row_map, health_map)

    root_health = health_map.get(root.id) or NodeHealth(root.id)
    return {
        "root": {
            "id": str(root.id),
            "kind": root.kind,
            "name": root.name,
            "properties": dict(root.properties or {}),
            "health": root_health.to_dict(include_sensors=False),
        },
        "blast_radius_count": len(impacted_rows),
        "depth": depth,
        "depth_limit_reached": depth_limit_reached,
        "by_kind": dict(sorted(by_kind.items())),
        "high_risk_impacted": sorted(high_risk_impacted)[:50],
        "high_risk_impacted_count": len(high_risk_impacted),
        "unhealthy_upstream_causes": upstream_causes[:25],
        "unhealthy_upstream_count": len(upstream_causes),
        "unhealthy_dependents": unhealthy_dependents[:25],
        "dependents": impacted_rows[:1000],
        "dependents_truncated": len(impacted_rows) > 1000,
    } | ({"walk_target_ids": {n.target_id for n in node_rows}} if include_walk_targets else {})
