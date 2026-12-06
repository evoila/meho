# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Visual drift overlay computation for ``GET /ui/topology?view=graph&drift=...``.

Reads ``graph_node_history`` and ``graph_edge_history`` within a tenant-scoped
lookback window (``1h``, ``24h``, ``7d``, ``30d``, or an ISO-8601 timestamp)
and produces per-element drift annotations (``added``, ``modified``,
``removed``) plus ghost Cytoscape elements for recently deleted nodes and
edges. Noise-only ``last_seen`` bumps are ignored so operators see only
meaningful structural or property drift.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import (
    GraphEdgeHistory,
    GraphHistoryChangeKind,
    GraphNodeHistory,
)

__all__ = [
    "DRIFT_PRESET_LABELS",
    "DRIFT_PRESET_WINDOWS",
    "DriftOverlay",
    "compute_graph_drift",
    "parse_drift_window",
]

DRIFT_PRESET_WINDOWS: Final[dict[str, timedelta]] = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

DRIFT_PRESET_LABELS: Final[dict[str, str]] = {
    "1h": "Last 1 hour",
    "24h": "Last 24 hours",
    "7d": "Last 7 days",
    "30d": "Last 30 days",
}

_MAX_GHOST_NODES: Final[int] = 100
_MAX_GHOST_EDGES: Final[int] = 200
_NOISE_PROPERTIES: Final[frozenset[str]] = frozenset({"last_seen", "first_seen"})


@dataclass(frozen=True)
class DriftOverlay:
    """Computed visual drift state for one graph render."""

    window: str
    since: datetime
    node_status: dict[uuid.UUID, str] = field(default_factory=dict)
    node_changed_keys: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    edge_status: dict[uuid.UUID, str] = field(default_factory=dict)
    removed_nodes: list[dict[str, object]] = field(default_factory=list)
    removed_edges: list[dict[str, object]] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)


def parse_drift_window(
    raw: str | None,
    *,
    now: datetime | None = None,
) -> tuple[str, datetime | None]:
    """Parse a ``?drift=`` query value into ``(canonical_label, cutoff_utc)``.

    Accepts preset keys (``1h``, ``24h``, ``7d``, ``30d``) or an ISO-8601
    timestamp. Unknown or empty values return ``("", None)`` so the graph
    renders cleanly with drift disabled.
    """
    if not raw or not raw.strip():
        return "", None
    token = raw.strip()
    ref_now = now or datetime.now(UTC)
    if token in DRIFT_PRESET_WINDOWS:
        return token, ref_now - DRIFT_PRESET_WINDOWS[token]
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError:
        return "", None
    parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return parsed.isoformat(), parsed


def _extract_snapshot_id(snapshot: dict[str, Any] | None) -> uuid.UUID | None:
    if not isinstance(snapshot, dict):
        return None
    for side in ("after", "before"):
        part = snapshot.get(side)
        if isinstance(part, dict) and part.get("id"):
            try:
                return uuid.UUID(str(part["id"]))
            except ValueError:
                continue
    return None


