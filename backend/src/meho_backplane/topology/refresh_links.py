# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Link edges from a refresh to nodes that other targets found.

A connector sends :class:`~meho_backplane.connectors.schemas.LinkHint`
entries in its :class:`~meho_backplane.connectors.schemas.TopologyHints`
when it knows a name or an address but not the map node behind it (a DNS
server knows ``web01.example.com`` points at ``192.0.2.10``). This module
turns those links into ``resolves-to`` edges inside the refresh
transaction:

* The names of a link are looked up among the tenant's live nodes of the
  link's ``to_kinds`` (case does not matter, ``legacy:`` rows and the
  refreshing target's own rows are left out). The links of one node are
  tried in the order the connector sent them, and the first link whose
  names match any node decides: exactly one node gives an edge, more than
  one gives nothing. The later links of that node are not tried, so a
  weak match (the first label of a DNS name) can never add an edge next
  to a strong one (the full name), and an ambiguous strong match is never
  replaced by a weak one. The refresh never makes a node for a link.
* The edges are keyed by node ids, not by names, because the far node can
  share its ``(kind, name)`` with a node in another scope.
* Every link edge carries an owner record, ``link_owner_target_id``: the
  id of the target whose refresh wrote it, with ``TOPOLOGY_ESTATE_GRAPH``
  on and off. Answers show the record only while the switch is on. A
  later refresh of that target that no longer sends the link (or no
  longer finds the far node) marks the edge as gone. A refresh never
  changes or marks as gone a live edge that another target owns; an edge
  marked as gone comes back with the target that reports it next as its
  owner. An edge with no owner record (written by a release) counts as
  the target's link edge only when it is a ``resolves-to`` edge, as in
  the release.
  An operator's curated edge is never marked as gone; a refresh that sees
  it again only records the time.

The plain edge pass in :mod:`meho_backplane.topology.refresh` never sees
these edges: it only knows the refreshing target's own nodes, so an edge
whose far end is another target's node is outside its key map.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.connectors.schemas import EdgeHint, LinkHint
from meho_backplane.db.models import GraphEdge, GraphHistoryChangeKind, GraphNode
from meho_backplane.settings import get_settings
from meho_backplane.topology.history import edge_snapshot, record_edge_change
from meho_backplane.topology.refresh import (
    _insert_discovered_edge,
    _merge_edge_properties,
    _refresh_curated_edge,
    _soft_remove_edge,
    _update_existing_auto_edge,
)
from meho_backplane.topology.stitch import STITCH_DISCOVERED_BY

__all__ = ["LINK_EDGE_KIND", "reconcile_links"]

#: Default edge kind a link makes (custom kinds like ``depends-on`` are supported too).
LINK_EDGE_KIND = "resolves-to"

#: Property marker stamped on edges created by :func:`reconcile_links`.
_LINK_HINT_MARKER = "source_link_hint"

#: Owner record of a link edge: the id of the target whose refresh wrote it.
LINK_OWNER_KEY = "link_owner_target_id"

_LinkKey = tuple[uuid.UUID, uuid.UUID, str]
_Candidate = tuple[uuid.UUID, str, str]


def _link_owner(row: GraphEdge) -> str | None:
    """The target id in the owner record of *row*, or ``None`` when it has none."""
    owner = (row.properties or {}).get(LINK_OWNER_KEY)
    return owner if isinstance(owner, str) else None


def _is_stitched_edge(row: GraphEdge) -> bool:
    """Return ``True`` when the stitcher owns *row*."""
    return bool((row.properties or {}).get("stitched")) or row.discovered_by == STITCH_DISCOVERED_BY


def _is_managed_link_edge(row: GraphEdge, owner: str) -> bool:
    """Return ``True`` when the refresh of target *owner* may mark *row* as gone.

    An edge with an owner record counts only for that target. An edge with
    none (written by a release) counts when it is a ``resolves-to`` edge.
    """
    if row.source == "curated" or row.last_seen is None or _is_stitched_edge(row):
        return False
    recorded = _link_owner(row)
    if recorded is not None:
        return recorded == owner
    return row.kind == LINK_EDGE_KIND


def _owned_by_another_target(row: GraphEdge, owner: str) -> bool:
    """Return ``True`` when another target owns the live link edge *row*.

    The refresh of target *owner* then leaves the edge as it is: it writes
    no owner record and no history row. An edge marked as gone has no live
    owner, so the next target that reports it brings it back as its own.
    """
    recorded = _link_owner(row)
    return row.last_seen is not None and recorded is not None and recorded != owner


