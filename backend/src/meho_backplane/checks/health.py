# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every check dashboard and every Sensor of a tenant, read together.

The "Health & Sensors" page of the console shows both on one page. A Sensor has
the state that its dashboards use (:func:`~meho_backplane.checks.rollup.evaluate_member`):
a Sensor that is late, or that never ran, is ``unknown``, also when its last answer
was ``ok``. So an old good answer never looks like a good one of now.

Reads only. Each query starts with the tenant.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal, cast

import sqlalchemy as sa

from meho_backplane.checks.assertions import CheckState
from meho_backplane.checks.connector_fit import with_connector_fit
from meho_backplane.checks.dashboard_schemas import DashboardRead
from meho_backplane.checks.dashboard_service import CheckDashboardAdminService
from meho_backplane.checks.rollup import MemberState, evaluate_member
from meho_backplane.checks.schemas import SensorRead
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import CheckDashboard, CheckDashboardSensor, Sensor

__all__ = [
    "WORST_FIRST",
    "DashboardHealth",
    "Health",
    "SensorFilter",
    "SensorHealth",
    "read_health",
    "read_sensors",
]

#: What needs a person first.
WORST_FIRST: Final[tuple[CheckState, ...]] = ("critical", "degraded", "unknown", "skip", "ok")
#: Dashboards per query; the page reads all of them.
_BATCH: Final = 200


@dataclass(frozen=True)
class SensorHealth:
    """One Sensor: what the filters and the order need."""

    id: uuid.UUID
    name: str
    text: str
    state: CheckState
    status: str
    cadence_kind: str
    #: The dashboards it is on: id and name, by name.
    dashboards: tuple[tuple[uuid.UUID, str], ...]


@dataclass(frozen=True)
class DashboardHealth:
    """One dashboard, and how many of its Sensors are in each state."""

    dashboard: DashboardRead
    sensors: Counter[CheckState]


@dataclass(frozen=True)
class Health:
    """Everything, the worst first and then by name."""

    dashboards: list[DashboardHealth]
    sensors: list[SensorHealth]
    counts: Counter[CheckState] = field(default_factory=Counter)


@dataclass(frozen=True)
class SensorFilter:
    """Which Sensors to list. A field without a value does not filter."""

    text: str = ""
    state: CheckState | None = None
    status: str | None = None
    cadence_kind: str | None = None
    composed: Literal["yes", "no"] | None = None

    def matches(self, sensor: SensorHealth) -> bool:
        return (
            all(word in sensor.text for word in self.text.casefold().split())
            and self.state in (None, sensor.state)
            and self.status in (None, sensor.status)
            and self.cadence_kind in (None, sensor.cadence_kind)
            and self.composed in (None, "yes" if sensor.dashboards else "no")
        )


def _worst_first(state: CheckState, name: str) -> tuple[int, str]:
    return WORST_FIRST.index(state), name.casefold()


async def _read_dashboards(tenant_id: uuid.UUID, now: datetime) -> list[DashboardRead]:
    service, found = CheckDashboardAdminService(), list[DashboardRead]()
    while True:
        batch = await service.list_(tenant_id, limit=_BATCH, offset=len(found), now=now)
        found.extend(batch)
        if len(batch) < _BATCH:
            return found


async def read_health(tenant_id: uuid.UUID, now: datetime) -> Health:
    """All dashboards and Sensors of *tenant_id* with their states of *now*."""
    dashboards = await _read_dashboards(tenant_id, now)
    row = Sensor
    async with get_sessionmaker()() as session:
        sensors = (
            await session.execute(
                sa.select(
                    row.id,
                    row.name,
                    row.connector_id,
                    row.op_id,
                    row.status,
                    row.cadence_kind,
                    row.last_state,
                    row.severity,
                    row.for_seconds,
                    row.last_evaluated_at,
                    row.next_fire_at,
                    row.state_since,
                ).where(row.tenant_id == tenant_id)
            )
        ).all()
        members = await session.execute(
            sa.select(CheckDashboardSensor.sensor_id, CheckDashboard.id, CheckDashboard.name)
            .join(CheckDashboard, CheckDashboard.id == CheckDashboardSensor.dashboard_id)
            .where(CheckDashboard.tenant_id == tenant_id)
            .order_by(CheckDashboard.name, CheckDashboard.id)
        )
        on: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
        for sensor_id, dashboard_id, name in members:
            on.setdefault(sensor_id, []).append((dashboard_id, name))

    listed = [
        SensorHealth(
            id=s.id,
            name=s.name,
            text=f"{s.name} {s.connector_id} {s.op_id}".casefold(),
            state=evaluate_member(
                MemberState(
                    last_state=cast(CheckState, s.last_state),
                    status=s.status,
                    severity=s.severity,
                    for_seconds=s.for_seconds,
                    last_evaluated_at=s.last_evaluated_at,
                    next_fire_at=s.next_fire_at,
                    state_since=s.state_since,
                ),
                now,
            ).raw_state,
            status=s.status,
            cadence_kind=s.cadence_kind,
            dashboards=tuple(on.get(s.id, ())),
        )
        for s in sensors
    ]
    listed.sort(key=lambda s: (_worst_first(s.state, s.name), s.id))
    states: dict[uuid.UUID, Counter[CheckState]] = {}
    for sensor in listed:
        for dashboard_id, _ in sensor.dashboards:
            states.setdefault(dashboard_id, Counter())[sensor.state] += 1
    dashboards.sort(key=lambda d: (_worst_first(d.state, d.name), d.id))
    return Health(
        dashboards=[DashboardHealth(d, states.get(d.id, Counter())) for d in dashboards],
        sensors=listed,
        counts=Counter(s.state for s in listed),
    )


async def read_sensors(
    tenant_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, SensorRead]:
    """The full rows of *ids* in *tenant_id*. One that is gone by now is missing."""
    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            sa.select(Sensor).where(Sensor.tenant_id == tenant_id, Sensor.id.in_(ids))
        )
        read = [SensorRead.model_validate(row, from_attributes=True) for row in rows]
    return {sensor.id: sensor for sensor in await with_connector_fit(tenant_id, read)}
