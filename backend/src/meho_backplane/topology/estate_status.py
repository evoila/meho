# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Health and freshness of one tenant's estate, for a view that polls.

:func:`read_topology_status` answers three questions in one read:

* **How healthy is it?** Every live node counts once by what its own sensors
  say (:data:`~meho_backplane.topology.health.HealthStatus`). A failure that
  only reaches a node from something it depends on is counted apart, in
  ``impacted_*``. A node whose own sensors fail is never in ``impacted_*``.
* **How fresh is it?** Per target: when MEHO last read it with success, and
  whether that is too long ago. Per node: the freshness of
  :mod:`~meho_backplane.topology.evidence`.
* **What can MEHO not say?** Sensors without an answer, late, skipped, paused,
  or on no live node.

**Groups.** A node is in the group of its ``target_id``, never of a name. A
node without a target of this tenant is in the group ``unassigned``.

**Last discovery.** The only record is the audit row that a refresh commits
together with the graph. ``last_seen`` of a node does not show it: a normal
read of the target moves it too. MEHO does not store why a scheduled refresh
failed, so a target whose refreshes fail shows as ``stale`` or ``never``.

**Who sees what.** Every number is about the nodes and the targets that the
caller may see (:mod:`~meho_backplane.topology.visibility`). A hidden node or
target that the caller names is in ``missing_*``, as one that never existed.
No failure of a hidden node reaches a visible one in the answer.

**Size.** The answer holds counts, plus the nodes and groups the caller
named. The caller limits how many it names. A failed read raises; it never
gives zero counts.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, GraphNode, Target
from meho_backplane.topology.evidence import (
    Freshness,
    classify_freshness,
    old_observation_before,
)
from meho_backplane.topology.health import (
    EstateHealth,
    HealthStatus,
    NodeHealth,
    chunked,
    load_estate_health,
)
from meho_backplane.topology.identity_mode import NOT_LEGACY_SCOPE
from meho_backplane.topology.scheduler import REFRESH_INTERVAL_SECONDS
from meho_backplane.topology.visibility import NodeVisibility

__all__ = [
    "UNASSIGNED",
    "DiscoveryStatus",
    "TopologyStatus",
    "read_topology_status",
]

#: Id of the group for nodes without a target.
UNASSIGNED: Final = "unassigned"

GroupId = uuid.UUID | Literal["unassigned"]

#: All statements of one answer see the same graph. Must be the first
#: statement of the transaction. SQLite (the unit tests) has one writer.
_ONE_SNAPSHOT_SQL: Final = sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

#: How long ago MEHO last read a target with success:
#:
#: * ``fresh`` -- within two refresh cycles.
#: * ``stale`` -- longer ago. The refreshes since then failed or did not run.
#: * ``never`` -- no successful read is on record.
#: * ``skipped`` -- the latest refresh asked the target nothing: MEHO has no
#:   discovery for the product, or ``TOPOLOGY_ESTATE_GRAPH`` holds it.
#: * ``removed`` -- the target was deleted; MEHO reads it no more.
#: * ``not_applicable`` -- the group has no target.
DiscoveryState = Literal["fresh", "stale", "never", "skipped", "removed", "not_applicable"]


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True)


class HealthCounts(_Answer):
    """Live nodes by what their own sensors say; the five states add up to ``nodes``."""

    nodes: int
    critical: int
    warning: int
    unknown: int
    healthy: int
    unmonitored: int
    impacted_critical: int = Field(
        description="Nodes with no failure of their own that depend on a critical node."
    )
    impacted_warning: int = Field(
        description="Nodes with no failure of their own that depend on a node with a warning."
    )
    old_observations: int = Field(
        description="Discovered nodes MEHO last saw more than two refresh cycles ago."
    )


class SensorCounts(_Answer):
    """Every sensor of the tenant, and how many give no usable answer.

    A caller who may see only a part of the tenant gets the sensors of the nodes
    that it may see.
    """

    total: int
    no_answer: int = Field(description="The last result is unknown, and the sensor is not late.")
    late: int = Field(description="The next run is overdue.")
    skipped: int = Field(description="The last run was skipped.")
    paused: int
    not_on_map: int | None = Field(
        description="On no live node, so no node shows their state. Null for a caller who "
        "may see only a part of the tenant: such a sensor can belong to a hidden target."
    )