def _stamp_owner_only(row: GraphEdge, hint: EdgeHint, now: datetime) -> bool:
    """Add the owner record to a release edge when it is the only change.

    Then no history row is written, so the answers stay as the release
    gives them. Returns ``True`` when it stamped the record.
    """
    if (
        row.source == "curated"
        or row.last_seen is None
        or _is_stitched_edge(row)
        or _link_owner(row) is not None
    ):
        return False
    merged = _merge_edge_properties(row.properties, hint.properties)
    if dict(row.properties or {}) != {k: v for k, v in merged.items() if k != LINK_OWNER_KEY}:
        return False
    row.properties = merged
    row.last_seen = now
    return True


def _take_over_stitched_edge(
    session: AsyncSession,
    *,
    row: GraphEdge,
    hint: EdgeHint,
    discovered_by: str,
    tenant_id: uuid.UUID,
    now: datetime,
    audit_id: uuid.UUID,
) -> None:
    """Make the link the owner of a stitched edge it reports.

    The edge gets the link's properties (the operator's conflict marks
    stay) and the link's ``discovered_by``, so the stitcher leaves it
    alone while the link reports it.
    """
    was_removed = row.last_seen is None
    prior = edge_snapshot(row)
    row.properties = _merge_edge_properties(row.properties, hint.properties)
    row.discovered_by = discovered_by
    row.last_seen = now
    record_edge_change(
        session,
        edge_id=row.id,
        tenant_id=tenant_id,
        change_kind=(
            GraphHistoryChangeKind.CREATED if was_removed else GraphHistoryChangeKind.UPDATED
        ),
        before=prior,
        after=edge_snapshot(row),
        audit_id=audit_id,
        valid_from=now,
    )


async def _load_candidates(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    links: tuple[LinkHint, ...],
    own_ids: set[uuid.UUID],
) -> dict[str, list[_Candidate]]:
    """Index the tenant's live nodes of the links' kinds by lower-case name."""
    kinds = sorted({kind for link in links for kind in link.to_kinds})
    rows = (
        await session.execute(
            select(GraphNode.id, GraphNode.kind, GraphNode.name).where(
                GraphNode.tenant_id == tenant_id,
                GraphNode.kind.in_(kinds),
                GraphNode.last_seen.is_not(None),
                or_(
                    GraphNode.source_scope.is_(None),
                    GraphNode.source_scope.not_like("legacy:%"),
                ),
            )
        )
    ).all()
    index: dict[str, list[_Candidate]] = defaultdict(list)
    for node_id, kind, name in rows:
        if node_id not in own_ids:
            index[name.lower()].append((node_id, kind, name))
    return index


def _discovered_links(
    links: tuple[LinkHint, ...],
    candidates: dict[str, list[_Candidate]],
    live_node_key_to_id: dict[tuple[str, str], uuid.UUID],
    *,
    mark_owner: bool,
    owner: str,
) -> dict[_LinkKey, tuple[uuid.UUID, uuid.UUID, EdgeHint]]:
    """Resolve the links of each node in order; the first link with a match decides.

    Each edge carries the owner record *owner*. With *mark_owner*
    (``TOPOLOGY_ESTATE_GRAPH`` on) it also carries the ``source_link_hint``
    mark.
    """
    out: dict[_LinkKey, tuple[uuid.UUID, uuid.UUID, EdgeHint]] = {}
    decided: set[tuple[uuid.UUID, str]] = set()
    for link in links:
        from_id = live_node_key_to_id.get((link.from_kind, link.from_name))
        if from_id is None or (from_id, link.kind) in decided:
            continue
        matches = {
            candidate
            for match_name in link.match_names
            for candidate in candidates.get(match_name.lower(), ())
            if candidate[1] in link.to_kinds
        }
        if not matches:
            continue
        decided.add((from_id, link.kind))
        if len(matches) != 1:
            continue
        to_id, to_kind, to_name = next(iter(matches))
        props = {**dict(link.properties or {}), LINK_OWNER_KEY: owner}
        if mark_owner:
            props[_LINK_HINT_MARKER] = True
        hint = EdgeHint(
            from_kind=link.from_kind,
            from_name=link.from_name,
            to_kind=to_kind,
            to_name=to_name,
            kind=link.kind,
            properties=props,
        )
        out[(from_id, to_id, link.kind)] = (from_id, to_id, hint)
    return out


