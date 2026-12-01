# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keep and read the result of a shadow run of the policy evaluator.

:mod:`meho_backplane.policy.shadow` calls :func:`record` (or
:func:`record_soon` from code that cannot wait) once per compare. It adds
one to the hour's counts in ``policy_shadow_counts`` and, for a difference,
writes one row to ``policy_shadow_differences``, in one transaction of its
own. It never raises: when the write fails, the call goes on and
``policy_shadow_store_failed_total`` rises by one.

:func:`read_results` is the read path of ``GET /api/v1/audit/policy-shadow``.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from prometheus_client import Counter
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.policy.shadow_models import PolicyShadowCount, PolicyShadowDifference

__all__ = [
    "POLICY_SHADOW_STORE_FAILED_TOTAL",
    "Difference",
    "Kind",
    "Outcome",
    "ShadowCounts",
    "ShadowResults",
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

#: Writes started by :func:`record_soon` that have not ended yet. The set
#: keeps a reference, so the event loop does not drop a running write.
_PENDING: set[asyncio.Task[None]] = set()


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
    """The counts and the differences of a time range, newest difference first."""

    since: datetime
    until: datetime
    counts: dict[str, ShadowCounts]
    differences: list[PolicyShadowDifference]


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
    """Count one compare of *kind* and store *difference*, if any. Never raises."""
    try:
        now = datetime.now(UTC)
        async with get_sessionmaker()() as session:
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
    operator: Operator, *, kind: Kind, outcome: Outcome, difference: Difference | None = None
) -> None:
    """:func:`record`, started on the running event loop, for code that cannot wait.

    Without a running loop nothing is stored, and the failure is counted.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        POLICY_SHADOW_STORE_FAILED_TOTAL.labels(kind=kind).inc()
        _log.warning("policy_shadow_store_failed", kind=kind, outcome=outcome, reason="no_loop")
        return
    task = loop.create_task(record(operator, kind=kind, outcome=outcome, difference=difference))
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


async def read_results(
    *,
    tenant_id: uuid.UUID,
    since: datetime,
    until: datetime,
    owner_sub: str | None,
    limit: int,
) -> ShadowResults:
    """The counts and up to *limit* differences of whole hours from *since* to *until*.

    *since* is moved back and *until* forward to the start of an hour, so
    the counts and the differences cover the same range. *owner_sub* limits
    the read to the rows of one login, as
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
        .order_by(PolicyShadowDifference.occurred_at.desc(), PolicyShadowDifference.id)
        .limit(limit)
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
    return ShadowResults(since=start, until=end, counts=counts, differences=differences)
