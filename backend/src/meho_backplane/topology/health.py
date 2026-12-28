# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Live sensor health overlay and dependency-health propagation for Topology.

Links :class:`~meho_backplane.db.models.Sensor` rows onto
:class:`~meho_backplane.db.models.GraphNode` rows in two ways:

1. **Direct binding** -- ``sensor.graph_node_id`` explicitly pins a sensor
   (e.g. datastore capacity on ``ds-nvme-01``, VM snapshot age on
   ``db-prod-01``) to a specific topology node.
2. **Target fallback** -- when ``sensor.graph_node_id`` is ``NULL``, a sensor
   carrying ``sensor.target`` (``{"id": "<uuid>"}`` or ``{"name": "..."}``)
   automatically binds to that target's root ``kind='target'`` topology node.
   A name resolves by the target's name or alias, as the sensor service
   resolves it.

:func:`load_estate_health` is the one way to read health. It starts at the
nodes whose own sensors fail and reads only the edges within
:data:`PROPAGATION_HOPS` of them, never the whole graph. So every view of
the topology gets the same answer.

A sensor that is late (its next run is overdue, the same rule as on a
Dashboard) no longer proves that a node is healthy: its old ``ok`` counts as
``unknown``. An old failure stays a failure.

Used by:
* ``topology/explore.py`` + MCP ``query_topology`` (``search``, ``inspect``,
  ``impact``) so agents see live sensor health alongside blast radius.
* ``topology/estate_status.py`` and ``topology/focus_unhealthy.py`` for the
  health on the estate page.
* ``ui/routes/topology/detail.py`` so operators see full sensor cards inside
  the node drawer.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import JSON, ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from meho_backplane.checks.rollup import is_overdue
from meho_backplane.db.models import GraphEdge, GraphNode, Sensor, SensorStatus, Target
from meho_backplane.topology.identity_mode import NOT_LEGACY_SCOPE, not_legacy_scope

__all__ = [
    "PROPAGATION_HOPS",
    "AttachedSensor",
    "EstateHealth",
    "HealthStatus",
    "NodeFilter",
    "NodeHealth",
    "chunked",
    "compute_propagated_health",
    "load_estate_health",
    "worst_health_state",
]

#: How many edges a failure travels, at most.
PROPAGATION_HOPS: Final[int] = 4

#: Most names in ``propagated_from``.
_MAX_SOURCES_SHOWN: Final[int] = 5

#: Ids per SQL ``IN (...)`` list; PostgreSQL allows 32,767 bind parameters.
_IDS_PER_QUERY: Final[int] = 5_000

_STATE_RANK: Final[dict[str, int]] = {
    "critical": 4,
    "warning": 3,
    "unknown": 2,
    "ok": 1,
    "none": 0,
}

#: Map MEHO's ``CheckState`` vocabulary (``degraded`` / ``skip``) onto the
#: compact topology overlay states (``critical`` / ``warning`` / ``ok`` / ``unknown`` / ``none``).
_STATE_ALIASES: Final[dict[str, str]] = {
    "degraded": "warning",
    "warn": "warning",
    "skip": "none",
}


#: What a node's own sensors say:
#:
#: * ``critical`` / ``warning`` / ``healthy`` -- the worst state they report.
#: * ``unknown`` -- it has a sensor, but none gives an answer (no result, late,
#:   skipped or paused).
#: * ``unmonitored`` -- it has no sensor.
HealthStatus = Literal["critical", "warning", "unknown", "healthy", "unmonitored"]


def _normalize_state(state: str | None) -> str:
    raw = (state or "unknown").strip().lower()
    raw = _STATE_ALIASES.get(raw, raw)
    return raw if raw in _STATE_RANK else "unknown"


def worst_health_state(states: list[str]) -> str:
    """Return the worst health state from *states*, or ``'none'`` if empty."""
    best = "none"
    best_rank = 0
    for state in states:
        norm = _normalize_state(state)
        rank = _STATE_RANK.get(norm, 2)
        if rank > best_rank:
            best = norm
            best_rank = rank
    return best


@dataclass(frozen=True)
class AttachedSensor:
    """Compact live projection of one Sensor bound to a topology node."""

    id: uuid.UUID
    name: str
    op_id: str
    state: str
    severity: str
    status: str
    last_value: Any
    last_evaluated_at: datetime | None
    state_since: datetime | None
    direct_binding: bool
    #: The next run is overdue, so ``state`` may be out of date.
    late: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "name": self.name,
            "op_id": self.op_id,
            "state": self.state,
            "severity": self.severity,
            "status": self.status,
            "last_value": self.last_value,
            "last_evaluated_at": (
                self.last_evaluated_at.isoformat() if self.last_evaluated_at else None
            ),
            "state_since": self.state_since.isoformat() if self.state_since else None,
            "direct_binding": self.direct_binding,
            "late": self.late,
        }


