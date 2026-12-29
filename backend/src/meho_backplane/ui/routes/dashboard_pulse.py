# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The four counts at the top of the Overview page: what needs a person now.

Requests that wait for an approval, run approvals that wait, operations that
failed in the last 24 hours, and check dashboards that are not OK. Each count
links to the page that shows the records behind it.

Every read uses the tenant of the checked login. When a read fails, its tile
says "unknown" and the other tiles stay: a count that MEHO could not read must
never look like a quiet 0.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import structlog
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.audit_query import AuditQueryFilters, own_rows_sub, query_audit
from meho_backplane.auth.operator import Operator
from meho_backplane.checks.dashboard_service import CheckDashboardAdminService
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass
from meho_backplane.operations.approval_queue import read_pending_set
from meho_backplane.operations.run_approvals import RunApprovalService

__all__ = ["PulseTile", "read_pulse"]

log = structlog.get_logger(__name__)

#: ``quiet``: nothing to do. ``attention`` and ``problem``: a person should
#: look. ``unknown``: MEHO could not read the count.
Tone = Literal["quiet", "attention", "problem", "unknown"]

#: The most failed operations the tile counts. With more it says "100+".
_FAILED_LIMIT: Final[int] = 100
_FAILED_HOURS: Final[int] = 24
#: Check dashboards per query; the tile reads all of them.
_CHECKS_BATCH: Final[int] = 200


@dataclass(frozen=True)
class PulseTile:
    """One count. *detail* says the state in words: the colour only repeats it."""

    key: str
    label: str
    href: str
    value: str
    detail: str
    tone: Tone


def _waiting(count: int, what: str) -> tuple[str, str, Tone]:
    if count == 0:
        return "0", f"No {what} waits", "quiet"
    words = f"1 {what} waits" if count == 1 else f"{count} {what}s wait"
    return str(count), f"{words} for a decision", "attention"


async def _approvals(operator: Operator) -> tuple[str, str, Tone]:
    async with get_sessionmaker()() as session:
        pending = await read_pending_set(session, tenant_id=operator.tenant_id)
    return _waiting(pending.count, "request")


async def _run_approvals(operator: Operator) -> tuple[str, str, Tone]:
    return _waiting(await RunApprovalService().count_pending(operator.tenant_id), "run")


async def _failed(operator: Operator) -> tuple[str, str, Tone]:
    filters = AuditQueryFilters(
        event_class=AuditEventClass.OPERATION_EXECUTION,
        result_status="error",
        since=datetime.now(UTC) - timedelta(hours=_FAILED_HOURS),
        limit=_FAILED_LIMIT,
    )
    async with get_sessionmaker()() as session:
        found = await query_audit(
            filters,
            tenant_id=operator.tenant_id,
            session=session,
            owner_sub=own_rows_sub(operator),
        )
    period = f"in the last {_FAILED_HOURS} hours"
    if not found.rows:
        return "0", f"None {period}", "quiet"
    more = "+" if found.next_cursor else ""
    return f"{len(found.rows)}{more}", period.capitalize(), "problem"


async def _checks(operator: Operator) -> tuple[str, str, Tone]:
    service, states = CheckDashboardAdminService(), Counter[str]()
    while True:
        batch = await service.list_(operator.tenant_id, limit=_CHECKS_BATCH, offset=states.total())
        states.update(str(dashboard.state) for dashboard in batch)
        if len(batch) < _CHECKS_BATCH:
            break
    total = states.total()
    if total == 0:
        return "—", "No check dashboard yet", "quiet"
    if states["ok"] == total:
        return "0", "The one dashboard is OK" if total == 1 else f"All {total} OK", "quiet"
    words = {"critical": "critical", "degraded": "degraded", "unknown": "without an answer"}
    parts = [f"{states[state]} {text}" for state, text in words.items() if states[state]]
    if not parts:
        return "0", f"{states['ok']} of {total} OK, the others are skipped", "quiet"
    # A dashboard without an answer is not OK either: nobody knows its state.
    bad = sum(states[state] for state in words)
    tone: Tone = "problem" if states["critical"] else "attention"
    return str(bad), f"{', '.join(parts)}, of {total}", tone


_READS: Final[
    tuple[tuple[str, str, str, Callable[[Operator], Awaitable[tuple[str, str, Tone]]]], ...]
] = (
    ("approvals", "Waiting approvals", "/ui/approvals", _approvals),
    ("run-approvals", "Waiting run approvals", "/ui/run-approvals?status=pending", _run_approvals),
    (
        "failed",
        "Failed operations",
        f"/ui/audit?event_class=operation_execution&result_status=error&since={_FAILED_HOURS}h",
        _failed,
    ),
    ("checks", "Checks not OK", "/ui/checks", _checks),
)


async def read_pulse(operator: Operator) -> list[PulseTile]:
    """The four tiles for *operator*, who must hold the ``operator`` role."""
    tiles = []
    for key, label, href, read in _READS:
        value: str
        detail: str
        tone: Tone
        try:
            value, detail, tone = await read(operator)
        except (SQLAlchemyError, OSError) as exc:
            log.warning("dashboard_pulse_read_failed", tile=key, error=type(exc).__name__)
            value, detail, tone = "unknown", "MEHO could not read this", "unknown"
        tiles.append(PulseTile(key, label, href, value, detail, tone))
    return tiles