class DiscoveryStatus(_Answer):
    """When MEHO last read one target."""

    state: DiscoveryState
    last_success_at: datetime | None = Field(
        default=None, description="Not set for ``never`` and ``skipped``."
    )
    last_run_at: datetime | None = None


class DiscoveryCounts(_Answer):
    """The tenant's targets (without deleted ones) by discovery state."""

    targets: int
    fresh: int
    stale: int
    never: int
    skipped: int
    oldest_success_at: datetime | None


class EstateStatus(_Answer):
    """The whole tenant."""

    health: HealthCounts
    sensors: SensorCounts
    discovery: DiscoveryCounts


class GroupStatus(_Answer):
    """One group the caller asked for."""

    id: GroupId
    health: HealthCounts
    discovery: DiscoveryStatus


class NodeStatus(_Answer):
    """One node the caller asked for."""

    id: uuid.UUID
    status: HealthStatus
    impact: Literal["critical", "warning"] | None = Field(
        description="The worst failure that reaches the node from what it depends on."
    )
    impact_from: list[str]
    sensor_count: int
    failing_count: int
    freshness: Freshness
    last_seen: datetime


class TopologyStatus(_Answer):
    """The answer of ``GET /ui/topology/api/status``."""

    as_of: datetime
    estate: EstateStatus
    groups: list[GroupStatus]
    nodes: list[NodeStatus]
    missing_groups: list[GroupId] = Field(
        description="Asked for, but not a group of this tenant that the caller may see."
    )
    missing_nodes: list[uuid.UUID] = Field(
        description="Asked for, but not a live node of this tenant that the caller may see."
    )
    structure: str | None = Field(
        default=None,
        description="Changes when a target, a node or a link comes or goes. Null when not asked.",
    )


@dataclass(frozen=True, slots=True)
class _NodeRow:
    id: uuid.UUID
    group: GroupId
    source: str
    last_seen: datetime


