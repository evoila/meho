# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find targets that have never answered.

A target has never answered when both are true:

* its last probe failed: the stored probe result says ``reachable`` is false;
* no call that MEHO sent to it came back with success.

A call that came back with success is one of these:

* an audit row of a run operation (``method`` ``DISPATCH``) on the target
  whose ``payload["result_status"]`` is ``ok``. Rows written before
  migration ``0106`` have the class ``legacy_request``, so both that class
  and ``operation_execution`` count. A change that stays inside MEHO, such
  as an annotation on the map, writes another ``method`` and does not count;
* a result with the status ``ok`` that a satellite runner sent for one of
  its checks on the target (``runner_check_results``).

The target list, the target page and every way that makes a check use this
to warn the operator. The warning goes away with the first good answer: a
probe that works, or a call that works.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import AuditEventClass, AuditLog, RunnerCheckResult, Sensor

__all__ = ["NEVER_ANSWERED_TEXT", "last_probe_failed", "never_answered_ids"]

#: The warning the operator reads.
NEVER_ANSWERED_TEXT: Final[str] = (
    "This target has never answered. Its last probe failed, and no call to it has worked yet."
)

#: The ``method`` of the audit row of a run operation.
_CALL_METHOD: Final[str] = "DISPATCH"

#: The classes a run operation's audit row has: today, and before ``0106``.
_CALL_CLASSES: Final[tuple[str, ...]] = (
    AuditEventClass.OPERATION_EXECUTION.value,
    AuditEventClass.LEGACY_REQUEST.value,
)


def last_probe_failed(fingerprint: object) -> bool:
    """Whether the stored probe result says the target was not reachable.

    A target that was never probed has no result, so this is ``False``.
    """
    return isinstance(fingerprint, dict) and fingerprint.get("reachable") is False


async def _answered_by_call(
    session: AsyncSession, tenant_id: uuid.UUID, target_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The ids in *target_ids* with a run operation that came back ``ok``."""
    stmt = (
        select(AuditLog.target_id)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.target_id.in_(target_ids),
            AuditLog.method == _CALL_METHOD,
            AuditLog.event_class.in_(_CALL_CLASSES),
            AuditLog.payload["result_status"].as_string() == "ok",
        )
        .distinct()
    )
    return {tid for tid in (await session.execute(stmt)).scalars().all() if tid is not None}


async def _answered_by_runner(
    session: AsyncSession, tenant_id: uuid.UUID, targets: list[Any]
) -> set[uuid.UUID]:
    """The ids of *targets* with a check whose runner sent an ``ok`` result.

    A check names its target by name or alias. A name wins over an alias.
    """
    by_name: dict[str, uuid.UUID] = {}
    for t in targets:
        for alias in t.aliases or []:
            by_name.setdefault(alias, t.id)
    by_name.update({t.name: t.id for t in targets})
    sensor_target = Sensor.target["name"].as_string()
    sensors = await session.execute(
        select(Sensor.id, Sensor.runner_name, sensor_target).where(
            Sensor.tenant_id == tenant_id,
            Sensor.runner_name.is_not(None),
            sensor_target.in_(by_name),
        )
    )
    # The runner names a check by the text of its id (``check_ref``).
    target_of = {(runner, str(sid)): by_name[name] for sid, runner, name in sensors.all()}
    if not target_of:
        return set()
    stmt = (
        select(RunnerCheckResult.runner_name, RunnerCheckResult.check_ref)
        .where(
            RunnerCheckResult.tenant_id == tenant_id,
            RunnerCheckResult.check_ref.in_({ref for _runner, ref in target_of}),
            RunnerCheckResult.status == "ok",
        )
        .distinct()
    )
    return {
        target_of[key] for key in (await session.execute(stmt)).tuples().all() if key in target_of
    }


async def never_answered_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    targets: Iterable[Any],
) -> set[uuid.UUID]:
    """Return the ids of the *targets* that have never answered.

    Each target needs ``id``, ``name``, ``aliases`` and ``fingerprint``.
    Only targets whose last probe failed are looked up: one query of the
    audit log, then one of their checks and one of the stored runner results.
    """
    failed = [t for t in targets if last_probe_failed(t.fingerprint)]
    if not failed:
        return set()
    ids = {t.id for t in failed}
    ids -= await _answered_by_call(session, tenant_id, ids)
    if not ids:
        return set()
    ids -= await _answered_by_runner(session, tenant_id, [t for t in failed if t.id in ids])
    return ids
