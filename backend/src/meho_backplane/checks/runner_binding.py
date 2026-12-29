# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Checks that a new Sensor may be bound to a runner.

A Sensor with a ``runner_name`` runs at a site, on that runner, and not in the
central check loop. The name must belong to a live runner of the Sensor's own
tenant, the operation must be one the runner can run, and the schedule must be
an interval.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, RunnerPrincipal, SensorCadenceKind
from meho_backplane.gateway.assignment_service import runner_op_refusal
from meho_backplane.gateway.errors import TYPED_OPS_ONLY_TEXT
from meho_backplane.gateway.repository import ensure_assignment_row

__all__ = [
    "SensorRunnerBindingError",
    "SensorRunnerNeedsIntervalError",
    "SensorRunnerOpUnsupportedError",
    "SensorRunnerUnknownError",
    "bind_sensor_to_runner",
    "require_interval_for_runner",
    "require_runner_can_run",
]


class SensorRunnerBindingError(Exception):
    """A Sensor cannot be bound to the runner it names.

    The base of the refusals below. The boundary maps each to 422 with its
    ``error_code``.
    """

    error_code: ClassVar[str]


class SensorRunnerUnknownError(SensorRunnerBindingError):
    """The tenant has no live runner of that name."""

    error_code = "sensor_runner_unknown"


class SensorRunnerOpUnsupportedError(SensorRunnerBindingError):
    """A runner cannot run the operation unattended."""

    error_code = "sensor_runner_op_unsupported"


class SensorRunnerNeedsIntervalError(SensorRunnerBindingError):
    """The Sensor has a cron schedule; a runner check needs an interval."""

    error_code = "sensor_runner_needs_interval"

    def __init__(self) -> None:
        super().__init__("a runner check uses an interval in seconds")


#: The Sensor fields that set its schedule.
_SCHEDULE_FIELDS: frozenset[str] = frozenset(
    {"cadence_kind", "interval_seconds", "cron_expr", "timezone"}
)


def require_interval_for_runner(
    cadence_kind: SensorCadenceKind, *, changed: Iterable[str] = _SCHEDULE_FIELDS
) -> None:
    """Refuse a cron schedule for a Sensor that runs on a runner.

    *changed* names the fields a change of a stored Sensor touches. A stored
    Sensor that already has a cron schedule keeps it while the change leaves
    the schedule alone, so it can still be renamed.
    """
    if cadence_kind is SensorCadenceKind.CRON and not _SCHEDULE_FIELDS.isdisjoint(changed):
        raise SensorRunnerNeedsIntervalError


async def bind_sensor_to_runner(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    runner_name: str,
) -> None:
    """Refuse the binding unless the runner exists in *tenant_id*.

    Also makes sure the runner has an assignment row, so the dead-man sweeper
    watches a runner that has only Sensors. Does not commit.
    """
    found = await session.scalar(
        select(RunnerPrincipal.id).where(
            RunnerPrincipal.tenant_id == tenant_id,
            RunnerPrincipal.name == runner_name,
            RunnerPrincipal.revoked.is_(False),
        )
    )
    if found is None:
        raise SensorRunnerUnknownError(f"no runner named {runner_name!r} in this tenant")
    await ensure_assignment_row(session, tenant_id=tenant_id, runner_name=runner_name)


async def require_runner_can_run(
    tenant_id: uuid.UUID, descriptor: EndpointDescriptor, op_id: str, params: dict[str, Any]
) -> None:
    """Refuse an operation a runner cannot run unattended.

    A runner runs only an op with a handler it can import, that is ``safe``,
    needs no approval, is not a write and does not wait for a person
    (:func:`~meho_backplane.gateway.assignment_service.runner_op_refusal`).
    The stored policy files of the install and of *tenant_id* count too.
    """
    from meho_backplane.operations.approval_queue import load_approve_policy

    if not descriptor.handler_ref:
        raise SensorRunnerOpUnsupportedError(
            f"a runner cannot run {op_id!r}: {TYPED_OPS_ONLY_TEXT}"
        )
    policy = await load_approve_policy(tenant_id)
    refusal = runner_op_refusal(descriptor, op_id, params, policy=policy)
    if refusal is not None:
        raise SensorRunnerOpUnsupportedError(f"a runner cannot run {op_id!r} ({refusal})")
