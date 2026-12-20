# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the stored high-risk mark that a target did not get when it was saved.

A target gets its stored mark when it is registered or changed
(:func:`~meho_backplane.targets.high_risk.mark_after_write`). When MEHO
cannot read its own settings at that moment, it does not store a mark that
comes only from the strict answer for unreadable settings. A target that
nobody saves again would then stay without its mark.

:func:`catch_up_high_risk_marks` stores, at start-up, the marks that come
from MEHO's settings and that a target with no mark set
(``high_risk_source`` is empty) does not have: the ``meho`` mark of MEHO's
own component, and the ``admin`` mark of a target at the same ``host`` or
``fqdn`` as one of those components, also through a target that gets its
mark in the same run. A target next to a target that already had a stored
mark is left as it is: a save gives it that mark, and a Platform Admin may
have taken it off. While the settings cannot be read it stores nothing and
raises. It never takes a mark away, never touches a target a Platform
Admin lowered, and is safe to run twice. One audit row per tenant names
the targets that got a mark; it commits with the marks.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Final

import structlog
from sqlalchemy import select

from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.memory.audit import INTERNAL_METHOD
from meho_backplane.targets import high_risk

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "CATCH_UP_OPERATOR_SUB",
    "CATCH_UP_PATH",
    "SettingsUnreadableError",
    "catch_up_high_risk_marks",
    "mark_unmarked",
]

#: Who the audit row names: MEHO's own start-up step.
CATCH_UP_OPERATOR_SUB: Final[str] = "system:high-risk-catch-up"

#: The path the audit row names.
CATCH_UP_PATH: Final[str] = "targets.high_risk.catch_up"

_log = structlog.get_logger(__name__)


class SettingsUnreadableError(RuntimeError):
    """MEHO could not read its settings, so the step stored no mark."""


def _copy_addresses(row: TargetORM) -> set[tuple[uuid.UUID, str]]:
    """The tenant and each address of *row* that passes a mark on: ``host`` and ``fqdn``."""
    found = {high_risk.normalise_address(row.host), high_risk.normalise_address(row.fqdn)}
    return {(row.tenant_id, address) for address in found if address is not None}


async def mark_unmarked(session: AsyncSession) -> list[TargetORM]:
    """Store the marks the settings give to live targets with no mark; return the marked ones.

    First each such target that is MEHO's own component gets the ``meho``
    mark (:func:`~meho_backplane.targets.high_risk.mark_meho_own`). Then a
    target at the same ``host`` or ``fqdn`` as a target marked in this run,
    in the same tenant, gets the ``admin`` mark, until a round marks
    nothing. A mark of a target that had it before the run is not passed
    on. Each target is marked once at most, so the rounds always end.

    Raises :class:`SettingsUnreadableError` while the settings cannot be read.
    """
    if high_risk.read_settings() is None:
        raise SettingsUnreadableError("MEHO could not read its settings")
    unmarked = (
        await session.scalars(
            select(TargetORM)
            .where(
                TargetORM.deleted_at.is_(None),
                TargetORM.high_risk.is_(False),
                TargetORM.high_risk_source.is_(None),
            )
            .order_by(TargetORM.created_at, TargetORM.id)
        )
    ).all()
    found = []
    for row in unmarked:
        high_risk.mark_meho_own(row)
        if row.high_risk:
            found.append(row)
    marked: list[TargetORM] = []
    while found:
        marked.extend(found)
        reach = set().union(*(_copy_addresses(row) for row in found))
        found = [row for row in unmarked if not row.high_risk and _copy_addresses(row) & reach]
        for row in found:
            row.high_risk = True
            row.high_risk_source = high_risk.SOURCE_ADMIN
    await session.flush()
    return marked


def _audit_row(tenant_id: uuid.UUID, rows: list[dict[str, str]], duration_ms: float) -> AuditLog:
    return AuditLog(
        id=uuid.uuid4(),
        occurred_at=datetime.now(UTC),
        operator_sub=CATCH_UP_OPERATOR_SUB,
        actor_sub=None,
        tenant_id=tenant_id,
        event_class=AuditEventClass.CONFIG_CHANGE,
        audit_query=False,
        method=INTERNAL_METHOD,
        path=CATCH_UP_PATH,
        status_code=200,
        request_id=None,
        duration_ms=Decimal(str(duration_ms)),
        payload={"op_id": CATCH_UP_PATH, "targets": rows},
    )


async def catch_up_high_risk_marks() -> int:
    """Store the missing marks and one audit row per tenant in one commit; return the count.

    The marks and the audit rows commit together: when an audit row cannot
    be written, no mark is stored and the error goes to the caller.
    """
    from meho_backplane.db.engine import get_sessionmaker

    started = time.monotonic()
    async with get_sessionmaker()() as session, session.begin():
        marked = await mark_unmarked(session)
        by_tenant: dict[uuid.UUID, list[dict[str, str]]] = {}
        for row in marked:
            by_tenant.setdefault(row.tenant_id, []).append(
                {"id": str(row.id), "high_risk_source": str(row.high_risk_source)}
            )
        duration_ms = (time.monotonic() - started) * 1000
        for tenant_id, rows in by_tenant.items():
            session.add(_audit_row(tenant_id, rows, duration_ms))
    _log.info("high_risk_catch_up_done", marked=len(marked), tenants=len(by_tenant))
    return len(marked)