@dataclass
class NodeHealth:
    """Aggregated sensor health for a single :class:`GraphNode`."""

    node_id: uuid.UUID
    state: str = "none"
    propagated_state: str = "none"
    propagated_from: list[str] = field(default_factory=list)
    sensors: list[AttachedSensor] = field(default_factory=list)
    #: Paused sensors of the node. They are not in ``sensors`` and give no state.
    paused_count: int = 0

    @property
    def sensor_count(self) -> int:
        return len(self.sensors)

    @property
    def critical_count(self) -> int:
        return sum(1 for s in self.sensors if s.state == "critical")

    @property
    def warning_count(self) -> int:
        return sum(1 for s in self.sensors if s.state == "warning")

    @property
    def failing_count(self) -> int:
        return self.critical_count + self.warning_count

    @property
    def status(self) -> HealthStatus:
        """What the node's own sensors say; never what reaches it from another node."""
        if self.state == "critical":
            return "critical"
        if self.state == "warning":
            return "warning"
        if self.state == "ok":
            return "healthy"
        return "unknown" if self.sensors or self.paused_count else "unmonitored"

    @property
    def effective_state(self) -> str:
        return worst_health_state([self.state, self.propagated_state])

    def to_dict(self, *, include_sensors: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state,
            "effective_state": self.effective_state,
            "sensor_count": self.sensor_count,
            "critical_count": self.critical_count,
            "warning_count": self.warning_count,
            "failing_count": self.failing_count,
        }
        if self.propagated_state != "none":
            payload["propagated_state"] = self.propagated_state
            payload["propagated_from"] = list(self.propagated_from)
        if include_sensors:
            payload["sensors"] = [s.to_dict() for s in self.sensors]
        return payload


@dataclass(frozen=True)
class EstateHealth:
    """Health of one tenant's graph.

    ``by_node`` has an entry only for nodes with a sensor or with a failure
    that reaches them. ``sensor_count`` counts every sensor of the tenant,
    also paused ones and those that belong to no node.
    """

    by_node: dict[uuid.UUID, NodeHealth]
    sensor_count: int


#: The condition for the nodes that a caller may see, for a (possibly aliased)
#: :class:`~meho_backplane.db.models.GraphNode`.
NodeFilter = Callable[[type[GraphNode]], ColumnElement[bool]]


def chunked(ids: Collection[uuid.UUID]) -> Iterator[list[uuid.UUID]]:
    """*ids* in lists short enough for one SQL ``IN (...)``."""
    ordered = sorted(ids)
    for start in range(0, len(ordered), _IDS_PER_QUERY):
        yield ordered[start : start + _IDS_PER_QUERY]


def _sensor_target_name(target_blob: Any) -> str | None:
    """The target name the sensor runner calls with, read from the stored target.

    The runner reads the same value as ``call_operation``: a plain string, or
    the ``name`` of an object. Other keys of the object (an ``id``) never
    pick the target.
    """
    if isinstance(target_blob, str):
        return target_blob or None
    if isinstance(target_blob, dict):
        name = target_blob.get("name")
        return name if isinstance(name, str) and name else None
    return None


async def _target_ids_by_reference(
    session: AsyncSession,
    tenant_id: uuid.UUID,
) -> tuple[dict[str, uuid.UUID], dict[str, set[uuid.UUID]]]:
    """Live targets of *tenant_id* by exact name, and by exact alias.

    The same rules as :func:`~meho_backplane.targets.resolver.resolve_target`,
    which the sensor runner uses: a name wins over an alias, and an alias
    that two targets share names neither.
    """
    rows = (
        await session.execute(
            select(Target.id, Target.name, Target.aliases).where(
                Target.tenant_id == tenant_id,
                Target.deleted_at.is_(None),
            )
        )
    ).all()
    by_name: dict[str, uuid.UUID] = {}
    by_alias: dict[str, set[uuid.UUID]] = defaultdict(set)
    for target_id, name, aliases in rows:
        by_name[name] = target_id
        for alias in aliases or ():
            by_alias[alias].add(target_id)
    return by_name, by_alias


def _resolve_target_reference(
    name: str,
    by_name: dict[str, uuid.UUID],
    by_alias: dict[str, set[uuid.UUID]],
) -> uuid.UUID | None:
    """The target ID *name* stands for, or ``None`` when it names none or several."""
    if name in by_name:
        return by_name[name]
    alias_hits = by_alias.get(name, set())
    return next(iter(alias_hits)) if len(alias_hits) == 1 else None


