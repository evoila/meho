# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What changed in a tenant's topology since a point in time.

This module works out drift from ``graph_node_history`` and
``graph_edge_history`` and returns plain values. It knows nothing about a
renderer: no element ids, no style classes, no page size. A caller that draws a
map turns the values into its own shapes.

One rule, shared with :func:`~meho_backplane.topology.query.query_diff`
-----------------------------------------------------------------------

Both readers use :func:`~meho_backplane.topology._query_helpers.net_change_kind`
and the same window (a change exactly at ``since`` is not in it), and both leave
out edges the stitcher owns while ``TOPOLOGY_ESTATE_GRAPH`` is off. So over the
same window they name the same created and removed assets. Drift answers "what is
different on the map now", and that makes four differences:

* An ``updated`` asset counts only when its state now differs from its state at
  ``since``. ``first_seen`` and ``last_seen`` are not a difference. An asset that
  was removed and came back the same, or changed and changed back, is no drift.
* An ``updated`` asset whose history lacks one of the two states cannot be
  compared, and is left out.
* An asset that is live in the graph now is never ``removed``, whatever its last
  history row says.
* Rows the scope cut-over set aside (``legacy:``) and edges that end on one are
  left out: the map and the resolver never answer with them.

How complete the answer is
--------------------------

The counts cover every changed asset of the tenant, not the nodes a page shows.
Two facts can still make them incomplete, and :class:`DriftReport` carries both:
``capped`` (more than :data:`MAX_CHANGED` assets changed on one side; the newest
are kept) and ``older_than_history`` (the window starts before the point up to
which the retention setting keeps history). The second fact reads the setting
only: when the retention was raised lately, rows deleted under the old value are
gone and this module cannot see that.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, Row, Select, String, and_, cast, func, literal, not_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from meho_backplane.db.models import GraphEdge, GraphEdgeHistory, GraphNode, GraphNodeHistory
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.key_value_secrets import hide_secret_key_value_leaves
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.redaction.secret_fields import scrub_secret_fields
from meho_backplane.settings import get_settings
from meho_backplane.topology._query_helpers import (
    _deserialise_snapshot,
    _snapshot_side,
    net_change_kind,
)
from meho_backplane.topology.query import _estate_graph_enabled

__all__ = [
    "MAX_CHANGED",
    "DriftReport",
    "EdgeDrift",
    "NodeDrift",
    "RemovedAssetDetail",
    "compute_drift",
    "removed_asset_detail",
]

type ChangeKind = Literal["created", "updated", "removed"]
type WindowState = Literal["complete", "capped", "older_than_history"]

#: Most changed nodes, and most changed edges, one report reads. Each costs one
#: result row with two snapshots, so the bound keeps a first discovery of a very
#: large estate from filling memory.
MAX_CHANGED: Final[int] = 5000

#: Ids per ``IN (...)`` list when the ends of changed edges are looked up.
_LOOKUP_BATCH: Final[int] = 500

#: Fields that say when a refresh saw the asset, not what the asset is.
_SEEN_FIELDS: Final[frozenset[str]] = frozenset({"first_seen", "last_seen"})


@dataclass(frozen=True)
class NodeDrift:
    """One changed node. ``id`` is ``None`` when its history row holds no readable id."""

    id: uuid.UUID | None
    change_kind: ChangeKind
    kind: str
    name: str | None
    target_id: uuid.UUID | None
    changed_at: datetime
    #: Names of the fields and properties that differ; only for ``updated``.
    changed_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class EdgeDrift:
    """One changed edge. An end is ``None`` when the history row does not name it."""

    id: uuid.UUID | None
    change_kind: ChangeKind
    kind: str
    from_node_id: uuid.UUID | None
    to_node_id: uuid.UUID | None
    stitched: bool
    changed_at: datetime
    changed_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class DriftReport:
    """Every changed node and edge since ``since``, newest change first."""

    since: datetime
    nodes: tuple[NodeDrift, ...]
    edges: tuple[EdgeDrift, ...]
    capped: bool
    older_than_history: bool

    @property
    def window_state(self) -> WindowState:
        """One word for the window. Missing history wins: a filter cannot repair it."""
        if self.older_than_history:
            return "older_than_history"
        return "capped" if self.capped else "complete"

    @property
    def node_counts(self) -> dict[ChangeKind, int]:
        """Changed nodes per kind of change."""
        return _counts(self.nodes)

    @property
    def edge_counts(self) -> dict[ChangeKind, int]:
        """Changed edges per kind of change."""
        return _counts(self.edges)


