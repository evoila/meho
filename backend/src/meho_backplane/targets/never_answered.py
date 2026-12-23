# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find targets that have never answered.

A target has never answered when both are true:

* its last probe failed: the stored probe result says ``reachable`` is false;
* no call that MEHO sent to it came back with success.

A call that came back with success is an audit row of a run operation
(``method`` ``DISPATCH``) on the target whose ``payload["result_status"]``
is ``ok``. Rows written before migration ``0106`` have the class
``legacy_request``, so both that class and ``operation_execution`` count. A
change that stays inside MEHO, such as an annotation on the map, writes
another ``method`` and does not count. A result that a remote runner sent
does not count.

The target list, the target page and every way that makes a check use this
to warn the operator. The warning goes away with the first good answer: a
probe that works, or a call that works.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import AuditEventClass, AuditLog

__all__ = ["NEVER_ANSWERED_TEXT", "last_probe_failed", "never_answered_ids", "worked_calls"]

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


def worked_calls(
    tenant_id: uuid.UUID, target_ids: set[uuid.UUID]
) -> Select[tuple[uuid.UUID | None]]:
    """The target id of each run operation on *target_ids* that came back ``ok``."""
    return select(AuditLog.target_id).where(
        AuditLog.tenant_id == tenant_id,
        AuditLog.target_id.in_(target_ids),
        AuditLog.method == _CALL_METHOD,
        AuditLog.event_class.in_(_CALL_CLASSES),
        AuditLog.payload["result_status"].as_string() == "ok",
    )


async def _answered_by_call(
    session: AsyncSession, tenant_id: uuid.UUID, target_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The ids in *target_ids* with a run operation that came back ``ok``."""
    stmt = worked_calls(tenant_id, target_ids).distinct()
    return {tid for tid in (await session.execute(stmt)).scalars().all() if tid is not None}


async def never_answered_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    targets: Iterable[Any],
) -> set[uuid.UUID]:
    """Return the ids of the *targets* that have never answered.

    Each target needs ``id`` and ``fingerprint``. Only targets whose last
    probe failed are looked up, with one query of the audit log.
    """
    ids = {t.id for t in targets if last_probe_failed(t.fingerprint)}
    if not ids:
        return set()
    return ids - await _answered_by_call(session, tenant_id, ids)
