# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keep time of stored answers: run answers and approval copies.

MEHO stores the answer of an operation in two places:

* ``operation_run.result`` -- the answer of a background run;
* ``approval_request.resume_result`` -- the copy of the answer of an
  approved operation.

After ``OPERATION_RESULT_RETENTION_DAYS`` days (default 30) a daily
clean-up replaces such an answer with a small stub (:func:`answer_stub`).

What the stub keeps
-------------------

The approval state, the restart recovery, the "outcome unknown" list, a
runbook check step, a run again after a failure and the approve-in-order
view all work out their state from a few fields of the stored answer. The
stub keeps exactly these fields, so each of them shows the same state as
before the clean-up:

* ``status``, ``op_id``, ``duration_ms`` (the answer shape needs it) and
  ``audit_id`` (the audit row of the call);
* ``extras.execution_outcome`` and ``extras.error_code``;
* ``extras.retry`` (``False``) and ``extras.remediation`` when MEHO does
  not know if the change happened (``execution_outcome`` is ``uncertain``).
  The advice is the fixed
  :data:`~meho_backplane.operations.uncertain_outcome.LOGIN_ENDED_ADVICE`
  when ``error_code`` is ``connector_auth_failed`` (the product refused the
  login after MEHO sent the change), else the fixed
  :data:`~meho_backplane.operations.uncertain_outcome.UNCERTAIN_ADVICE`.
  An agent that reads its old answer still gets the advice to check the
  target first. The stub writes fixed values, never the stored ones;
* ``extras.approval_request_id`` when ``status`` is ``awaiting_approval``
  (a step of a multi-step operation waits for its own approval);
* ``result.exit_code`` when ``status`` is ``ok`` and the answer has an
  integer exit code (a script that ended with a code other than 0 failed).

It drops the rest of the data, the result handle, the error text and every other
extra. It adds :data:`REMOVED_AT_KEY` (the time of the removal) and
:data:`REMOVED_NOTE_KEY` (the fixed sentence :data:`REMOVED_NOTE`) to
``extras``. The API, the command line, MCP and the console show that
sentence.

The stub is not set to SQL NULL on purpose: several readers treat "no
stored answer" as "the run has not ended yet".

Which rows
----------

* ``operation_run``: a row in an end state whose ``ended_at`` is older than
  the cutoff.
* ``approval_request``: an ``approved`` row whose
  ``coalesce(rerun_started_at, resumed_at)`` is older than the cutoff.

In both, only a stored answer that is an object with a ``status`` and is
not a stub already. A request that waits for approval and a run that still
runs are never touched. The audit log is never touched.

How it runs
-----------

A loop owned by the app start-up, like the audit raw-payload clean-up
(:mod:`meho_backplane.audit_retention`). It runs once a day
(:data:`PRUNE_INTERVAL_SECONDS`), timed from its last recorded run
(:func:`meho_backplane.loop_schedule.wait_until_first_run`). One run works in
batches of :data:`BATCH_SIZE` rows, oldest first, one transaction per batch,
and starts no new batch after :data:`MAX_RUN_SECONDS`. Each batch locks its
rows with ``FOR UPDATE SKIP LOCKED`` on PostgreSQL, and each write checks
again that the row is still old and not a stub. So the clean-up is safe to
run twice and safe to run on two servers at the same time.

Each run writes one ``INTERNAL`` audit row
(``path='operations.stored_answer.prune'``), also when it changed no row.
``OPERATION_RESULT_RETENTION_DAYS=0`` keeps stored answers for ever: a run
then changes nothing and writes no audit row.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

import structlog
from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import InstrumentedAttribute

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditEventClass,
    OperationRun,
)
from meho_backplane.loop_schedule import FIRST_RUN_DELAY_SECONDS, wait_until_first_run
from meho_backplane.memory.audit import INTERNAL_METHOD, write_internal_audit_row
from meho_backplane.metrics import note_loop_tick
from meho_backplane.operations.operation_run import TERMINAL_STATUSES
from meho_backplane.operations.uncertain_outcome import (
    LOGIN_ENDED_ADVICE,
    UNCERTAIN_ADVICE,
    envelope_is_uncertain,
)
from meho_backplane.settings import get_settings

__all__ = [
    "BATCH_SIZE",
    "PRUNE_INTERVAL_SECONDS",
    "REMOVED_AT_KEY",
    "REMOVED_NOTE",
    "REMOVED_NOTE_KEY",
    "STORED_ANSWER_PRUNE_PATH",
    "STORED_ANSWER_SYSTEM_TENANT_ID",
    "SYSTEM_OPERATOR_SUB",
    "CleanupResult",
    "answer_stub",
    "remove_stored_answers_older_than",
    "run_one_cleanup",
    "start_stored_answer_retention",
    "stop_stored_answer_retention",
]

_log = structlog.get_logger(__name__)