@dataclass(frozen=True)
class RemovedAssetDetail:
    """The last known state of a removed node.

    It comes from history. The node is not in the graph any more, so nothing can
    be run on it or changed about it: ``read_only`` is always ``True``.
    """

    id: uuid.UUID
    kind: str
    name: str | None
    target_id: uuid.UUID | None
    source: str | None
    discovered_by: str | None
    first_seen: str | None
    last_seen: str | None
    removed_at: datetime
    #: The properties with secrets hidden.
    properties: dict[str, Any]
    read_only: Literal[True] = field(default=True, init=False)


@dataclass(frozen=True)
class _Net:
    """The net change of one node or edge, before filters."""

    id: uuid.UUID | None
    change_kind: ChangeKind
    #: The state to show: the last one before a removal, else the newest one.
    state: dict[str, Any]
    changed_at: datetime
    changed_keys: tuple[str, ...]
    legacy: bool

    @property
    def kind(self) -> str:
        return str(self.state.get("kind") or "unknown")

    @property
    def name(self) -> str | None:
        name = self.state.get("name")
        return None if name is None else str(name)


@dataclass(frozen=True)
class _End:
    """What an edge filter needs to know about one end."""

    kind: str
    name: str | None
    legacy: bool


@dataclass(frozen=True)
class _NodeFilter:
    kind: str | None
    needle: str | None

    @property
    def active(self) -> bool:
        return self.kind is not None or self.needle is not None

    def accepts(self, node: _Net | _End) -> bool:
        if self.kind is not None and node.kind != self.kind:
            return False
        return self.needle is None or self.needle in (node.name or "").lower()


def _counts(changes: Iterable[NodeDrift | EdgeDrift]) -> dict[ChangeKind, int]:
    counts: dict[ChangeKind, int] = {"created": 0, "updated": 0, "removed": 0}
    for change in changes:
        counts[change.change_kind] += 1
    return counts


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _is_legacy(scope: object) -> bool:
    return isinstance(scope, str) and scope.startswith("legacy:")


def _changed_keys(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, ...]:
    """Names of the fields and properties that differ, without the seen times."""
    old, new = before.get("properties"), after.get("properties")
    if isinstance(old, dict) and isinstance(new, dict):
        pairs = [
            (before, after, _SEEN_FIELDS | {"properties"}),
            (old, new, _SEEN_FIELDS),
        ]
    else:
        pairs = [(before, after, _SEEN_FIELDS)]
    changed = {
        str(key)
        for left, right, skip in pairs
        for key in left.keys() | right.keys()
        if key not in skip and left.get(key) != right.get(key)
    }
    return tuple(sorted(changed))


def _net_change(row: Row[Any]) -> _Net | None:
    """The net change of one asset, or ``None`` when it is no drift."""
    first = _deserialise_snapshot(row.first_snapshot)
    last = _deserialise_snapshot(row.last_snapshot)
    before, after = _snapshot_side(first, "before"), _snapshot_side(last, "after")
    change_kind = net_change_kind(row.first_kind, row.last_kind)
    changed_keys: tuple[str, ...] = ()
    if change_kind == "removed":
        if row.live_last_seen is not None:
            return None
        state = _snapshot_side(last, "before")
    else:
        state = after
        if change_kind == "updated":
            if before is None or after is None:
                return None
            changed_keys = _changed_keys(before, after)
            if not changed_keys:
                return None
    state = state or {}
    return _Net(
        id=_as_uuid(row.asset_key),
        change_kind=change_kind,
        state=state,
        changed_at=_as_utc(row.changed_at),
        changed_keys=changed_keys,
        legacy=_is_legacy(row.live_scope) or _is_legacy(state.get("source_scope")),
    )


def _text_in_snapshot(history: Any, name: str) -> ColumnElement[str]:
    """A field of the state after the change, or before it for a removal."""
    return func.coalesce(
        history.snapshot["after"][name].as_string(),
        history.snapshot["before"][name].as_string(),
    )