def _attached(sensor: Sensor, now: datetime) -> AttachedSensor:
    late = is_overdue(sensor.next_fire_at, now)
    state = _normalize_state(sensor.last_state)
    return AttachedSensor(
        id=sensor.id,
        name=sensor.name,
        op_id=sensor.op_id,
        state="unknown" if late and state == "ok" else state,
        severity=(sensor.severity or "critical").lower(),
        status=(sensor.status or "active").lower(),
        last_value=sensor.last_value,
        last_evaluated_at=sensor.last_evaluated_at,
        state_since=sensor.state_since,
        direct_binding=sensor.graph_node_id is not None,
        late=late,
    )


async def _target_node_ids(
    session: AsyncSession, tenant_id: uuid.UUID, sensors: Iterable[Sensor]
) -> dict[str, uuid.UUID]:
    """The live ``target`` node for each target name that *sensors* call."""
    names = {
        name
        for sensor in sensors
        if sensor.graph_node_id is None and (name := _sensor_target_name(sensor.target))
    }
    if not names:
        return {}
    by_name, by_alias = await _target_ids_by_reference(session, tenant_id)
    rows = await session.execute(
        select(GraphNode.target_id, GraphNode.id)
        .where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.kind == "target",
            GraphNode.target_id.is_not(None),
            GraphNode.last_seen.is_not(None),
            NOT_LEGACY_SCOPE,
        )
        .order_by(GraphNode.id)
    )
    node_by_target = {row.target_id: row.id for row in rows}
    found: dict[str, uuid.UUID] = {}
    for name in names:
        target_id = _resolve_target_reference(name, by_name, by_alias)
        if target_id in node_by_target:
            found[name] = node_by_target[target_id]
    return found


async def _load_sensor_health(
    session: AsyncSession, tenant_id: uuid.UUID, now: datetime
) -> EstateHealth:
    """Health from each node's own sensors only."""
    sensors = (
        (
            await session.execute(
                select(Sensor)
                .options(
                    load_only(
                        Sensor.name,
                        Sensor.op_id,
                        Sensor.target,
                        Sensor.graph_node_id,
                        Sensor.status,
                        Sensor.severity,
                        Sensor.last_state,
                        Sensor.last_value,
                        Sensor.last_evaluated_at,
                        Sensor.state_since,
                        Sensor.next_fire_at,
                    )
                )
                .where(Sensor.tenant_id == tenant_id)
            )
        )
        .scalars()
        .all()
    )
    target_nodes = await _target_node_ids(session, tenant_id, sensors)
    by_node: dict[uuid.UUID, NodeHealth] = {}
    for sensor in sensors:
        node_id = sensor.graph_node_id
        if node_id is None:
            node_id = target_nodes.get(_sensor_target_name(sensor.target) or "")
        if node_id is None:
            continue
        health = by_node.setdefault(node_id, NodeHealth(node_id))
        if sensor.status == SensorStatus.ACTIVE.value:
            health.sensors.append(_attached(sensor, now))
        else:
            health.paused_count += 1
    for health in by_node.values():
        health.sensors.sort(key=lambda s: (-_STATE_RANK.get(s.state, 0), s.name.lower()))
        health.state = worst_health_state([s.state for s in health.sensors])
    return EstateHealth(by_node=by_node, sensor_count=len(sensors))


#: Edge kinds along which a dependency failure propagates to a dependent node.
_PROPAGATION_EDGE_KINDS: Final[frozenset[str]] = frozenset(
    {"runs-on", "mounts", "routes-through", "depends-on", "authenticates-via", "same-as"}
)

#: ``(dependency, dependent)``: a failure goes from the first to the second.
DependencyLink = tuple[uuid.UUID, uuid.UUID]


async def _links_near(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    failing: Collection[uuid.UUID],
    visible: NodeFilter | None,
) -> set[DependencyLink]:
    """The links within :data:`PROPAGATION_HOPS` of the *failing* nodes.

    One query per hop. Only live edges that nobody replaced count, and only
    between two live nodes of the tenant that are not ``legacy:``.
    """
    from_node, to_node = aliased(GraphNode), aliased(GraphNode)
    stmt = (
        select(GraphEdge.from_node_id, GraphEdge.to_node_id, GraphEdge.kind)
        .join(from_node, from_node.id == GraphEdge.from_node_id)
        .join(to_node, to_node.id == GraphEdge.to_node_id)
        .where(
            GraphEdge.tenant_id == tenant_id,
            GraphEdge.last_seen.is_not(None),
            GraphEdge.kind.in_(sorted(_PROPAGATION_EDGE_KINDS)),
            or_(
                GraphEdge.properties["superseded_by"].is_(None),
                GraphEdge.properties["superseded_by"] == JSON.NULL,
            ),
            *(
                condition
                for node in (from_node, to_node)
                for condition in (
                    node.tenant_id == tenant_id,
                    node.last_seen.is_not(None),
                    not_legacy_scope(node.source_scope),
                    *((visible(node),) if visible else ()),
                )
            ),
        )
    )
    links: set[DependencyLink] = set()
    reached = set(failing)
    frontier = set(failing)
    for _hop in range(PROPAGATION_HOPS):
        found: set[DependencyLink] = set()
        for chunk in chunked(frontier):
            rows = await session.execute(
                stmt.where(
                    or_(
                        GraphEdge.to_node_id.in_(chunk),
                        and_(GraphEdge.kind == "same-as", GraphEdge.from_node_id.in_(chunk)),
                    )
                )
            )
            for from_id, to_id, kind in rows:
                found.add((to_id, from_id))
                if kind == "same-as":
                    found.add((from_id, to_id))
        links |= found
        frontier = {dependent for dependency, dependent in found if dependency in frontier}
        frontier -= reached
        reached |= frontier
    return links


