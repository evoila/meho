# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find targets that have never answered.

A target has never answered when both are true:

* its last probe failed: the stored probe result says ``reachable`` is false;
* no call that MEHO sent to it came back with success, and it answered no
  preview.

A call that came back with success is an audit row of a run operation
(``method`` ``DISPATCH``) on the target whose ``payload["result_status"]``
is ``ok``. Rows written before migration ``0106`` have the class
``legacy_request``, so both that class and ``operation_execution`` count.

A preview that the target answered counts too: a row with ``method``
``PREVIEW`` whose ``payload["target_answered"]`` is true, for example the dry
run of ``k8s.apply``. ``result_status`` ``ok`` alone is not enough there. It
says only that the preview was built, which can also happen while the target
is down. Rows of older releases have no ``target_answered`` and do not count.

A change that stays inside MEHO, such as an annotation on the map, writes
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

#: The ``method`` of the audit row of a preview that read its target.
_PREVIEW_METHOD: Final[str] = "PREVIEW"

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


def _answered_previews(
    tenant_id: uuid.UUID, target_ids: set[uuid.UUID]
) -> Select[tuple[uuid.UUID | None]]:
    """The target id of each preview on *target_ids* that the target answered."""
    return select(AuditLog.target_id).where(
        AuditLog.tenant_id == tenant_id,
        AuditLog.target_id.in_(target_ids),
        AuditLog.method == _PREVIEW_METHOD,
        AuditLog.event_class == AuditEventClass.OPERATION_EXECUTION.value,
        AuditLog.payload["target_answered"].as_boolean().is_(True),
    )


async def _answered(
    session: AsyncSession, tenant_id: uuid.UUID, target_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The ids in *target_ids* that answered a run operation or a preview."""
    stmt = worked_calls(tenant_id, target_ids).union(_answered_previews(tenant_id, target_ids))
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
    return ids - await _answered(session, tenant_id, ids)