def _net_rows(
    source: Literal["node", "edge"],
    *,
    tenant_id: uuid.UUID,
    since: datetime,
    asset_id: uuid.UUID | None = None,
) -> Select[Any]:
    """One row per changed asset: its first and its last history row in the window.

    An asset is known by the id column of its rows. A hard delete clears that
    column, and the id then comes from the snapshot. A row with neither stands
    for itself, so two such removals never become one.
    """
    history: Any = GraphNodeHistory if source == "node" else GraphEdgeHistory
    live: Any = GraphNode if source == "node" else GraphEdge
    id_column = history.node_id if source == "node" else history.edge_id
    key = func.coalesce(
        func.replace(cast(id_column, String), "-", ""),
        func.nullif(func.replace(func.lower(_text_in_snapshot(history, "id")), "-", ""), ""),
        literal("row:", String) + cast(history.history_id, String),
    )
    in_window: list[ColumnElement[bool]] = [
        history.tenant_id == tenant_id,
        history.valid_from > since,
    ]
    if asset_id is not None:
        in_window.append(key == asset_id.hex)
    if source == "edge" and not _estate_graph_enabled():
        owner = and_(
            func.coalesce(_text_in_snapshot(history, "source"), "") == "auto",
            func.coalesce(_text_in_snapshot(history, "discovered_by"), "") == "stitcher",
        )
        in_window.append(not_(owner))
    ranked = (
        select(
            key.label("asset_key"),
            history.history_id.label("last_id"),
            func.first_value(history.history_id)
            .over(partition_by=key, order_by=(history.valid_from, history.history_id))
            .label("first_id"),
            func.row_number()
            .over(partition_by=key, order_by=(history.valid_from.desc(), history.history_id.desc()))
            .label("age"),
        )
        .where(*in_window)
        .subquery()
    )
    first, last = aliased(history), aliased(history)
    last_id_column = last.node_id if source == "node" else last.edge_id
    return (
        select(
            ranked.c.asset_key,
            first.change_kind.label("first_kind"),
            first.snapshot.label("first_snapshot"),
            last.change_kind.label("last_kind"),
            last.snapshot.label("last_snapshot"),
            last.valid_from.label("changed_at"),
            live.last_seen.label("live_last_seen"),
            (live.source_scope if source == "node" else literal(None, String)).label("live_scope"),
        )
        .join(first, first.history_id == ranked.c.first_id)
        .join(last, last.history_id == ranked.c.last_id)
        .outerjoin(live, and_(live.id == last_id_column, live.tenant_id == tenant_id))
        .where(ranked.c.age == 1)
        .order_by(last.valid_from.desc(), last.history_id.desc())
    )


async def _read_net_changes(
    session: AsyncSession,
    source: Literal["node", "edge"],
    *,
    tenant_id: uuid.UUID,
    since: datetime,
) -> tuple[list[_Net], bool]:
    """The net changes of one side, and whether the limit cut them."""
    statement = _net_rows(source, tenant_id=tenant_id, since=since).limit(MAX_CHANGED + 1)
    rows = (await session.execute(statement)).all()
    nets = [net for net in map(_net_change, rows[:MAX_CHANGED]) if net is not None]
    return nets, len(rows) > MAX_CHANGED


async def _read_ends(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    nodes: list[_Net],
    edges: list[_Net],
) -> dict[uuid.UUID, _End]:
    """What is known about each end of *edges*: from the graph, else from history."""
    ends = {n.id: _End(n.kind, n.name, n.legacy) for n in nodes if n.id is not None}
    wanted = {
        end
        for edge in edges
        for name in ("from_node_id", "to_node_id")
        if (end := _as_uuid(edge.state.get(name))) is not None
    }
    ids = sorted(wanted)
    for offset in range(0, len(ids), _LOOKUP_BATCH):
        rows = await session.execute(
            select(GraphNode.id, GraphNode.kind, GraphNode.name, GraphNode.source_scope).where(
                GraphNode.tenant_id == tenant_id,
                GraphNode.id.in_(ids[offset : offset + _LOOKUP_BATCH]),
            )
        )
        ends.update({r.id: _End(r.kind, r.name, _is_legacy(r.source_scope)) for r in rows})
    return ends