def compute_propagated_health(
    health_map: dict[uuid.UUID, NodeHealth],
    links: Iterable[DependencyLink],
    node_names: dict[uuid.UUID, str],
) -> dict[uuid.UUID, NodeHealth]:
    """Propagate ``critical`` / ``warning`` health upstream along dependency links.

    If node ``A --runs-on--> B`` (or ``mounts`` / ``depends-on`` / ``routes-through``)
    and ``B`` is ``critical``, ``A`` receives ``propagated_state='critical'`` and
    records ``B`` in ``propagated_from`` so UI & agents can trace root cause
    immediately. A ``warning`` stays a ``warning``. The worst sources come
    first in ``propagated_from``, then by name.
    """
    dependents_of: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for dependency, dependent in links:
        dependents_of[dependency].append(dependent)

    # Worst first, so a lower rank is a worse source.
    sources = sorted(
        (-_STATE_RANK[nh.state], node_names.get(nid, str(nid)), nid)
        for nid, nh in health_map.items()
        if nh.state in ("critical", "warning")
    )
    # All sources walk together, and a node keeps and passes on only its worst
    # ones: a large outage costs one walk, not one walk per failing node. One
    # more than shown, because a node does not count as its own source.
    keep = _MAX_SOURCES_SHOWN + 1
    reached: dict[uuid.UUID, set[int]] = {
        nid: {rank} for rank, (_state, _name, nid) in enumerate(sources)
    }
    arriving = {nid: set(ranks) for nid, ranks in reached.items()}
    for _hop in range(PROPAGATION_HOPS):
        moving: dict[uuid.UUID, set[int]] = defaultdict(set)
        for dependency, ranks in arriving.items():
            for dependent in dependents_of.get(dependency, ()):
                moving[dependent] |= ranks
        arriving = {}
        for node_id, ranks in moving.items():
            before = reached.get(node_id, set())
            worst = set(sorted(before | ranks)[:keep])
            if worst - before:
                arriving[node_id] = worst - before
                reached[node_id] = worst

    for node_id, ranks in reached.items():
        others = [sources[rank] for rank in sorted(ranks) if sources[rank][2] != node_id]
        if not others:
            continue
        entry = health_map.setdefault(node_id, NodeHealth(node_id=node_id))
        entry.propagated_state = health_map[others[0][2]].state
        names = [name for _state, name, _nid in others[:_MAX_SOURCES_SHOWN]]
        entry.propagated_from = list(dict.fromkeys(names))
    return health_map


async def load_estate_health(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    now: datetime | None = None,
    visible: NodeFilter | None = None,
) -> EstateHealth:
    """Own and propagated health of the tenant's graph. A failed read raises.

    An entry can be for a node that is no longer live, when a sensor is still
    pinned to it. Its failure reaches no other node.

    *visible* is for a caller that may not see every node. A node it leaves
    out has no entry, and no failure starts at that node or passes through it.
    ``sensor_count`` still counts every sensor of the tenant.
    """
    health = await _load_sensor_health(
        session, tenant_id, now if now is not None else datetime.now(UTC)
    )
    if visible is not None:
        shown: set[uuid.UUID] = set()
        for chunk in chunked(health.by_node):
            shown.update(
                await session.scalars(
                    select(GraphNode.id).where(
                        GraphNode.tenant_id == tenant_id,
                        GraphNode.id.in_(chunk),
                        visible(GraphNode),
                    )
                )
            )
        for node_id in health.by_node.keys() - shown:
            del health.by_node[node_id]
    failing = [nid for nid, nh in health.by_node.items() if nh.state in ("critical", "warning")]
    links = await _links_near(session, tenant_id, failing, visible)
    if links:
        names: dict[uuid.UUID, str] = {}
        for chunk in chunked(failing):
            rows = await session.execute(
                select(GraphNode.id, GraphNode.name).where(
                    GraphNode.tenant_id == tenant_id, GraphNode.id.in_(chunk)
                )
            )
            names.update((row.id, row.name) for row in rows)
        compute_propagated_health(health.by_node, links, names)
    return health