SYSTEM_OPERATOR_SUB: Final[str] = "system:stored-answer-retention"
STORED_ANSWER_PRUNE_PATH: Final[str] = "operations.stored_answer.prune"

#: Tenant id of the audit row of a run. The run spans every tenant, so the
#: row names none of them (the same soft-FK use as the other clean-ups).
STORED_ANSWER_SYSTEM_TENANT_ID: Final[uuid.UUID] = uuid.UUID("00000000-0000-0000-0000-000000000030")

#: The clean-up runs once a day.
PRUNE_INTERVAL_SECONDS: Final[int] = 24 * 3600

#: Rows read and changed per transaction.
BATCH_SIZE: Final[int] = 500

#: A run starts no new batch after this many seconds.
MAX_RUN_SECONDS: Final[float] = 15 * 60.0

#: ``extras`` key with the time the answer was removed. It marks a stub.
REMOVED_AT_KEY: Final[str] = "result_removed_at"

#: ``extras`` key with :data:`REMOVED_NOTE`.
REMOVED_NOTE_KEY: Final[str] = "result_removed_note"

#: What every reader of a stub shows.
REMOVED_NOTE: Final[str] = (
    "MEHO removed the stored answer of this operation after its keep time. Its status stays."
)

_AWAITING_APPROVAL: Final[str] = "awaiting_approval"
_KEPT_FIELDS: Final[tuple[str, ...]] = ("status", "op_id", "duration_ms", "audit_id")
_KEPT_EXTRAS: Final[tuple[str, ...]] = ("execution_outcome", "error_code")
#: The error code of a refused login. When its outcome is uncertain, the
#: product refused the login after MEHO sent the change.
_LOGIN_FAILED: Final[str] = "connector_auth_failed"


class CleanupResult(NamedTuple):
    """What one run of the clean-up changed."""

    runs: int
    approval_copies: int
    stopped_early: bool


def answer_stub(answer: dict[str, Any], removed_at: datetime) -> dict[str, Any]:
    """The stub that replaces *answer* (see "What the stub keeps")."""
    stub = {name: answer[name] for name in _KEPT_FIELDS if name in answer}
    stub.setdefault("duration_ms", 0.0)
    old_extras = answer.get("extras")
    old_extras = old_extras if isinstance(old_extras, dict) else {}
    extras = {name: old_extras[name] for name in _KEPT_EXTRAS if name in old_extras}
    if envelope_is_uncertain(answer):
        extras["retry"] = False
        login_ended = old_extras.get("error_code") == _LOGIN_FAILED
        extras["remediation"] = LOGIN_ENDED_ADVICE if login_ended else UNCERTAIN_ADVICE
    if answer.get("status") == _AWAITING_APPROVAL and "approval_request_id" in old_extras:
        extras["approval_request_id"] = old_extras["approval_request_id"]
    body = answer.get("result")
    code = body.get("exit_code") if isinstance(body, dict) else None
    if answer.get("status") == "ok" and isinstance(code, int) and not isinstance(code, bool):
        stub["result"] = {"exit_code": code}
    extras[REMOVED_AT_KEY] = removed_at.isoformat()
    extras[REMOVED_NOTE_KEY] = REMOVED_NOTE
    stub["extras"] = extras
    return stub


def _not_a_stub(column: InstrumentedAttribute[Any]) -> list[ColumnElement[bool]]:
    """The stored answer is an object with a ``status`` and is not a stub."""
    return [
        column["status"].as_string().is_not(None),
        column[("extras", REMOVED_AT_KEY)].as_string().is_(None),
    ]


def _old_runs(cutoff: datetime) -> list[ColumnElement[bool]]:
    return [
        OperationRun.status.in_([status.value for status in TERMINAL_STATUSES]),
        OperationRun.ended_at < cutoff,
        *_not_a_stub(OperationRun.result),
    ]


def _approval_started_at() -> ColumnElement[datetime]:
    return func.coalesce(ApprovalRequest.rerun_started_at, ApprovalRequest.resumed_at)


def _old_approval_copies(cutoff: datetime) -> list[ColumnElement[bool]]:
    return [
        ApprovalRequest.status == ApprovalRequestStatus.APPROVED.value,
        _approval_started_at() < cutoff,
        *_not_a_stub(ApprovalRequest.resume_result),
    ]


async def _stub_one_batch(
    model: type[OperationRun] | type[ApprovalRequest],
    column: InstrumentedAttribute[Any],
    picked: list[ColumnElement[bool]],
    order: ColumnElement[Any] | InstrumentedAttribute[Any],
    removed_at: datetime,
) -> int:
    """Replace the answer of up to :data:`BATCH_SIZE` rows in one transaction.

    Returns how many rows the batch read. Each write checks *picked* again,
    so a row that changed since the read keeps its newer answer.
    """
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(model.id, column)
                .where(*picked)
                .order_by(order, model.id)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for row_id, answer in rows:
            if not isinstance(answer, dict):
                continue
            await session.execute(
                update(model)
                .where(model.id == row_id, *picked)
                .values({column.key: answer_stub(answer, removed_at)})
                .execution_options(synchronize_session=False)
            )
        await session.commit()
    return len(rows)


