# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find targets that have never answered.

A target has never answered when both are true:

* its last probe failed: the stored probe result says ``reachable`` is false;
* no call to it has worked: there is no audit row of a run operation
  (``operation_execution``) on it with the status ``200``.

The target list, the target page and the create of a check use this to warn
the operator. The warning goes away with the first good answer: a probe that
works, or a call that works.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import AuditEventClass, AuditLog

__all__ = ["NEVER_ANSWERED_TEXT", "last_probe_failed", "never_answered_ids"]

#: The warning the operator reads.
NEVER_ANSWERED_TEXT: Final[str] = (
    "This target has never answered. Its last probe failed, and no call to it has worked yet."
)


def last_probe_failed(fingerprint: object) -> bool:
    """Whether the stored probe result says the target was not reachable.

    A target that was never probed has no result, so this is ``False``.
    """
    return isinstance(fingerprint, dict) and fingerprint.get("reachable") is False


async def never_answered_ids(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    targets: Iterable[Any],
) -> set[uuid.UUID]:
    """Return the ids of the *targets* that have never answered.

    Each target needs ``id`` and ``fingerprint``. Only targets whose last
    probe failed are looked up in the audit log, in one query.
    """
    failed = {t.id for t in targets if last_probe_failed(t.fingerprint)}
    if not failed:
        return set()
    stmt = (
        select(AuditLog.target_id)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.target_id.in_(failed),
            AuditLog.event_class == AuditEventClass.OPERATION_EXECUTION.value,
            AuditLog.status_code == 200,
        )
        .distinct()
    )
    answered = set((await session.execute(stmt)).scalars().all())
    return failed - answered
