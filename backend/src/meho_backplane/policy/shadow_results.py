# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keep and read the result of a shadow run of the policy evaluator.

:mod:`meho_backplane.policy.shadow` calls :func:`record` (or
:func:`record_soon` from code that cannot wait) once per compare. It adds
one to the hour's counts in ``policy_shadow_counts`` and, for a difference,
writes one row to ``policy_shadow_differences``, in one transaction of its
own. It never raises: when the write fails or takes longer than
:data:`WRITE_LIMIT_SECONDS`, the call goes on and
``policy_shadow_store_failed_total`` rises by one.

:func:`read_results` is the read path of ``GET /api/v1/audit/policy-shadow``.
:func:`delete_older_than` removes rows older than :data:`KEEP_DAYS`; the
flight-recorder clean-up loop calls it once per tick.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from prometheus_client import Counter
from sqlalchemy import and_, delete, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.audit_query.cursor import CursorPosition
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.policy.shadow_models import PolicyShadowCount, PolicyShadowDifference

__all__ = [
    "DELETE_MAX_ROWS",
    "KEEP_DAYS",
    "POLICY_SHADOW_STORE_FAILED_TOTAL",
    "WRITE_LIMIT_SECONDS",
    "Difference",
    "Kind",
    "Outcome",
    "ShadowCounts",
    "ShadowResults",
    "delete_older_than",
    "hour_of",
    "read_results",
    "record",
    "record_soon",
]

_log = structlog.get_logger(__name__)

Kind = Literal["call", "approval"]
Outcome = Literal["same", "differed", "failed"]

#: Writes of a shadow result that failed, by kind (``call`` or ``approval``).
POLICY_SHADOW_STORE_FAILED_TOTAL: Counter = Counter(
    "policy_shadow_store_failed_total",
    "Shadow results of the policy evaluator that MEHO could not store.",
    ["kind"],
)

#: The longest a write may take. A slower write is cut off and counted as
#: failed, so a slow database never holds up the call that asked.
WRITE_LIMIT_SECONDS = 0.5

#: Rows older than this many days are removed by :func:`delete_older_than`.
KEEP_DAYS = 30

#: The most rows of each table that one :func:`delete_older_than` removes.
DELETE_MAX_ROWS = 10_000

#: Writes started by :func:`record_soon` that have not ended yet. The set
#: keeps a reference, so the event loop does not drop a running write.
_PENDING: set[asyncio.Task[None]] = set()

#: The key in ``Session.info`` of the writes that wait for that session's close.
_WRITE_WHEN_CLOSED = "policy_shadow_write_when_closed"


@dataclass(frozen=True)
class Difference:
    """What MEHO stores of one difference. Never a parameter value."""

    op_id: str
    connector_id: str | None
    today_answer: str
    shadow_answer: str
    shadow_rule: str


@dataclass(frozen=True)
class ShadowCounts:
    """The three counts of one kind."""

    compared: int = 0
    differed: int = 0
    failed: int = 0


@dataclass(frozen=True)
class ShadowResults:
    """The counts and one page of the differences of a time range, newest first.

    ``next_page`` is where the next page starts, or ``None`` on the last page.
    """

    since: datetime
    until: datetime
    counts: dict[str, ShadowCounts]
    differences: list[PolicyShadowDifference]
    next_page: CursorPosition | None


def hour_of(moment: datetime) -> datetime:
    """The start of the hour of *moment*, in UTC."""
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


async def _add_count(
    session: AsyncSession, *, operator: Operator, kind: Kind, outcome: Outcome, now: datetime
) -> None:
    values: dict[str, Any] = {
        "tenant_id": operator.tenant_id,
        "hour": hour_of(now),
        "kind": kind,
        "caller_sub": operator.sub,
        "compared": int(outcome != "failed"),
        "differed": int(outcome == "differed"),
        "failed": int(outcome == "failed"),
    }
    conn = await session.connection()
    dialect_insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    stmt = dialect_insert(PolicyShadowCount).values(**values)
    table = PolicyShadowCount.__table__.c
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["tenant_id", "hour", "kind", "caller_sub"],
            set_={
                name: table[name] + stmt.excluded[name]
                for name in ("compared", "differed", "failed")
            },
        )
    )


async def record(
    operator: Operator, *, kind: Kind, outcome: Outcome, difference: Difference | None = None
) -> None:
    """Count one compare of *kind* and store *difference*, if any. Never raises.

    The write is cut off after :data:`WRITE_LIMIT_SECONDS`.
    """
    try:
        now = datetime.now(UTC)
        async with asyncio.timeout(WRITE_LIMIT_SECONDS), get_sessionmaker()() as session:
            await _add_count(session, operator=operator, kind=kind, outcome=outcome, now=now)
            if difference is not None:
                session.add(
                    PolicyShadowDifference(
                        tenant_id=operator.tenant_id,
                        occurred_at=now,
                        kind=kind,
                        caller_sub=operator.sub,
                        caller_kind=operator.principal_kind.value,
                        connector_id=difference.connector_id,
                        op_id=difference.op_id,
                        today_answer=difference.today_answer,
                        shadow_answer=difference.shadow_answer,
                        shadow_rule=difference.shadow_rule,
                    )
                )
            await session.commit()
    except Exception:
        POLICY_SHADOW_STORE_FAILED_TOTAL.labels(kind=kind).inc()
        _log.exception("policy_shadow_store_failed", kind=kind, outcome=outcome)