async def _load_existing_link_edges(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    own_ids: set[uuid.UUID],
    incoming_kinds: set[str],
    owner: str,
) -> dict[_LinkKey, GraphEdge]:
    """Load link-hint edges (all kinds) from this target's nodes to other nodes.

    Includes:
    * any existing edge of an incoming ``LinkHint`` kind (so repeated refreshes
      update idempotently and never collide on the ``(tenant, from, to, kind)``
      unique index, even when reviving a previously soft-deleted row);
    * any ``resolves-to`` edge (legacy default kind);
    * any edge whose owner record names this target (*owner*), so a
      removed link of any custom kind is marked as gone even when the new
      snapshot sends no link of that kind, and also when its start node
      has left this target's nodes.
    """
    rows = (
        (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    or_(
                        GraphEdge.from_node_id.in_(own_ids),
                        GraphEdge.properties[LINK_OWNER_KEY].as_string() == owner,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        (row.from_node_id, row.to_node_id, row.kind): row
        for row in rows
        if _link_owner(row) == owner
        or (
            row.from_node_id in own_ids
            and row.to_node_id not in own_ids
            and (row.kind == LINK_EDGE_KIND or row.kind in incoming_kinds)
        )
    }


def _refresh_existing_link_edge(
    session: AsyncSession,
    *,
    row: GraphEdge,
    hint: EdgeHint,
    discovered_by: str,
    tenant_id: uuid.UUID,
    now: datetime,
    audit_id: uuid.UUID,
) -> bool:
    """Apply a reported link to its existing edge; ``True`` when it changed."""
    if row.source == "curated":
        return _refresh_curated_edge(
            session, existing_edge=row, tenant_id=tenant_id, now=now, audit_id=audit_id
        )
    if _is_stitched_edge(row):
        _take_over_stitched_edge(
            session,
            row=row,
            hint=hint,
            discovered_by=discovered_by,
            tenant_id=tenant_id,
            now=now,
            audit_id=audit_id,
        )
        return True
    return _update_existing_auto_edge(
        session,
        existing_edge=row,
        hint=hint,
        tenant_id=tenant_id,
        now=now,
        audit_id=audit_id,
    )


async def reconcile_links(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    target_id: uuid.UUID,
    discovered_by: str,
    links: tuple[LinkHint, ...],
    live_node_key_to_id: dict[tuple[str, str], uuid.UUID],
    all_node_key_to_id: dict[tuple[str, str], uuid.UUID],
    now: datetime,
    audit_id: uuid.UUID,
    kept_node_ids: frozenset[uuid.UUID] = frozenset(),
) -> tuple[int, int, int]:
    """Add, update and mark as gone this target's link edges.

    A link from a node in *kept_node_ids* (a DNS name of a zone the
    refresh could not read) stays as it is.

    Returns ``(added, updated, removed)`` edge counts, which the refresh
    adds to its own edge counts.
    """
    own_ids = set(all_node_key_to_id.values())
    if not own_ids:
        return 0, 0, 0
    owner = str(target_id)
    discovered: dict[_LinkKey, tuple[uuid.UUID, uuid.UUID, EdgeHint]] = {}
    if links:
        candidates = await _load_candidates(
            session, tenant_id=tenant_id, links=links, own_ids=own_ids
        )
        discovered = _discovered_links(
            links,
            candidates,
            live_node_key_to_id,
            mark_owner=get_settings().topology_estate_graph,
            owner=owner,
        )
    incoming_kinds = {link.kind for link in links}
    existing = await _load_existing_link_edges(
        session,
        tenant_id=tenant_id,
        own_ids=own_ids,
        incoming_kinds=incoming_kinds,
        owner=owner,
    )

    added = updated = removed = 0
    for key, (from_id, to_id, hint) in discovered.items():
        row = existing.get(key)
        if row is None:
            _insert_discovered_edge(
                session,
                hint=hint,
                from_id=from_id,
                to_id=to_id,
                tenant_id=tenant_id,
                discovered_by=discovered_by,
                now=now,
                audit_id=audit_id,
            )
            added += 1
        elif _owned_by_another_target(row, owner) or _stamp_owner_only(row, hint, now):
            continue
        elif _refresh_existing_link_edge(
            session,
            row=row,
            hint=hint,
            discovered_by=discovered_by,
            tenant_id=tenant_id,
            now=now,
            audit_id=audit_id,
        ):
            updated += 1

    for key, row in existing.items():
        if key in discovered or row.from_node_id in kept_node_ids:
            continue
        if not _is_managed_link_edge(row, owner):
            continue
        _soft_remove_edge(session, row=row, tenant_id=tenant_id, now=now, audit_id=audit_id)
        removed += 1
    return added, updated, removed
