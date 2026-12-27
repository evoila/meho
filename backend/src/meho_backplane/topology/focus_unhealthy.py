# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only the nodes that need a look, and what each of them is on.

A node is listed when

* its own sensors say ``critical`` or ``warning`` (a check calls this
  ``degraded``);
* such a failure reaches it from something it depends on;
* it has a sensor, but none with an answer that still counts: late, paused,
  skipped or without a result. Its ``status`` is ``unknown``.

The rules are those of
:func:`~meho_backplane.topology.health.load_estate_health`, so every view says
the same.

**Context.** For each listed node the answer has the edges to what it is in,
runs on or depends on, one hop far, and the nodes at the end of them.
``context`` tells such a node apart. So a view can draw where a failure comes
from without the rest of the graph.

**"Nothing is wrong" and "nobody can tell"** are two answers. ``sensor_health``
says which one it is: an empty list with ``unavailable`` means that no node
has a sensor.

**Limits.** The counts are always exact. At most
:data:`MAX_UNHEALTHY_NODES` nodes are listed: own failures first, then the
worst, then by name. The nodes without an answer come after all failures.

**Left out:** what :mod:`~meho_backplane.topology.focus` leaves out. A failure
of a node that the caller may not see is not counted, also not where it would
reach a node that the caller sees.

A failed read raises. It never gives a list without failures.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

import sqlalchemy as sa
from pydantic import Field
from sqlalchemy.engine import Row
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import GraphNode
from meho_backplane.topology import focus
from meho_backplane.topology.focus import (
    FocusEdge,
    FocusRead,
    _Answer,
    _focus_edge,
    _live_node,
    open_focus_read,
)
from meho_backplane.topology.health import (
    EstateHealth,
    HealthStatus,
    NodeHealth,
    chunked,
    load_estate_health,
)
from meho_backplane.topology.identity_mode import not_legacy_scope

__all__ = [
    "MAX_UNHEALTHY_NODES",
    "FocusUnhealthy",
    "SensorHealth",
    "TopologyHealthUnavailableError",
    "UnhealthyCounts",
    "UnhealthyLimit",
    "UnhealthyNode",
    "read_unhealthy",
]

#: Most listed nodes in one answer, without the context nodes.
MAX_UNHEALTHY_NODES: Final[int] = 250

#: Whether the sensors can say what is wrong:
#:
#: * ``available`` -- every node with a sensor has an answer.
#: * ``partial`` -- some nodes with a sensor have no answer.
#: * ``unavailable`` -- no node has an answer: there is no sensor, or all are
#:   paused, skipped, late or without a result.
SensorHealth = Literal["available", "partial", "unavailable"]

#: Why ``complete`` is false:
#:
#: * ``node_limit`` -- more than :data:`MAX_UNHEALTHY_NODES` nodes need a look.
#: * ``edge_limit`` -- the listed nodes have more edges than one answer holds.
#: * ``time_limit`` -- the database took too long to read the edges.
UnhealthyLimit = Literal["node_limit", "edge_limit", "time_limit"]

_FAILING: Final = ("critical", "warning")


class TopologyHealthUnavailableError(RuntimeError):
    """The sensor health could not be read, so MEHO cannot say what is healthy."""


class UnhealthyCounts(_Answer):
    """All nodes that need a look, also those that are not listed."""

    critical: int = Field(description="Nodes whose own sensors say critical.")
    warning: int = Field(description="Nodes whose own sensors say warning.")
    impacted_critical: int = Field(
        description="Nodes with no failure of their own that depend on a critical node."
    )
    impacted_warning: int = Field(
        description="Nodes with no failure of their own that depend on a node with a warning."
    )
    monitored: int = Field(description="Nodes with a sensor, healthy or not.")
    no_answer: int = Field(description="Nodes with a sensor that gives no answer.")


class UnhealthyNode(_Answer):
    """A node that needs a look, or one that such a node is on."""

    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None = Field(description="Null when the node is on no target.")
    target_name: str | None
    status: HealthStatus = Field(description="What the node's own sensors say.")
    impact: Literal["critical", "warning"] | None = Field(
        description="The worst failure that reaches the node from what it depends on."
    )
    impact_from: list[str] = Field(
        description="Names of the failing nodes that reach it, at most five."
    )
    context: bool = Field(
        description="True when the node is here only because a listed node is on it. Its "
        "`status` can still need a look when `limit_reason` is `node_limit`."
    )


class FocusUnhealthy(_Answer):
    """The part of the graph where something fails."""

    mode: Literal["unhealthy"]
    sensor_health: SensorHealth = Field(
        description="Whether the sensors can tell. With `unavailable` an empty list does "
        "not mean that all is well: no node has a sensor."
    )
    counts: UnhealthyCounts
    complete: bool = Field(description="True when nothing is left out of the lists.")
    limit_reason: UnhealthyLimit | None = Field(description="Why `complete` is false.")
    nodes: list[UnhealthyNode] = Field(
        description="Own failures first, then nodes that a failure reaches, then nodes "
        "whose sensors give no answer. Critical before warning, then by name. Context nodes last."
    )
    edges: list[FocusEdge] = Field(
        description="What each listed node is in, runs on or depends on. `from` depends on `to`."
    )