def _meaningful_changed_keys(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> list[str]:
    """Return sorted field/property names that changed between *before* and *after*."""
    b_map: dict[str, Any] = before if isinstance(before, dict) else {}
    a_map: dict[str, Any] = after if isinstance(after, dict) else {}
    changed: set[str] = set()
    for col in ("name", "kind", "source"):
        if b_map.get(col) != a_map.get(col):
            changed.add(col)
    raw_b_props = b_map.get("properties")
    raw_a_props = a_map.get("properties")
    b_props: dict[str, Any] = raw_b_props if isinstance(raw_b_props, dict) else {}
    a_props: dict[str, Any] = raw_a_props if isinstance(raw_a_props, dict) else {}
    for key in set(b_props.keys()) | set(a_props.keys()):
        if key in _NOISE_PROPERTIES:
            continue
        if b_props.get(key) != a_props.get(key):
            changed.add(str(key))
    return sorted(changed)


def _is_legacy_snapshot(part: dict[str, Any] | None) -> bool:
    if not isinstance(part, dict):
        return False
    scope = part.get("source_scope")
    return isinstance(scope, str) and scope.startswith("legacy:")


async def compute_graph_drift(
    db_session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    live_node_ids: set[uuid.UUID],
    live_edge_ids: set[uuid.UUID],
    window: str,
    since: datetime,
    target_group_by_id: dict[uuid.UUID, str],
) -> DriftOverlay:
    """Compute node/edge drift status and ghost elements since *since*."""
    node_history_rows = list(
        (
            await db_session.execute(
                select(GraphNodeHistory)
                .where(
                    GraphNodeHistory.tenant_id == tenant_id,
                    GraphNodeHistory.valid_from >= since,
                )
                .order_by(GraphNodeHistory.valid_from.asc(), GraphNodeHistory.history_id.asc())
            )
        )
        .scalars()
        .all()
    )

    edge_history_rows = list(
        (
            await db_session.execute(
                select(GraphEdgeHistory)
                .where(
                    GraphEdgeHistory.tenant_id == tenant_id,
                    GraphEdgeHistory.valid_from >= since,
                )
                .order_by(GraphEdgeHistory.valid_from.asc(), GraphEdgeHistory.history_id.asc())
            )
        )
        .scalars()
        .all()
    )

    # Fold per-node chronology across [since, now]
    first_before_by_node: dict[uuid.UUID, dict[str, Any] | None] = {}
    last_after_by_node: dict[uuid.UUID, dict[str, Any] | None] = {}
    last_removed_before_by_node: dict[uuid.UUID, tuple[dict[str, Any], datetime]] = {}
    saw_created_node: set[uuid.UUID] = set()

    for hrow in node_history_rows:
        snap: dict[str, Any] = dict(hrow.snapshot) if isinstance(hrow.snapshot, dict) else {}
        nid = hrow.node_id or _extract_snapshot_id(snap)
        if nid is None:
            continue
        raw_before = snap.get("before")
        raw_after = snap.get("after")
        before: dict[str, Any] | None = dict(raw_before) if isinstance(raw_before, dict) else None
        after: dict[str, Any] | None = dict(raw_after) if isinstance(raw_after, dict) else None
        if _is_legacy_snapshot(after) or _is_legacy_snapshot(before):
            continue
        if nid not in first_before_by_node:
            first_before_by_node[nid] = before
        last_after_by_node[nid] = after
        if hrow.change_kind == GraphHistoryChangeKind.CREATED.value:
            saw_created_node.add(nid)
        elif hrow.change_kind == GraphHistoryChangeKind.REMOVED.value and before is not None:
            last_removed_before_by_node[nid] = (before, hrow.valid_from)

    node_status: dict[uuid.UUID, str] = {}
    node_changed_keys: dict[uuid.UUID, list[str]] = {}
    removed_nodes: list[dict[str, object]] = []
    ghost_node_ids: set[uuid.UUID] = set()

    for nid in live_node_ids:
        if nid not in first_before_by_node:
            continue
        first_before = first_before_by_node[nid]
        last_after = last_after_by_node.get(nid)
        if first_before is None or nid in saw_created_node:
            node_status[nid] = "added"
        else:
            keys = _meaningful_changed_keys(first_before, last_after)
            if keys:
                node_status[nid] = "modified"
                node_changed_keys[nid] = keys[:12]

    for nid, (before, removed_at) in last_removed_before_by_node.items():
        if nid in live_node_ids:
            continue
        if len(removed_nodes) >= _MAX_GHOST_NODES:
            break
        kind = str(before.get("kind") or "resource")
        name = str(before.get("name") or str(nid))
        raw_tid = before.get("target_id")
        group_label: str | None = None
        if raw_tid:
            try:
                group_label = target_group_by_id.get(uuid.UUID(str(raw_tid)))
            except ValueError:
                group_label = None
        data: dict[str, object] = {
            "id": str(nid),
            "name": name,
            "kind": kind,
            "health": "none",
            "propagated_health": "none",
            "effective_health": "none",
            "sensor_count": 0,
            "failing_count": 0,
            "drift": "removed",
            "removed_at": removed_at.isoformat(),
        }
        if group_label:
            data["group_label"] = group_label
        removed_nodes.append(
            {
                "group": "nodes",
                "data": data,
                "classes": f"kind-{kind} drift-removed",
            }
        )
        ghost_node_ids.add(nid)

    all_visible_node_ids = live_node_ids | ghost_node_ids

    # Fold per-edge chronology across [since, now]
    edge_status: dict[uuid.UUID, str] = {}
    removed_edges: list[dict[str, object]] = []
    seen_removed_edges: set[uuid.UUID] = set()
    first_before_by_edge: dict[uuid.UUID, dict[str, Any] | None] = {}
    saw_created_edge: set[uuid.UUID] = set()
    last_removed_edge: dict[uuid.UUID, dict[str, Any]] = {}

    for erow in edge_history_rows:
        esnap: dict[str, Any] = dict(erow.snapshot) if isinstance(erow.snapshot, dict) else {}
        eid = erow.edge_id or _extract_snapshot_id(esnap)
        if eid is None:
            continue
        raw_ebefore = esnap.get("before")
        ebefore: dict[str, Any] | None = (
            dict(raw_ebefore) if isinstance(raw_ebefore, dict) else None
        )
        if eid not in first_before_by_edge:
            first_before_by_edge[eid] = ebefore
        if erow.change_kind == GraphHistoryChangeKind.CREATED.value:
            saw_created_edge.add(eid)
        elif erow.change_kind == GraphHistoryChangeKind.REMOVED.value and ebefore is not None:
            last_removed_edge[eid] = ebefore

    for eid in live_edge_ids:
        if eid in saw_created_edge or (
            eid in first_before_by_edge and first_before_by_edge[eid] is None
        ):
            edge_status[eid] = "added"

    for eid, before in last_removed_edge.items():
        if eid in live_edge_ids or eid in seen_removed_edges:
            continue
        if len(removed_edges) >= _MAX_GHOST_EDGES:
            break
        try:
            src_id = uuid.UUID(str(before.get("from_node_id")))
            tgt_id = uuid.UUID(str(before.get("to_node_id")))
        except (ValueError, TypeError):
            continue
        if src_id not in all_visible_node_ids or tgt_id not in all_visible_node_ids:
            continue
        ekind = str(before.get("kind") or "depends-on")
        stitched = before.get("discovered_by") == "stitcher"
        classes = f"kind-{ekind} drift-removed"
        if stitched:
            classes = f"{classes} stitched"
        removed_edges.append(
            {
                "group": "edges",
                "data": {
                    "id": str(eid),
                    "source": str(src_id),
                    "target": str(tgt_id),
                    "kind": ekind,
                    "stitched": stitched,
                    "drift": "removed",
                },
                "classes": classes,
            }
        )
        seen_removed_edges.add(eid)

    added_cnt = sum(1 for v in node_status.values() if v == "added")
    modified_cnt = sum(1 for v in node_status.values() if v == "modified")
    summary = {
        "added": added_cnt,
        "modified": modified_cnt,
        "removed": len(removed_nodes),
        "edges_added": len(edge_status),
        "edges_removed": len(removed_edges),
        "total": added_cnt + modified_cnt + len(removed_nodes),
    }
    return DriftOverlay(
        window=window,
        since=since,
        node_status=node_status,
        node_changed_keys=node_changed_keys,
        edge_status=edge_status,
        removed_nodes=removed_nodes,
        removed_edges=removed_edges,
        summary=summary,
    )