def record_soon(
    operator: Operator,
    *,
    kind: Kind,
    outcome: Outcome,
    difference: Difference | None = None,
    after: AsyncSession | None = None,
) -> None:
    """:func:`record`, for code that cannot wait.

    Without *after*, the write starts at once on the running event loop.
    With *after*, the write runs when the session *after* is closed, before
    its ``close`` returns. So it never runs beside a transaction of the code
    that owns that session, never waits for a lock it holds, and ends before
    the owner leaves its ``async with`` block. Without a running loop
    nothing is stored, and the failure is counted.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        POLICY_SHADOW_STORE_FAILED_TOTAL.labels(kind=kind).inc()
        _log.warning("policy_shadow_store_failed", kind=kind, outcome=outcome, reason="no_loop")
        return

    def write() -> Coroutine[Any, Any, None]:
        return record(operator, kind=kind, outcome=outcome, difference=difference)

    if after is not None:
        _write_when_closed(after, write)
        return
    task = loop.create_task(write())
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


def _write_when_closed(
    session: AsyncSession, write: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """Run *write* once, right after *session* is closed, inside its ``close``.

    SQLAlchemy has no event for the close of a session, so the session's
    own ``close`` is wrapped once and awaits every waiting *write* after it.
    """
    found: list[Callable[[], Coroutine[Any, Any, None]]] | None = session.info.get(
        _WRITE_WHEN_CLOSED
    )
    if found is not None:
        found.append(write)
        return
    waiting = [write]
    session.info[_WRITE_WHEN_CLOSED] = waiting
    close = session.close

    async def close_then_write() -> None:
        try:
            await close()
        finally:
            ready = list(waiting)
            waiting.clear()
            for each in ready:
                await each()

    session.close = close_then_write  # type: ignore[method-assign]


async def read_results(
    *,
    tenant_id: uuid.UUID,
    since: datetime,
    until: datetime,
    owner_sub: str | None,
    limit: int,
    after: CursorPosition | None = None,
) -> ShadowResults:
    """The counts and one page of up to *limit* differences, of whole hours from *since* to *until*.

    *since* is moved back and *until* forward to the start of an hour, so
    the counts and the differences cover the same range. The counts are
    for the whole range. The differences are ordered by ``occurred_at``,
    then ``id``, newest first; *after* is the ``next_page`` of the page
    before. *owner_sub* limits the read to the rows of one login, as
    :func:`~meho_backplane.audit_query.own_rows_sub` says.
    """
    start = hour_of(since)
    end = hour_of(until)
    if end < until:
        end += timedelta(hours=1)
    counts_query = (
        select(
            PolicyShadowCount.kind,
            func.sum(PolicyShadowCount.compared),
            func.sum(PolicyShadowCount.differed),
            func.sum(PolicyShadowCount.failed),
        )
        .where(PolicyShadowCount.tenant_id == tenant_id)
        .where(PolicyShadowCount.hour >= start, PolicyShadowCount.hour < end)
        .group_by(PolicyShadowCount.kind)
    )
    rows_query = (
        select(PolicyShadowDifference)
        .where(PolicyShadowDifference.tenant_id == tenant_id)
        .where(PolicyShadowDifference.occurred_at >= start)
        .where(PolicyShadowDifference.occurred_at < end)
        .order_by(PolicyShadowDifference.occurred_at.desc(), PolicyShadowDifference.id.desc())
        .limit(limit + 1)
    )
    if after is not None:
        rows_query = rows_query.where(
            or_(
                PolicyShadowDifference.occurred_at < after.ts,
                and_(
                    PolicyShadowDifference.occurred_at == after.ts,
                    PolicyShadowDifference.id < after.id,
                ),
            )
        )
    if owner_sub is not None:
        counts_query = counts_query.where(PolicyShadowCount.caller_sub == owner_sub)
        rows_query = rows_query.where(PolicyShadowDifference.caller_sub == owner_sub)
    async with get_sessionmaker()() as session:
        counts = {
            kind: ShadowCounts(int(compared or 0), int(differed or 0), int(failed or 0))
            for kind, compared, differed, failed in (await session.execute(counts_query)).all()
        }
        differences = list((await session.scalars(rows_query)).all())
    next_page = None
    if len(differences) > limit:
        differences = differences[:limit]
        last = differences[-1]
        next_page = CursorPosition(ts=last.occurred_at, id=last.id)
    return ShadowResults(
        since=start, until=end, counts=counts, differences=differences, next_page=next_page
    )


async def delete_older_than(now: datetime) -> int:
    """Remove rows older than :data:`KEEP_DAYS` before *now*; return how many went.

    At most :data:`DELETE_MAX_ROWS` rows of each table go per call; the
    next call removes the rest.
    """
    cutoff = now - timedelta(days=KEEP_DAYS)
    old_differences = (
        select(PolicyShadowDifference.id)
        .where(PolicyShadowDifference.occurred_at < cutoff)
        .limit(DELETE_MAX_ROWS)
    )
    count_key = (
        PolicyShadowCount.tenant_id,
        PolicyShadowCount.hour,
        PolicyShadowCount.kind,
        PolicyShadowCount.caller_sub,
    )
    old_counts = select(*count_key).where(PolicyShadowCount.hour < cutoff).limit(DELETE_MAX_ROWS)
    async with get_sessionmaker()() as session:
        dropped = await session.execute(
            delete(PolicyShadowDifference).where(
                PolicyShadowDifference.id.in_(old_differences.scalar_subquery())
            )
        )
        dropped_counts = await session.execute(
            delete(PolicyShadowCount).where(tuple_(*count_key).in_(old_counts))
        )
        await session.commit()
    return int(dropped.rowcount or 0) + int(dropped_counts.rowcount or 0)  # type: ignore[attr-defined]