@dataclass(frozen=True, slots=True)
class _Found:
    id: uuid.UUID
    kind: str
    name: str
    target_id: uuid.UUID | None


async def read_unhealthy(operator: Operator, *, now: datetime | None = None) -> FocusUnhealthy:
    """The nodes of the tenant that need a look and that *operator* may see.

    Raises :class:`TopologyHealthUnavailableError` when the sensor health cannot
    be read, and :class:`~meho_backplane.targets.caller_view.NoTargetViewError`
    when no target view is bound.
    """
    async with open_focus_read(operator) as read:
        health = await _load_health(read, now)
        failing = await _load_failing(read, health)
        shown = failing[:MAX_UNHEALTHY_NODES]
        rows = await _load_context(read, [node.id for node in shown])

    limit: UnhealthyLimit | None = "node_limit" if len(failing) > len(shown) else None
    if rows is None:
        limit, rows = "time_limit", []
    elif len(rows) > focus.MAX_FOCUS_EDGES:
        limit, rows = "edge_limit", rows[: focus.MAX_FOCUS_EDGES]

    listed = {node.id for node in shown}
    context = {
        row.far_id: _Found(row.far_id, row.kind, row.name, row.target_id)
        for row in rows
        if row.far_id not in listed
    }
    labels = read.visibility.labels

    def answer(node: _Found) -> UnhealthyNode:
        own = health.by_node.get(node.id) or NodeHealth(node.id)
        return UnhealthyNode(
            id=node.id,
            kind=node.kind,
            name=node.name,
            target_id=node.target_id if node.target_id in labels else None,
            target_name=labels.get(node.target_id) if node.target_id else None,
            status=own.status,
            impact=_impact(own),
            impact_from=own.propagated_from if _impact(own) else [],
            context=node.id not in listed,
        )

    counts = _count(health, failing)
    return FocusUnhealthy(
        mode="unhealthy",
        sensor_health=_sensor_health(counts),
        counts=counts,
        complete=limit is None,
        limit_reason=limit,
        nodes=[
            answer(node)
            for node in (*shown, *sorted(context.values(), key=lambda n: (n.name, n.id)))
        ],
        edges=sorted({row.edge_id: _focus_edge(row) for row in rows}.values(), key=lambda e: e.id),
    )


async def _load_health(read: FocusRead, now: datetime | None) -> EstateHealth:
    """Health of the live nodes that the caller may see."""

    def visible(node: type[GraphNode]) -> sa.ColumnElement[bool]:
        in_view = read.visibility.node_condition(node)
        live = sa.and_(node.last_seen.is_not(None), not_legacy_scope(node.source_scope))
        return live if in_view is None else sa.and_(live, in_view)

    try:
        return await load_estate_health(read.session, read.tenant_id, now=now, visible=visible)
    except (SQLAlchemyError, OSError) as exc:
        raise TopologyHealthUnavailableError from exc


def _impact(health: NodeHealth) -> Literal["critical", "warning"] | None:
    if health.propagated_state == "critical":
        return "critical"
    return "warning" if health.propagated_state == "warning" else None


def _rank(health: NodeHealth) -> tuple[int, bool]:
    """Own failures first, no answer last; critical before warning."""
    if health.status in _FAILING:
        return 0, health.status != "critical"
    impact = _impact(health)
    return (1, impact != "critical") if impact else (2, False)


async def _load_failing(read: FocusRead, health: EstateHealth) -> list[_Found]:
    """Every node that needs a look, the most important first."""
    ids = {
        node_id
        for node_id, node in health.by_node.items()
        if node.status in (*_FAILING, "unknown") or _impact(node)
    }
    found: list[_Found] = []
    for chunk in chunked(ids):
        rows = await read.session.execute(
            sa.select(GraphNode.id, GraphNode.kind, GraphNode.name, GraphNode.target_id).where(
                GraphNode.id.in_(chunk), *_live_node(read.tenant_id, read.visibility)
            )
        )
        found += [_Found(row.id, row.kind, row.name, row.target_id) for row in rows]
    return sorted(found, key=lambda n: (*_rank(health.by_node[n.id]), n.name, n.id))


async def _load_context(read: FocusRead, shown: Collection[uuid.UUID]) -> list[Row[Any]] | None:
    """The edges from the *shown* nodes to what they are on, or ``None`` when time is up.

    Edges between two shown nodes come first.
    """
    if not shown:
        return []
    statement = focus._step(read.tenant_id, "upstream", shown, shown, (), None, read.visibility)
    return await focus._read(read.session, statement, read.deadline)


def _count(health: EstateHealth, failing: Collection[_Found]) -> UnhealthyCounts:
    states = Counter(node.status for node in health.by_node.values())
    impacted = Counter(
        _impact(health.by_node[node.id])
        for node in failing
        if health.by_node[node.id].status not in _FAILING
    )
    return UnhealthyCounts(
        critical=states["critical"],
        warning=states["warning"],
        impacted_critical=impacted["critical"],
        impacted_warning=impacted["warning"],
        monitored=sum(count for state, count in states.items() if state != "unmonitored"),
        no_answer=states["unknown"],
    )


def _sensor_health(counts: UnhealthyCounts) -> SensorHealth:
    if counts.monitored == counts.no_answer:
        return "unavailable"
    return "partial" if counts.no_answer else "available"
