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

Used by:
* ``topology/explore.py`` + MCP ``query_topology`` (``search``, ``inspect``,
  ``impact``) so agents see live sensor health alongside blast radius.
* ``ui/routes/topology/graph.py`` + ``detail.py`` so operators see live
  green/amber/red status rings directly on the topology canvas and full
  sensor cards inside the node inspector.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import GraphEdge, GraphNode, Sensor, Target

__all__ = [
    "AttachedSensor",
    "NodeHealth",
    "compute_propagated_health",
    "load_tenant_node_health",
    "worst_health_state",
]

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
        }


@dataclass
class NodeHealth:
    """Aggregated sensor health for a single :class:`GraphNode`."""

    node_id: uuid.UUID
    state: str = "none"
    propagated_state: str = "none"
    propagated_from: list[str] = field(default_factory=list)
    sensors: list[AttachedSensor] = field(default_factory=list)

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


def _extract_sensor_target_refs(
    target_blob: dict[str, Any] | None,
) -> tuple[uuid.UUID | None, str | None]:
    if not isinstance(target_blob, dict):
        return None, None
    raw_id = target_blob.get("id") or target_blob.get("target_id")
    parsed_id: uuid.UUID | None = None
    if isinstance(raw_id, str):
        try:
            parsed_id = uuid.UUID(raw_id)
        except ValueError:
            parsed_id = None
    elif isinstance(raw_id, uuid.UUID):
        parsed_id = raw_id
    raw_name = target_blob.get("name") or target_blob.get("target_name")
    parsed_name = raw_name if isinstance(raw_name, str) and raw_name else None
    return parsed_id, parsed_name


async def _target_ids_by_reference(
    session: AsyncSession,
    tenant_id: uuid.UUID,
) -> tuple[dict[str, uuid.UUID], dict[str, set[uuid.UUID]]]:
    """Live targets of *tenant_id* by exact name, and by exact alias.

    The same rules as :func:`~meho_backplane.targets.resolver.resolve_target`,
    which the sensor service uses: a name wins over an alias, and an alias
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


async def load_tenant_node_health(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    nodes: list[GraphNode] | None = None,
) -> dict[uuid.UUID, NodeHealth]:
    """Load live sensor health keyed by ``graph_node.id`` for *tenant_id*."""
    sensors = (
        (
            await session.execute(
                select(Sensor).where(
                    Sensor.tenant_id == tenant_id,
                    Sensor.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    if not sensors:
        return {}

    if nodes is None:
        target_nodes = (
            (
                await session.execute(
                    select(GraphNode).where(
                        GraphNode.tenant_id == tenant_id,
                        GraphNode.kind == "target",
                        GraphNode.last_seen.is_not(None),
                        or_(
                            GraphNode.source_scope.is_(None),
                            GraphNode.source_scope.not_like("legacy:%"),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
    else:
        target_nodes = [n for n in nodes if n.kind == "target"]

    target_node_by_target_id: dict[uuid.UUID, uuid.UUID] = {
        tn.target_id: tn.id for tn in target_nodes if tn.target_id is not None
    }
    by_name: dict[str, uuid.UUID] = {}
    by_alias: dict[str, set[uuid.UUID]] = {}
    if any(sensor.graph_node_id is None and sensor.target for sensor in sensors):
        by_name, by_alias = await _target_ids_by_reference(session, tenant_id)

    grouped: dict[uuid.UUID, list[AttachedSensor]] = defaultdict(list)
    for sensor in sensors:
        bound_node_id = sensor.graph_node_id
        direct = bound_node_id is not None
        if bound_node_id is None:
            tid, tname = _extract_sensor_target_refs(sensor.target)
            if tid is None and tname is not None:
                tid = _resolve_target_reference(tname, by_name, by_alias)
            if tid is not None:
                bound_node_id = target_node_by_target_id.get(tid)
        if bound_node_id is None:
            continue
        norm_state = _normalize_state(sensor.last_state)
        grouped[bound_node_id].append(
            AttachedSensor(
                id=sensor.id,
                name=sensor.name,
                op_id=sensor.op_id,
                state=norm_state,
                severity=(sensor.severity or "critical").lower(),
                status=(sensor.status or "active").lower(),
                last_value=sensor.last_value,
                last_evaluated_at=sensor.last_evaluated_at,
                state_since=sensor.state_since,
                direct_binding=direct,
            )
        )

    out: dict[uuid.UUID, NodeHealth] = {}
    for nid, attached in grouped.items():
        attached.sort(key=lambda s: (-_STATE_RANK.get(s.state, 0), s.name.lower()))
        out[nid] = NodeHealth(
            node_id=nid,
            state=worst_health_state([s.state for s in attached]),
            sensors=attached,
        )
    return out


#: Edge kinds along which a dependency failure propagates to a dependent node.
_PROPAGATION_EDGE_KINDS: Final[frozenset[str]] = frozenset(
    {"runs-on", "mounts", "routes-through", "depends-on", "authenticates-via", "same-as"}
)


def compute_propagated_health(
    health_map: dict[uuid.UUID, NodeHealth],
    edges: list[GraphEdge],
    node_names: dict[uuid.UUID, str],
) -> dict[uuid.UUID, NodeHealth]:
    """Propagate ``critical`` / ``warning`` health upstream along dependency edges.

    If node ``A --runs-on--> B`` (or ``mounts`` / ``depends-on`` / ``routes-through``)
    and ``B`` is ``critical``, ``A`` receives ``propagated_state='warning'`` (or
    ``'critical'`` when directly dependent on a ``critical`` node) and records
    ``B`` in ``propagated_from`` so UI & agents can trace root cause immediately.
    """
    # Build reverse adjacency: dependency -> list of dependent node ids
    dependents_of: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for edge in edges:
        if (
            edge.last_seen is None
            or edge.kind not in _PROPAGATION_EDGE_KINDS
            or (edge.properties or {}).get("superseded_by")
        ):
            continue
        dependents_of[edge.to_node_id].append(edge.from_node_id)
        if edge.kind == "same-as":
            dependents_of[edge.from_node_id].append(edge.to_node_id)

    # Seed BFS from every directly unhealthy node (bounded to 4 hops to prevent noise)
    sources = [
        (nid, nh.state, node_names.get(nid, str(nid)))
        for nid, nh in health_map.items()
        if nh.state in ("critical", "warning")
    ]
    for source_id, source_state, source_label in sources:
        visited: set[uuid.UUID] = {source_id}
        frontier = [source_id]
        for _hop in range(4):
            next_frontier: list[uuid.UUID] = []
            for current in frontier:
                for dep_id in dependents_of.get(current, ()):
                    if dep_id in visited:
                        continue
                    visited.add(dep_id)
                    next_frontier.append(dep_id)
                    entry = health_map.get(dep_id)
                    if entry is None:
                        entry = NodeHealth(node_id=dep_id)
                        health_map[dep_id] = entry
                    if _STATE_RANK.get(source_state, 0) > _STATE_RANK.get(
                        entry.propagated_state, 0
                    ):
                        entry.propagated_state = source_state
                    if source_label not in entry.propagated_from and len(entry.propagated_from) < 5:
                        entry.propagated_from.append(source_label)
            frontier = next_frontier
            if not frontier:
                break
    return health_map