async def _stub_table(
    model: type[OperationRun] | type[ApprovalRequest],
    column: InstrumentedAttribute[Any],
    picked: list[ColumnElement[bool]],
    order: ColumnElement[Any] | InstrumentedAttribute[Any],
    deadline: float,
) -> tuple[int, bool]:
    """Stub all old rows of one table. Returns (rows, stopped early)."""
    total = 0
    while True:
        read = await _stub_one_batch(model, column, picked, order, datetime.now(UTC))
        total += read
        if read < BATCH_SIZE:
            return total, False
        if time.monotonic() >= deadline:
            return total, True


async def remove_stored_answers_older_than(cutoff: datetime) -> CleanupResult:
    """Replace every run answer and approval copy older than *cutoff* with a stub."""
    deadline = time.monotonic() + MAX_RUN_SECONDS
    runs, stopped = await _stub_table(
        OperationRun, OperationRun.result, _old_runs(cutoff), OperationRun.ended_at, deadline
    )
    copies = 0
    stopped = stopped or time.monotonic() >= deadline
    if not stopped:
        copies, stopped = await _stub_table(
            ApprovalRequest,
            ApprovalRequest.resume_result,
            _old_approval_copies(cutoff),
            _approval_started_at(),
            deadline,
        )
    return CleanupResult(runs=runs, approval_copies=copies, stopped_early=stopped)


async def _write_run_audit_row(
    result: CleanupResult, *, retention_days: int, cutoff: datetime, duration_ms: float
) -> None:
    """Write the audit row of one run. A failure is logged; the batches stay."""
    try:
        await write_internal_audit_row(
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator_sub=SYSTEM_OPERATOR_SUB,
            tenant_id=STORED_ANSWER_SYSTEM_TENANT_ID,
            method=INTERNAL_METHOD,
            path=STORED_ANSWER_PRUNE_PATH,
            status_code=200,
            duration_ms=duration_ms,
            payload={
                "runs_cleaned": result.runs,
                "approval_copies_cleaned": result.approval_copies,
                "retention_days": retention_days,
                "cutoff": cutoff.isoformat(),
                "stopped_early": result.stopped_early,
            },
        )
    except Exception:
        _log.exception("stored_answer_retention_audit_write_failed")


async def run_one_cleanup() -> CleanupResult | None:
    """One run: stub the old answers and write the audit row.

    Returns ``None`` when ``OPERATION_RESULT_RETENTION_DAYS`` is ``0`` (keep
    for ever): then nothing changes and no audit row is written.
    """
    started = time.perf_counter()
    retention_days = get_settings().operation_result_retention_days
    if retention_days == 0:
        _log.info("stored_answer_retention_disabled")
        return None
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    result = await remove_stored_answers_older_than(cutoff)
    duration_ms = (time.perf_counter() - started) * 1000.0
    _log.info(
        "stored_answer_retention_done",
        runs_cleaned=result.runs,
        approval_copies_cleaned=result.approval_copies,
        stopped_early=result.stopped_early,
        retention_days=retention_days,
        cutoff=cutoff.isoformat(),
    )
    await _write_run_audit_row(
        result, retention_days=retention_days, cutoff=cutoff, duration_ms=duration_ms
    )
    return result


async def _cleanup_loop() -> None:
    """Wait until a run is due, run, then run once a day."""
    _log.info(
        "stored_answer_retention_started",
        interval_seconds=PRUNE_INTERVAL_SECONDS,
        first_check_in_seconds=FIRST_RUN_DELAY_SECONDS,
    )
    await wait_until_first_run(
        job="stored_answer_retention",
        tenant_id=STORED_ANSWER_SYSTEM_TENANT_ID,
        operator_sub=SYSTEM_OPERATOR_SUB,
        path=STORED_ANSWER_PRUNE_PATH,
        interval_seconds=PRUNE_INTERVAL_SECONDS,
    )
    while True:
        try:
            await run_one_cleanup()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.exception("stored_answer_retention_failed", error_type=type(exc).__name__)
        note_loop_tick("stored_answer_retention", PRUNE_INTERVAL_SECONDS)
        await asyncio.sleep(PRUNE_INTERVAL_SECONDS)


def start_stored_answer_retention() -> asyncio.Task[None]:
    """Start the daily clean-up loop. The app start-up owns the task."""
    return asyncio.create_task(_cleanup_loop(), name="stored-answer-retention")


async def stop_stored_answer_retention(task: asyncio.Task[None]) -> None:
    """Cancel the clean-up loop and wait for it to end."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
