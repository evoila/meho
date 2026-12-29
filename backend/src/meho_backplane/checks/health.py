# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every check dashboard and every Sensor of a tenant, read together.

The "Health & Sensors" page of the console shows both on one page. A Sensor has
the state that its dashboards use (:func:`~meho_backplane.checks.rollup.evaluate_member`):
a Sensor that is late, or that never ran, is ``unknown``, also when its last answer
was ``ok``. So an old good answer never looks like a good one of now.

Reads only. Each query starts with the tenant and has a cap, because the page asks
again with every pause while a person types. An answer that hit a cap says so
(``dashboards_truncated``, ``sensors_truncated``); the page then shows a warning.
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
from meho_backplane.db.models import (
    CheckDashboard,
    CheckDashboardSensor,
    Sensor,
    SensorStatus,
)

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
#: The most dashboards in one answer: the newest ones.
_MAX_DASHBOARDS: Final = 200
#: The most Sensors in one answer: those with the worst last answer.
_MAX_SENSORS: Final = 2_000
#: The most places of Sensors on dashboards. A dashboard has at most 200 Sensors, so
#: only a tenant with more than ``_MAX_DASHBOARDS`` dashboards can have more.
_MAX_PLACES: Final = 200 * _MAX_DASHBOARDS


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
    """What was read, the worst first and then by name."""

    dashboards: list[DashboardHealth]
    sensors: list[SensorHealth]
    counts: Counter[CheckState] = field(default_factory=Counter)
    #: The tenant has more than was read, so a count can be too low.
    dashboards_truncated: bool = False
    sensors_truncated: bool = False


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


def _worst_answer_first() -> tuple[sa.ColumnElement[int], ...]:
    """Active Sensors by their last answer, then the paused ones.

    With more Sensors than the cap, the paused ones are left out first, and then the
    ones with a good last answer.
    """
    return (
        sa.case((Sensor.status == SensorStatus.ACTIVE.value, 0), else_=1),
        sa.case(
            {state: rank for rank, state in enumerate(WORST_FIRST)},
            value=Sensor.last_state,
            else_=0,
        ),
    )


async def read_health(tenant_id: uuid.UUID, now: datetime) -> Health:
    """The dashboards and Sensors of *tenant_id* with their states of *now*."""
    dashboards = list(
        await CheckDashboardAdminService().list_(tenant_id, limit=_MAX_DASHBOARDS + 1, now=now)
    )
    dashboards_truncated = len(dashboards) > _MAX_DASHBOARDS
    del dashboards[_MAX_DASHBOARDS:]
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
                )
                .where(row.tenant_id == tenant_id)
                .order_by(*_worst_answer_first(), row.name, row.id)
                .limit(_MAX_SENSORS + 1)
            )
        ).all()
        # The newest dashboards first, like the list above: a cap never takes the
        # Sensors of a dashboard that the page shows.
        places = await session.execute(
            sa.select(CheckDashboardSensor.sensor_id, CheckDashboard.id, CheckDashboard.name)
            .join(CheckDashboard, CheckDashboard.id == CheckDashboardSensor.dashboard_id)
            .where(CheckDashboard.tenant_id == tenant_id)
            .order_by(CheckDashboard.created_at.desc(), CheckDashboard.id)
            .limit(_MAX_PLACES)
        )
        on: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
        for sensor_id, dashboard_id, name in places:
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
            dashboards=tuple(sorted(on.get(s.id, ()), key=lambda d: (d[1], d[0]))),
        )
        for s in sensors[:_MAX_SENSORS]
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
        dashboards_truncated=dashboards_truncated,
        sensors_truncated=len(sensors) > _MAX_SENSORS,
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
