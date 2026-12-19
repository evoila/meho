# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the stored high-risk mark that a target did not get when it was saved.

A target gets its stored mark when it is registered or changed
(:func:`~meho_backplane.targets.high_risk.mark_after_write`). When MEHO
cannot read its own settings at that moment, it does not store a mark that
comes only from the strict answer for unreadable settings. A target that
nobody saves again would then stay without its mark.

:func:`catch_up_high_risk_marks` runs the same rule again, at start-up, for
every live target that has never had a mark set (``high_risk_source`` is
empty). It does nothing while the settings cannot be read. It never takes
a mark away, never touches a target a Platform Admin lowered, and is safe
to run twice. One audit row per tenant names the targets that got a mark.
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Final

import structlog
from sqlalchemy import select

from meho_backplane.db.models import AuditEventClass
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.memory.audit import INTERNAL_METHOD, write_internal_audit_row
from meho_backplane.targets.high_risk import mark_after_write, read_settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["CATCH_UP_OPERATOR_SUB", "CATCH_UP_PATH", "catch_up_high_risk_marks", "mark_unmarked"]

#: Who the audit row names: MEHO's own start-up step.
CATCH_UP_OPERATOR_SUB: Final[str] = "system:high-risk-catch-up"

#: The path the audit row names.
CATCH_UP_PATH: Final[str] = "targets.high_risk.catch_up"

_log = structlog.get_logger(__name__)


async def mark_unmarked(session: AsyncSession) -> list[TargetORM]:
    """Run :func:`mark_after_write` for each live target with no mark set; return the marked ones.

    A target that gets a mark can be the marked peer of another target, so
    the rule runs again until a round marks nothing. Nothing happens while
    the settings cannot be read.
    """
    if read_settings() is None:
        return []
    marked: list[TargetORM] = []
    while True:
        rows = (
            await session.scalars(
                select(TargetORM)
                .where(
                    TargetORM.deleted_at.is_(None),
                    TargetORM.high_risk_source.is_(None),
                )
                .order_by(TargetORM.created_at, TargetORM.id)
            )
        ).all()
        found = []
        for row in rows:
            await mark_after_write(session, row)
            if row.high_risk:
                found.append(row)
        if not found:
            return marked
        marked.extend(found)
        await session.flush()


async def _audit(tenant_id: uuid.UUID, rows: list[dict[str, str]], duration_ms: float) -> None:
    try:
        await write_internal_audit_row(
            event_class=AuditEventClass.CONFIG_CHANGE,
            operator_sub=CATCH_UP_OPERATOR_SUB,
            tenant_id=tenant_id,
            method=INTERNAL_METHOD,
            path=CATCH_UP_PATH,
            status_code=200,
            duration_ms=duration_ms,
            payload={"op_id": CATCH_UP_PATH, "targets": rows},
        )
    except Exception as exc:
        # A database error text can quote the values of its statement.
        _log.error("high_risk_catch_up_audit_failed", error_type=type(exc).__name__)


async def catch_up_high_risk_marks() -> int:
    """Store the missing marks, commit, and write one audit row per tenant; return the count."""
    from meho_backplane.db.engine import get_sessionmaker

    started = time.monotonic()
    async with get_sessionmaker()() as session, session.begin():
        marked = await mark_unmarked(session)
        # Read before the commit: a committed row's fields are not loaded again.
        by_tenant: dict[uuid.UUID, list[dict[str, str]]] = {}
        for row in marked:
            by_tenant.setdefault(row.tenant_id, []).append(
                {"id": str(row.id), "high_risk_source": str(row.high_risk_source)}
            )
    duration_ms = (time.monotonic() - started) * 1000
    for tenant_id, rows in by_tenant.items():
        await _audit(tenant_id, rows, duration_ms)
    _log.info("high_risk_catch_up_done", marked=len(marked), tenants=len(by_tenant))
    return len(marked)