def _as_utc(value: datetime) -> datetime:
    """SQLite gives times without a zone; they are UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def read_topology_status(
    tenant_id: uuid.UUID,
    *,
    visibility: NodeVisibility,
    node_ids: Collection[uuid.UUID] = (),
    group_ids: Collection[GroupId] = (),
    now: datetime | None = None,
) -> TopologyStatus:
    """Read the status of what the caller may see, and of the named nodes and groups."""
    now = now if now is not None else datetime.now(UTC)
    async with get_sessionmaker()() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(_ONE_SNAPSHOT_SQL)
        totals = await _count_live_nodes(session, tenant_id, visibility, now)
        health = await load_estate_health(
            session,
            tenant_id,
            now=now,
            visible=visibility.condition if visibility.hides_nodes else None,
        )
        rows = await _load_live_nodes(session, tenant_id, visibility, {*health.by_node, *node_ids})
        discovery, live_targets = await _load_discovery(
            session, tenant_id, visibility, group_ids, now
        )

    tallies = _tally(rows, health)
    per_target = Counter(discovery[target_id].state for target_id in live_targets)
    successes = [at for target_id in live_targets if (at := discovery[target_id].last_success_at)]
    known_groups: set[GroupId] = {*discovery}
    if visibility.unassigned:
        known_groups.add(UNASSIGNED)
    asked_groups = list(dict.fromkeys(group_ids))
    asked_nodes = list(dict.fromkeys(node_ids))
    return TopologyStatus(
        as_of=now,
        estate=EstateStatus(
            health=_counts(totals.values(), tallies.values()),
            sensors=_count_sensors(rows, health, visibility),
            discovery=DiscoveryCounts(
                targets=len(live_targets),
                fresh=per_target["fresh"],
                stale=per_target["stale"],
                never=per_target["never"],
                skipped=per_target["skipped"],
                oldest_success_at=min(successes, default=None),
            ),
        ),
        groups=[
            GroupStatus(
                id=group,
                health=_counts(
                    [totals[group]] if group in totals else [],
                    [tallies[group]] if group in tallies else [],
                ),
                discovery=(
                    DiscoveryStatus(state="not_applicable")
                    if group == UNASSIGNED
                    else discovery[group]
                ),
            )
            for group in asked_groups
            if group in known_groups
        ],
        nodes=[_node_status(rows[nid], health, now) for nid in asked_nodes if nid in rows],
        missing_groups=[group for group in asked_groups if group not in known_groups],
        missing_nodes=[nid for nid in asked_nodes if nid not in rows],
    )


@dataclass(frozen=True, slots=True)
class _Totals:
    nodes: int
    old: int


def _of_live_nodes[T: tuple[object, ...]](
    stmt: sa.Select[T], tenant_id: uuid.UUID, visibility: NodeVisibility
) -> sa.Select[T]:
    """*stmt* over the live nodes of the caller; ``Target.id`` is the group of the node."""
    return (
        stmt.select_from(GraphNode)
        .outerjoin(
            Target,
            sa.and_(Target.id == GraphNode.target_id, Target.tenant_id == GraphNode.tenant_id),
        )
        .where(
            GraphNode.tenant_id == tenant_id,
            GraphNode.last_seen.is_not(None),
            NOT_LEGACY_SCOPE,
            visibility.condition(),
        )
    )


async def _count_live_nodes(
    session: AsyncSession, tenant_id: uuid.UUID, visibility: NodeVisibility, now: datetime
) -> dict[GroupId, _Totals]:
    """Live and old nodes per group."""
    before = old_observation_before(now, refresh_interval_seconds=REFRESH_INTERVAL_SECONDS)
    is_old = sa.and_(GraphNode.source != "curated", GraphNode.last_seen < before)
    stmt = _of_live_nodes(
        sa.select(Target.id, sa.func.count(), sa.func.sum(sa.case((is_old, 1), else_=0))),
        tenant_id,
        visibility,
    ).group_by(Target.id)
    return {
        group if group is not None else UNASSIGNED: _Totals(nodes=nodes, old=int(old))
        for group, nodes, old in await session.execute(stmt)
    }


async def _load_live_nodes(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    visibility: NodeVisibility,
    node_ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, _NodeRow]:
    """The live nodes among *node_ids* that the caller may see."""
    stmt = _of_live_nodes(
        sa.select(GraphNode.id, Target.id, GraphNode.source, GraphNode.last_seen),
        tenant_id,
        visibility,
    )
    rows: dict[uuid.UUID, _NodeRow] = {}
    for chunk in chunked(node_ids):
        for node_id, group, source, last_seen in await session.execute(
            stmt.where(GraphNode.id.in_(chunk))
        ):
            assert last_seen is not None  # the query keeps live nodes only
            rows[node_id] = _NodeRow(
                id=node_id,
                group=group if group is not None else UNASSIGNED,
                source=source,
                last_seen=_as_utc(last_seen),
            )
    return rows


async def _load_discovery(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    visibility: NodeVisibility,
    group_ids: Collection[GroupId],
    now: datetime,
) -> tuple[dict[uuid.UUID, DiscoveryStatus], set[uuid.UUID]]:
    """Discovery of each live target and each named deleted one, and the live ids.

    Only of targets that the caller may see.

    One index lookup per target, however long the audit log is.
    """
    refresh = aliased(AuditLog)
    latest_run = (
        sa.select(refresh.id)
        .where(
            refresh.tenant_id == tenant_id,
            refresh.target_id == Target.id,
            # Written out, not bound: only then can the database use the
            # partial index ``audit_log_topology_refresh_idx``.
            refresh.path == sa.literal_column("'topology.refresh'"),
        )
        .order_by(refresh.occurred_at.desc())
        .limit(1)
        .correlate(Target)
        .scalar_subquery()
    )
    named = [group for group in group_ids if isinstance(group, uuid.UUID)]
    seen = visibility.target_ids
    rows = await session.execute(
        sa.select(
            Target.id,
            Target.deleted_at,
            AuditLog.occurred_at,
            AuditLog.payload["target_read"].as_boolean(),
        )
        .outerjoin(AuditLog, AuditLog.id == latest_run)
        .where(
            Target.tenant_id == tenant_id,
            sa.or_(Target.deleted_at.is_(None), Target.id.in_(named)),
            sa.true() if seen is None else Target.id.in_(seen),
        )
    )
    found: dict[uuid.UUID, DiscoveryStatus] = {}
    live: set[uuid.UUID] = set()
    for target_id, deleted_at, run_at, target_read in rows:
        last_run_at = None if run_at is None else _as_utc(run_at)
        found[target_id] = _discovery_status(
            last_run_at, removed=deleted_at is not None, target_read=target_read, now=now
        )
        if deleted_at is None:
            live.add(target_id)
    return found, live


def _discovery_status(
    last_run_at: datetime | None, *, removed: bool, target_read: object, now: datetime
) -> DiscoveryStatus:
    # Rows of older releases have no ``target_read``; they count as a read.
    success = None if target_read is False else last_run_at
    state: DiscoveryState
    if removed:
        state = "removed"
    elif last_run_at is None:
        state = "never"
    elif success is None:
        state = "skipped"
    else:
        age = classify_freshness(
            "auto", success, now=now, refresh_interval_seconds=REFRESH_INTERVAL_SECONDS
        )
        state = "fresh" if age == "observed" else "stale"
    return DiscoveryStatus(state=state, last_success_at=success, last_run_at=last_run_at)


def _impact(health: NodeHealth) -> Literal["critical", "warning"] | None:
    """The failure that reaches the node from others, if any."""
    if health.propagated_state == "critical":
        return "critical"
    return "warning" if health.propagated_state == "warning" else None


def _tally(rows: Mapping[uuid.UUID, _NodeRow], health: EstateHealth) -> dict[GroupId, Counter[str]]:
    """Per group: live nodes by own status, and those only others' failures reach."""
    tallies: dict[GroupId, Counter[str]] = defaultdict(Counter)
    for node_id, node_health in health.by_node.items():
        row = rows.get(node_id)
        if row is None:  # a sensor is pinned to a node that is no longer live
            continue
        tally = tallies[row.group]
        tally[node_health.status] += 1
        impact = _impact(node_health)
        if impact is not None and node_health.status not in ("critical", "warning"):
            tally[f"impacted_{impact}"] += 1
    return tallies