def _edge_drift(net: _Net, ends: dict[uuid.UUID, _End], wanted: _NodeFilter) -> EdgeDrift | None:
    """*net* as an edge change, or ``None`` when one of its ends rules it out.

    An end nobody knows passes when there is no filter. With a filter it does
    not: nothing shows that it matches.
    """
    ids = [_as_uuid(net.state.get(name)) for name in ("from_node_id", "to_node_id")]
    for end_id in ids:
        end = ends.get(end_id) if end_id is not None else None
        if end is None:
            if wanted.active:
                return None
        elif end.legacy or not wanted.accepts(end):
            return None
    return EdgeDrift(
        id=net.id,
        change_kind=net.change_kind,
        kind=net.kind,
        from_node_id=ids[0],
        to_node_id=ids[1],
        stitched=net.state.get("discovered_by") == "stitcher",
        changed_at=net.changed_at,
        changed_keys=net.changed_keys,
    )


def _older_than_history(since: datetime, now: datetime) -> bool:
    """Whether the window starts where the retention setting no longer keeps rows."""
    days = get_settings().topology_history_retention_days
    return days > 0 and since < now - timedelta(days=days)


async def compute_drift(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    since: datetime,
    kind: str | None = None,
    name_contains: str | None = None,
    now: datetime | None = None,
) -> DriftReport:
    """Every node and edge of the tenant that changed after *since*.

    *kind* and *name_contains* keep only matching nodes, and only edges whose two
    ends match. They apply after the limit, so a capped report stays marked as
    capped under a filter. *now* is the point the retention is counted from;
    a caller that took *since* from its own clock passes that same clock.

    Raises:
        ValueError: *since* is not before *now*.
    """
    since = _as_utc(since)
    now = _as_utc(now) if now is not None else datetime.now(UTC)
    if not since < now:
        raise ValueError(f"compute_drift requires since < now; got since={since!r}, now={now!r}")
    wanted = _NodeFilter(kind or None, name_contains.lower() if name_contains else None)
    nodes, nodes_cut = await _read_net_changes(session, "node", tenant_id=tenant_id, since=since)
    edges, edges_cut = await _read_net_changes(session, "edge", tenant_id=tenant_id, since=since)
    ends = await _read_ends(session, tenant_id=tenant_id, nodes=nodes, edges=edges)
    edge_changes = (_edge_drift(net, ends, wanted) for net in edges)
    return DriftReport(
        since=since,
        nodes=tuple(
            NodeDrift(
                id=net.id,
                change_kind=net.change_kind,
                kind=net.kind,
                name=net.name,
                target_id=_as_uuid(net.state.get("target_id")),
                changed_at=net.changed_at,
                changed_keys=net.changed_keys,
            )
            for net in nodes
            if not net.legacy and wanted.accepts(net)
        ),
        edges=tuple(edge for edge in edge_changes if edge is not None),
        capped=nodes_cut or edges_cut,
        older_than_history=_older_than_history(since, now),
    )


def _without_secrets(properties: object) -> dict[str, Any]:
    """*properties* with secrets hidden. A failure is raised, never answered with raw values."""
    if not isinstance(properties, dict):
        return {}
    clean = redact(
        scrub_secret_fields(properties, hide_numbers=True), get_default_policy()
    ).redacted
    hidden = hide_secret_key_value_leaves(clean, in_sentences=True)
    return dict(hidden)


async def removed_asset_detail(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    since: datetime,
) -> RemovedAssetDetail | None:
    """The last known state of a node that was removed after *since*.

    ``None`` when the tenant has no such removal: the node is live, came back,
    was removed earlier, was set aside by the scope cut-over, or belongs to
    another tenant. The cases are not told apart, so the answer never says that
    another tenant has the id.
    """
    statement = _net_rows("node", tenant_id=tenant_id, since=_as_utc(since), asset_id=node_id)
    row = (await session.execute(statement)).one_or_none()
    net = _net_change(row) if row is not None else None
    if net is None or net.change_kind != "removed" or net.legacy:
        return None

    def text_of(name: str) -> str | None:
        value = net.state.get(name)
        return None if value is None else str(value)

    return RemovedAssetDetail(
        id=node_id,
        kind=net.kind,
        name=net.name,
        target_id=_as_uuid(net.state.get("target_id")),
        source=text_of("source"),
        discovered_by=text_of("discovered_by"),
        first_seen=text_of("first_seen"),
        last_seen=text_of("last_seen"),
        removed_at=net.changed_at,
        properties=_without_secrets(net.state.get("properties")),
    )
