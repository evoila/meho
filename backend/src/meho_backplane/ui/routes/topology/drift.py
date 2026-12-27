# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Draws topology drift on ``GET /ui/topology?view=graph&drift=...``.

:mod:`meho_backplane.topology.drift` works out what changed. This module only
reads the ``?drift=`` value (``1h``, ``24h``, ``7d``, ``30d``, or an ISO-8601
timestamp clamped to 30 days) and turns the report into marks on the drawn nodes
and edges, plus Cytoscape elements for removed ones.

The counts in :attr:`DriftOverlay.summary` come from the whole report. They do
not depend on how many nodes the page draws.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.topology.drift import DriftReport, EdgeDrift, NodeDrift, compute_drift

__all__ = [
    "DRIFT_PRESET_LABELS",
    "DRIFT_PRESET_WINDOWS",
    "MAX_DRIFT_LOOKBACK",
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

MAX_DRIFT_LOOKBACK: Final[timedelta] = timedelta(days=30)
_MAX_GHOST_NODES: Final[int] = 100
_MAX_GHOST_EDGES: Final[int] = 200

#: The mark on a drawn node or edge for each kind of change.
_MARKS: Final[dict[str, str]] = {"created": "added", "updated": "modified"}


@dataclass(frozen=True)
class DriftOverlay:
    """Drift as one graph page draws it."""

    window: str
    since: datetime
    node_status: dict[uuid.UUID, str] = field(default_factory=dict)
    node_changed_keys: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    edge_status: dict[uuid.UUID, str] = field(default_factory=dict)
    removed_nodes: list[dict[str, object]] = field(default_factory=list)
    removed_edges: list[dict[str, object]] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    #: The counts are incomplete: more assets changed than one report reads.
    truncated: bool = False
    #: The counts are incomplete: history that old is no longer kept.
    older_than_history: bool = False
    #: The counts are right, but not every removed node or edge is drawn.
    ghosts_cut: bool = False


def _as_utc(dt: datetime) -> datetime:
    """Normalize a naive or offset-aware datetime to UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_drift_window(
    raw: str | None,
    *,
    now: datetime | None = None,
) -> tuple[str, datetime | None]:
    """Parse a ``?drift=`` query value into ``(canonical_label, cutoff_utc)``.

    Accepts preset keys (``1h``, ``24h``, ``7d``, ``30d``) or an ISO-8601
    timestamp. Unknown, empty, future, or present timestamps return
    ``("", None)`` so the graph renders cleanly with drift disabled. ISO-8601
    timestamps older than :data:`MAX_DRIFT_LOOKBACK` (30 days) are clamped to
    that ceiling.
    """
    if not raw or not raw.strip():
        return "", None
    token = raw.strip()
    if "T" in token:
        # The "+" of "+00:00" is a space when a person types it in an address.
        token = token.replace(" ", "+")
    ref_now = _as_utc(now) if now is not None else datetime.now(UTC)
    if token in DRIFT_PRESET_WINDOWS:
        return token, ref_now - DRIFT_PRESET_WINDOWS[token]
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
        parsed = _as_utc(parsed)
    except (ValueError, OverflowError):
        return "", None
    if parsed >= ref_now:
        return "", None
    min_since = ref_now - MAX_DRIFT_LOOKBACK
    if parsed < min_since:
        parsed = min_since
    return parsed.isoformat(), parsed


def _removed_node_element(
    node: NodeDrift, target_group_by_id: dict[uuid.UUID, str]
) -> dict[str, object]:
    data: dict[str, object] = {
        "id": str(node.id),
        "name": node.name or str(node.id),
        "kind": node.kind,
        "health": "none",
        "propagated_health": "none",
        "effective_health": "none",
        "sensor_count": 0,
        "failing_count": 0,
        "drift": "removed",
        "removed_at": node.changed_at.isoformat(),
    }
    group_label = target_group_by_id.get(node.target_id) if node.target_id else None
    if group_label:
        data["group_label"] = group_label
    return {"group": "nodes", "data": data, "classes": f"kind-{node.kind} drift-removed"}


def _removed_edge_element(edge: EdgeDrift) -> dict[str, object]:
    classes = f"kind-{edge.kind} drift-removed"
    return {
        "group": "edges",
        "data": {
            "id": str(edge.id),
            "source": str(edge.from_node_id),
            "target": str(edge.to_node_id),
            "kind": edge.kind,
            "stitched": edge.stitched,
            "drift": "removed",
        },
        "classes": f"{classes} stitched" if edge.stitched else classes,
    }


def _summary(report: DriftReport) -> dict[str, int]:
    nodes, edges = report.node_counts, report.edge_counts
    return {
        "added": nodes["created"],
        "modified": nodes["updated"],
        "removed": nodes["removed"],
        "edges_added": edges["created"],
        "edges_removed": edges["removed"],
        "total": sum(nodes.values()),
    }


async def compute_graph_drift(
    db_session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    live_node_ids: set[uuid.UUID],
    live_edge_ids: set[uuid.UUID],
    window: str,
    since: datetime,
    target_group_by_id: dict[uuid.UUID, str],
    kind: str | None = None,
    name_contains: str | None = None,
    now: datetime | None = None,
) -> DriftOverlay:
    """Drift since *since*, drawn for a page that shows the given nodes and edges."""
    report = await compute_drift(
        db_session,
        tenant_id=tenant_id,
        since=since,
        kind=kind,
        name_contains=name_contains,
        now=now,
    )
    drawn = {n.id: n for n in report.nodes if n.id in live_node_ids and n.change_kind != "removed"}
    ghosts = [n for n in report.nodes if n.change_kind == "removed" and n.id is not None]
    shown_ghosts = ghosts[:_MAX_GHOST_NODES]
    on_page = live_node_ids | {n.id for n in shown_ghosts}
    ghost_edges = [
        e
        for e in report.edges
        if e.change_kind == "removed"
        and e.id is not None
        and e.from_node_id in on_page
        and e.to_node_id in on_page
    ]
    return DriftOverlay(
        window=window,
        since=since,
        node_status={nid: _MARKS[n.change_kind] for nid, n in drawn.items() if nid},
        node_changed_keys={
            nid: list(n.changed_keys) for nid, n in drawn.items() if nid and n.changed_keys
        },
        edge_status={
            e.id: "added"
            for e in report.edges
            if e.id in live_edge_ids and e.id is not None and e.change_kind == "created"
        },
        removed_nodes=[_removed_node_element(n, target_group_by_id) for n in shown_ghosts],
        removed_edges=[_removed_edge_element(e) for e in ghost_edges[:_MAX_GHOST_EDGES]],
        summary=_summary(report),
        truncated=report.capped,
        older_than_history=report.older_than_history,
        ghosts_cut=len(ghosts) > _MAX_GHOST_NODES or len(ghost_edges) > _MAX_GHOST_EDGES,
    )