def _counts(totals: Iterable[_Totals], tallies: Iterable[Counter[str]]) -> HealthCounts:
    nodes = old = 0
    for total in totals:
        nodes += total.nodes
        old += total.old
    tally: Counter[str] = Counter()
    for one in tallies:
        tally.update(one)
    with_sensor = sum(tally[state] for state in ("critical", "warning", "unknown", "healthy"))
    return HealthCounts(
        nodes=nodes,
        critical=tally["critical"],
        warning=tally["warning"],
        unknown=tally["unknown"],
        healthy=tally["healthy"],
        unmonitored=nodes - with_sensor,
        impacted_critical=tally["impacted_critical"],
        impacted_warning=tally["impacted_warning"],
        old_observations=old,
    )


def _count_sensors(
    rows: Mapping[uuid.UUID, _NodeRow], health: EstateHealth, visibility: NodeVisibility
) -> SensorCounts:
    no_answer = late = skipped = paused = on_map = 0
    for node_id, node_health in health.by_node.items():
        if node_id not in rows:
            continue
        on_map += node_health.sensor_count + node_health.paused_count
        paused += node_health.paused_count
        for sensor in node_health.sensors:
            if sensor.late:
                late += 1
            elif sensor.state == "unknown":
                no_answer += 1
            elif sensor.state == "none":
                skipped += 1
    # ``health.sensor_count`` counts the whole tenant, also what is hidden.
    whole = not visibility.hides_nodes
    return SensorCounts(
        total=health.sensor_count if whole else on_map,
        no_answer=no_answer,
        late=late,
        skipped=skipped,
        paused=paused,
        not_on_map=health.sensor_count - on_map if whole else None,
    )


def _node_status(row: _NodeRow, health: EstateHealth, now: datetime) -> NodeStatus:
    node_health = health.by_node.get(row.id) or NodeHealth(row.id)
    return NodeStatus(
        id=row.id,
        status=node_health.status,
        impact=_impact(node_health),
        impact_from=list(node_health.propagated_from),
        sensor_count=node_health.sensor_count,
        failing_count=node_health.failing_count,
        freshness=classify_freshness(
            row.source,
            row.last_seen,
            now=now,
            refresh_interval_seconds=REFRESH_INTERVAL_SECONDS,
        ),
        last_seen=row.last_seen,
    )
