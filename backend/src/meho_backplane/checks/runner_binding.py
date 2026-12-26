# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Checks that a new Sensor may be bound to a runner.

A Sensor with a ``runner_name`` runs at a site, on that runner, and not in the
central check loop. The name must belong to a live runner of the Sensor's own
tenant.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, RunnerPrincipal
from meho_backplane.gateway.assignment_service import runner_op_refusal
from meho_backplane.gateway.repository import ensure_assignment_row

__all__ = ["SensorRunnerBindingError", "bind_sensor_to_runner", "require_runner_can_run"]


class SensorRunnerBindingError(Exception):
    """A Sensor cannot be bound to the runner it names.

    ``error_code`` is ``sensor_runner_unknown`` (no live runner of that name
    in the tenant) or ``sensor_runner_op_unsupported`` (a runner cannot run
    the operation unattended). The boundary maps each to 422.
    """

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(message)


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
        raise SensorRunnerBindingError(
            "sensor_runner_unknown",
            f"no runner named {runner_name!r} in this tenant",
        )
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

    policy = await load_approve_policy(tenant_id)
    refusal = runner_op_refusal(descriptor, op_id, params, policy=policy)
    if refusal is not None:
        raise SensorRunnerBindingError(
            "sensor_runner_op_unsupported",
            f"a runner cannot run {op_id!r} ({refusal})",
        )
