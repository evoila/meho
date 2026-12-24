# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Dashboard changes: claim each one once, group it by cause, publish it (#2507).

When a Dashboard's five-state rollup changes, exactly one caller claims the
change. A change to a worse state is then split into cause groups through the
topology graph, so one underlying cause gives exactly **one**
``check.dashboard.changed`` event. An event trigger can start an agent from
that event, for example the checks investigator of
``examples/checks-investigator/``. This module starts no agent itself.

The trigger seam
================

The seam is a **hook at #2505's runner result-persist path**:
:func:`investigate_on_transition` is called immediately after every
``record_sensor_result`` persist. It recomputes the rollup for exactly the
Dashboards containing the just-evaluated Sensor, compares against the
``check_dashboards.last_rollup_state`` memo (this hook is its only writer),
and updates the memo. Every evaluation is processed (not only state changes)
because a ``for:`` hold expiring flips a Dashboard non-green with no
sensor-state change; the memo-equality check is the cheap exit.

A **worsening** change into a non-green state publishes one event per cause
group. Every other claimed change publishes one event with no cause group.

Since #2719 the won claim has a second, independent consumer:
:mod:`meho_backplane.checks.notify` mails the Dashboard's configured recipient.
That consumer acts on **both** edge directions (an operator paged for
``critical`` needs the all-clear too) and applies its own per-Dashboard floor.

Since #5068 the claim also watches each **member** of the Dashboard. A
Dashboard that is already ``critical`` because of one Sensor used to hide
every later problem on it: a second Sensor turning ``critical`` did not
change the overall state, so nothing happened. Now the claim keeps a
per-``(dashboard, sensor)`` memo (``check_dashboard_sensors.last_member_state``,
the member's state as the rollup counts it) and compare-and-swaps it the
same way as the Dashboard memo. A member that gets worse while the
Dashboard's state stays the same produces one "new problem" mail through
the same notifier. Member changes publish no Dashboard event.

Known noise
===========

Before a cause group is published, :func:`_is_suppressed` reads the tenant
memory entry ``checks-noise-<group key>``. Its answer goes into the event as
``known_noise``, so a trigger can leave out a cause that an earlier finding
called harmless. MEHO writes that entry when a run that a Dashboard event
started ends with a finding (:mod:`meho_backplane.checks.findings`).

Identity
========

Topology and memory reads run under a synthetic per-tenant
:class:`~meho_backplane.auth.operator.Operator`
(:func:`~meho_backplane.checks.findings.investigator_operator`),
confined to the Sensor's own tenant -- no cross-tenant reach, no JWT forwarded,
the #2505 runner precedent. It never dispatches an operation. The started
agent signs in on its own, as its own principal.

Containment
===========

Every failure (a topology miss, a memory error, a failed publish, a task
crash) is contained, so the runner's result-persist path never fails because
of this hook. The grouping and the publish run in a fire-and-forget
:class:`asyncio.Task` anchored in a module-level strong-reference set, so the
persist path neither blocks nor raises.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import cast

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from meho_backplane.auth.operator import Operator
from meho_backplane.checks.assertions import CheckState
from meho_backplane.checks.auth_park import AUTH_PARK_REASON
from meho_backplane.checks.events import publish_dashboard_changed, target_name
from meho_backplane.checks.findings import NOISE_SLUG_PREFIX, investigator_operator
from meho_backplane.checks.notify import (
    DashboardNotice,
    MemberChange,
    NotifyMember,
    schedule_dashboard_notification,
)
from meho_backplane.checks.rollup import (
    _STALE_GRACE_SECONDS,
    MemberEvaluation,
    MemberState,
    NoAnswerState,
    _as_utc,
    evaluate_member,
    fold,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    CheckDashboard,
    CheckDashboardSensor,
    Sensor,
    SensorCadenceKind,
)
from meho_backplane.memory.schemas import MemoryScope
from meho_backplane.memory.service import MemoryService
from meho_backplane.scheduler.cron import (
    InvalidCronExpressionError,
    InvalidTimezoneError,
    next_fire_after,
)
from meho_backplane.topology.query import find_dependencies
from meho_backplane.topology.resolvers import AmbiguousNodeError, NodeNotFoundError

__all__ = [
    "TransitionClaims",
    "claim_transitions",
    "investigate_on_transition",
    "run_investigation",
    "send_claimed_transitions",
]

#: The topology node ``kind`` a registered target manifests as
#: (:data:`~meho_backplane.db.models.WELL_KNOWN_NODE_KINDS`); the correlation
#: anchor lookup pins ``resolve_node`` on ``(tenant_id, "target", name)``.
_TARGET_NODE_KIND = "target"

#: Worsening-transition rank. Only ``degraded`` / ``critical`` are firing
#: targets; ``ok`` / ``skip`` / ``unknown`` rank 0 (a Dashboard losing all
#: members -> ``unknown`` or going all-paused -> ``skip`` is not a symptom to
#: investigate). A transition fires iff ``rank[current] > rank[previous]`` and
#: ``current`` is a firing target -- exactly the matrix on #2507.
_FIRE_RANK: dict[str, int] = {
    "ok": 0,
    "skip": 0,
    "unknown": 0,
    "degraded": 1,
    "critical": 2,
}

#: Characters not admitted by ``memory.schemas.SLUG_PATTERN``
#: (``[A-Za-z0-9_\\-\\.]``). Runs collapse to a single ``-`` in :func:`_slugify`.
_SLUGIFY_RE = re.compile(r"[^a-z0-9_.-]+")

#: Per-process strong references to in-flight investigation tasks. ``asyncio``
#: holds only weak references to bare tasks, so without this set a
#: fire-and-forget investigation could be GC'd mid-flight (the run-store
#: rationale in ``agent/invocation.py``). The done-callback discards each entry
#: on completion so a long-lived worker does not accumulate finished tasks.
_INVESTIGATIONS: set[asyncio.Task[None]] = set()


def _log() -> structlog.typing.FilteringBoundLogger:
    """Resolve the structlog logger per call (not a module-level proxy).

    A module-level ``structlog.get_logger(__name__)`` proxy caches its bound
    methods on first use under the production ``cache_logger_on_first_use=True``
    config; a later :func:`structlog.testing.capture_logs` in the same worker
    then cannot reach the orphaned closure, so log assertions flake under
    pytest-xdist ``loadscope``. Resolving per call reads the live config each
    time (the discipline #2505's runner adopted).
    """
    return cast("structlog.typing.FilteringBoundLogger", structlog.get_logger(__name__))


@dataclass(frozen=True, slots=True)
class _MemberSnapshot:
    """A detached view of one non-green member Sensor the event and the mail need.

    Captured while the member row is fresh in the transition session, so the
    backgrounded investigation (which opens its own sessions) never touches an
    expired ORM object.
    """

    sensor_id: uuid.UUID
    name: str
    connector_id: str
    op_id: str
    target: dict[str, object] | None
    severity: str
    effective_state: str
    last_value: object
    last_evidence: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class _DashboardSnapshot:
    """A detached view of the changed Dashboard that its event needs.

    :attr:`investigator_prompt` is the Dashboard's text for the agent
    (#2721). It is read here, while the claim holds the row, because the
    background task opens its own sessions.
    """

    dashboard_id: uuid.UUID
    name: str
    previous_state: str
    current_state: str
    investigator_prompt: str | None


@dataclass(frozen=True, slots=True)
class _ClaimedTransition:
    """One rollup edge this caller won the compare-and-swap for (#2719).

    Returned for **both** edge directions, because the claim has two
    independent consumers: the events for triggers and the email
    notifier (both directions -- an operator paged for ``critical`` needs the
    all-clear too). :attr:`worsening` carries the direction so the routing in
    :func:`_process_transition` stays a plain read of the claim rather than a
    second rank computation, and :attr:`notice` is built inside the claim
    transaction while the Dashboard row is live.
    """

    dashboard: _DashboardSnapshot
    non_green: list[_MemberSnapshot]
    worsening: bool
    notice: DashboardNotice


@dataclass(frozen=True, slots=True)
class _DashboardClaims:
    """Everything one Dashboard's claim produced for this caller (#5068).

    :attr:`transition` is the Dashboard-level edge, or ``None`` when the
    overall state did not move or a concurrent caller won it.
    :attr:`member_notices` holds one notice per member Sensor that got
    worse while the overall state stayed the same -- empty whenever
    :attr:`transition` is set, because the members that got worse on a
    Dashboard edge ride along on the Dashboard notice instead
    (``DashboardNotice.member_changes``), for the notifier to mail on
    their own only when it suppresses the Dashboard mail.
    """

    transition: _ClaimedTransition | None
    member_notices: list[DashboardNotice]


#: One member row as the claim reads it: the link row (carrying the
#: per-Dashboard member memo), the Sensor, and its evaluation against ``now``.
_MemberRow = tuple[CheckDashboardSensor, Sensor, MemberEvaluation]


@dataclass(frozen=True, slots=True)
class _CauseGroup:
    """One correlated cause: the Sensors that one event covers.

    :attr:`key` is the deterministic group key (the deepest shared topology
    node, else the lone Sensor's slug); it is both the event's group key and
    the known-noise slug suffix, so the two cannot drift.
    """

    key: str
    members: tuple[_MemberSnapshot, ...]


async def investigate_on_transition(
    *,
    sensor_id: uuid.UUID,
    tenant_id: uuid.UUID,
    now: datetime | None = None,
    acknowledgement_expired: bool = False,
) -> None:
    """Detect Dashboard green->non-green transitions off one Sensor persist.

    The public entry point #2505's runner calls immediately after every
    ``record_sensor_result``. **Never raises** -- the runner's result-persist
    path must not fail because of this hook. The in-band work (memo
    compare-and-set) is cheap; the expensive investigation is spawned as a
    fire-and-forget task so this call returns promptly.

    Args:
        sensor_id: The Sensor whose evaluation was just persisted.
        tenant_id: The Sensor's tenant (every read/write here is scoped to it).
        now: Injection point for the rollup's hysteresis clock; defaults to the
            current instant (the read-path default #2506 uses).
        acknowledgement_expired: The persist that was just written ended the
            Sensor's acknowledgement because its time was up (#4128). When
            the Sensor still fails, each of its Dashboards gets an
            "acknowledgement ended" notice: no memo moved, so nothing else
            would put the warning mail back.
    """
    try:
        await _process_transition(
            sensor_id=sensor_id,
            tenant_id=tenant_id,
            now=now,
            acknowledgement_expired=acknowledgement_expired,
        )
    except Exception:
        # Contract: never propagate to the runner's persist path.
        _log().warning(
            "checks_investigation_failed",
            sensor_id=str(sensor_id),
            tenant_id=str(tenant_id),
            exc_info=True,
        )


async def _process_transition(
    *,
    sensor_id: uuid.UUID,
    tenant_id: uuid.UUID,
    now: datetime | None,
    acknowledgement_expired: bool = False,
) -> None:
    """Recompute affected Dashboards, maintain the memo, route the claim.

    For every Dashboard containing *sensor_id*, :func:`_claim_dashboard_transition`
    atomically coalesces concurrent transitions per ``(tenant, dashboard)``: it
    folds the members through #2506's pure rollup against *now*, compares against
    the persisted ``last_rollup_state`` (NULL treated as ``ok``), and
    compare-and-swaps the memo. Only the caller that *won* the swap gets a claim
    back, so two Sensor outcomes landing together on one Dashboard produce exactly
    one of everything downstream.

    A won claim has two independent consumers. A **worsening** transition into
    ``degraded`` / ``critical`` with at least one actively-failing member schedules
    a background task that publishes one event per cause group. **Every** claimed edge, both
    directions, is handed to the #2719 notifier, which applies its own
    ``notify_min_state`` floor -- so a ``critical -> ok`` recovery mails the
    all-clear too. No Broadcast event is
    published (#3758).

    A member Sensor that got worse while the Dashboard's state stayed the
    same (#5068) is handed to the notifier only, as a "new problem" notice;
    it publishes no Dashboard event. A member whose
    acknowledgement expired with this persist while it still fails (#4128)
    is handed to the notifier the same way, as an "acknowledgement ended"
    notice (:func:`_acknowledgement_ended`).
    """
    now = now or datetime.now(UTC)
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        dashboards = await _dashboards_for_sensor(session, tenant_id=tenant_id, sensor_id=sensor_id)
    dashboard_ids = [dashboard.id for dashboard in dashboards]
    if not dashboard_ids:
        return

    claims = TransitionClaims()
    for dashboard_id in dashboard_ids:
        claims.add(
            await _claim_dashboard_transition(
                sessionmaker,
                tenant_id=tenant_id,
                dashboard_id=dashboard_id,
                now=now,
                returned_sensor_id=sensor_id if acknowledgement_expired else None,
            )
        )
    await send_claimed_transitions(tenant_id, claims)


@dataclass
class TransitionClaims:
    """The Dashboard edges and member notices one result claimed.

    Built by :func:`claim_transitions` inside the transaction that records
    the result, and sent by :func:`send_claimed_transitions` once that
    transaction has committed.
    """

    transitions: list[_ClaimedTransition] = field(default_factory=list)
    member_notices: list[DashboardNotice] = field(default_factory=list)

    def add(self, claims: _DashboardClaims) -> None:
        if claims.transition is not None:
            self.transitions.append(claims.transition)
        self.member_notices.extend(claims.member_notices)


async def claim_transitions(
    session: AsyncSession,
    *,
    sensor_id: uuid.UUID,
    tenant_id: uuid.UUID,
    now: datetime,
    acknowledgement_expired: bool = False,
) -> TransitionClaims:
    """Claim the Dashboard edges of *sensor_id* in the caller's open transaction.

    The same claim as :func:`investigate_on_transition`, but in *session*,
    so it reads the result the caller just wrote and commits with it. A
    result that a later writer recovers can then never lose its warning:
    the edge is claimed before any other writer sees the result. Does not
    commit. Send the claims with :func:`send_claimed_transitions` after the
    commit.
    """
    claims = TransitionClaims()
    for dashboard in await _dashboards_for_sensor(
        session, tenant_id=tenant_id, sensor_id=sensor_id
    ):
        claims.add(
            await _claim_dashboard_in_session(
                session,
                tenant_id=tenant_id,
                dashboard_id=dashboard.id,
                now=now,
                returned_sensor_id=sensor_id if acknowledgement_expired else None,
            )
        )
    return claims


async def send_claimed_transitions(tenant_id: uuid.UUID, claims: TransitionClaims) -> None:
    """Publish the events and schedule the mails for committed *claims*.

    The events and the mails are independent consumers of one claim: a
    worsening change with a failing member gives one event per cause group,
    any other change gives one event, and the notifier decides for itself
    from the configured floor (both edge directions, #2719). No Broadcast
    event is published (#3758): checks keep their own notification pipeline.
    """
    for claim in claims.transitions:
        if claim.worsening and claim.non_green:
            _schedule_investigation(
                tenant_id=tenant_id, dashboard=claim.dashboard, members=claim.non_green
            )
        else:
            # #6180: a recovery, or a change with no failing member. A worsening
            # edge with failing members publishes one event per cause group in
            # ``_publish_group`` instead.
            await _publish_dashboard_event(tenant_id, claim.dashboard)
        schedule_dashboard_notification(claim.notice)
    for notice in claims.member_notices:
        schedule_dashboard_notification(notice)


async def _claim_dashboard_transition(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    dashboard_id: uuid.UUID,
    now: datetime,
    returned_sensor_id: uuid.UUID | None = None,
) -> _DashboardClaims:
    """Atomically claim one Dashboard's rollup transition and its member changes.

    Serialises concurrent evaluations of the same ``(tenant, dashboard)`` behind a
    transaction-scoped Postgres advisory lock (auto-released at commit; a no-op on
    the single-writer SQLite path), reads the member set **under the lock** so the
    fold sees a settled, committed view, then compare-and-swaps the
    ``last_rollup_state`` memo in a single conditional ``UPDATE``. Only the caller
    whose swap actually moved the memo (:func:`_claim_rollup_transition` returns
    ``True``) owns the transition; a concurrent caller that lost the swap returns
    ``None``. So exactly one investigation is scheduled per green->non-green edge,
    correlated over the full membership -- both the duplicate-run and
    partial-correlation races the memo-then-check sequence used to admit (#2575).

    The claim is returned for **both** edge directions (#2719); the worsening
    filter that used to live here now sits at the single routing site in
    :func:`_process_transition`, unchanged in meaning.

    Inside the same transaction, and under the same lock, each member's
    counted state is compare-and-swapped against the link row's
    ``last_member_state`` memo (#5068, :func:`_claim_member_changes`). A
    member that got worse while the overall state stayed the same yields a
    "new problem" notice; when the overall state moved, the Dashboard mail
    covers every member and the member memos are only brought up to date.
    *returned_sensor_id* names the member whose acknowledgement expired with
    this persist (#4128); while it still fails it yields an "acknowledgement
    ended" change, routed like a member change.

    The snapshots are detached while the ORM rows are live (before commit)
    because the backgrounded investigation opens its own sessions and the
    backgrounded notification opens none at all.
    """
    async with sessionmaker() as session:
        claims = await _claim_dashboard_in_session(
            session,
            tenant_id=tenant_id,
            dashboard_id=dashboard_id,
            now=now,
            returned_sensor_id=returned_sensor_id,
        )
        await session.commit()
    return claims


async def _claim_dashboard_in_session(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    dashboard_id: uuid.UUID,
    now: datetime,
    returned_sensor_id: uuid.UUID | None,
) -> _DashboardClaims:
    """The claim of :func:`_claim_dashboard_transition`, in *session*; does not commit."""
    await _lock_dashboard_transition(
        session, _dashboard_transition_lock_key(tenant_id, dashboard_id)
    )
    # Read fresh under the lock: the session may hold a copy loaded before it.
    dashboard = await session.get(CheckDashboard, dashboard_id, populate_existing=True)
    if dashboard is None or dashboard.tenant_id != tenant_id:
        return _DashboardClaims(transition=None, member_notices=[])
    no_answer = cast(NoAnswerState, dashboard.no_answer_state)
    evaluations: list[_MemberRow] = [
        (link, s, evaluate_member(_member_state(s), now, no_answer))
        for link, s in await _member_rows(session, dashboard_id=dashboard_id)
    ]
    current = fold([e for _, _, e in evaluations])
    previous_memo = dashboard.last_rollup_state
    previous = previous_memo or "ok"
    worsening = is_worsening(previous, current)
    dashboard_snapshot = _dashboard_snapshot(dashboard, previous, current)
    non_green = [
        _member_snapshot(s, ev)
        for _, s, ev in evaluations
        if ev.effective_state not in ("ok", "skip")
    ]
    claimed = False
    dashboard_edge = current != previous_memo
    # #6008: no claim while a Dashboard waits for members; a new one's first ok is silent.
    waiting = _is_waiting_first_state(previous_memo, current, evaluations, now)
    silent_first = previous_memo is None and current == "ok"
    if dashboard_edge and not waiting:
        # Compare-and-swap: fires once per edge; rowcount is the atomic claim token.
        claimed = await _claim_rollup_transition(
            session, dashboard_id, expected=previous_memo, new=current
        )
    changes: list[MemberChange] = []
    if (claimed or not dashboard_edge) and not waiting:
        # A caller that lost the Dashboard edge leaves the member memos to
        # the winner: its change belongs to a mail this caller does not own.
        # During a wait (#6711) the member memos stay too.
        changes = await _claim_member_changes(session, evaluations)
        if returned_sensor_id is not None:
            returned = _acknowledgement_ended(evaluations, returned_sensor_id, changes)
            if returned is not None:
                changes.append(returned)
    transition: _ClaimedTransition | None = None
    member_notices: list[DashboardNotice] = []
    if claimed and not silent_first:
        transition = _ClaimedTransition(
            dashboard=dashboard_snapshot,
            non_green=non_green,
            worsening=worsening,
            notice=_dashboard_notice(
                dashboard, dashboard_snapshot, non_green, member_changes=tuple(changes)
            ),
        )
    elif not dashboard_edge:
        member_notices = [
            _dashboard_notice(dashboard, dashboard_snapshot, non_green, member_change=change)
            for change in changes
        ]
    return _DashboardClaims(transition=transition, member_notices=member_notices)


def _is_waiting_first_state(
    previous_memo: str | None,
    current: str,
    evaluations: list[_MemberRow],
    now: datetime,
) -> bool:
    """True when the Dashboard is red only because members wait for a first result.

    Holds when the fold is ``degraded`` / ``critical`` and every failing member
    is only waiting for its first confirmed result (:func:`_awaits_first_result`).
    No claim is made, so the stored state stays and every later evaluation in
    the wait is judged the same way.

    A new Dashboard (no memo) waits without a limit (#6008). A Dashboard that
    already has a state (#6711, a member was added to it) waits only while no
    waiting member's wait is over (:func:`_wait_is_over`). After that the
    member alerts as ``degraded``, so a check that never runs, or never gets
    a confirmed result, is still noticed.
    """
    if current not in ("degraded", "critical"):
        return False
    failing = [
        (s, ev) for _, s, ev in evaluations if ev.effective_state in ("degraded", "critical")
    ]
    if not all(_awaits_first_result(s, ev) for s, ev in failing):
        return False
    if previous_memo is None:
        return True
    return not any(_wait_is_over(s, now) for s, _ in failing)


#: The run time limit of one check run, the same value as the runner's
#: ``_EVAL_TIMEOUT_SECONDS`` (the runner imports this module, so it cannot be
#: imported here; a test keeps the two equal).
_RUN_TIME_LIMIT_SECONDS = 30

#: The latest first due time the wait for a new member counts from.
_FIRST_DUE_CAP = timedelta(days=1)


def _wait_is_over(sensor: Sensor, now: datetime) -> bool:
    """True when a member may no longer wait for its first confirmed result.

    The wait ends at the first of two times. One is "overdue": ``next_fire_at``
    plus the rollup's grace, for a check that does not run. The other is a
    fixed limit that a running check cannot move (the runner moves
    ``next_fire_at`` before each run): the first due time after
    ``created_at``, plus a full confirmation window, plus the grace. The
    window has ``retry_times + 1`` steps. Each step is
    ``retry_backoff_seconds`` plus the run time limit plus one runner tick,
    so slow runs do not end the wait before a healthy result is confirmed.
    """
    grace = timedelta(seconds=_STALE_GRACE_SECONDS)
    at = _as_utc(now)
    if sensor.next_fire_at is not None and at > _as_utc(sensor.next_fire_at) + grace:
        return True
    from meho_backplane.checks import runner as checks_runner

    step = (
        sensor.retry_backoff_seconds + _RUN_TIME_LIMIT_SECONDS + checks_runner.TICK_INTERVAL_SECONDS
    )
    window = timedelta(seconds=(sensor.retry_times + 1) * step)
    return at > _first_due_at(sensor) + window + grace


def _first_due_at(sensor: Sensor) -> datetime:
    """The first due time of a Sensor after its ``created_at``, at most one day later.

    The cap keeps a rare cron (for example once a year), or an edit to one,
    from moving the end of the wait far out.
    """
    created = _as_utc(sensor.created_at)
    cap = created + _FIRST_DUE_CAP
    if sensor.cadence_kind == SensorCadenceKind.CRON.value and sensor.cron_expr:
        try:
            due = next_fire_after(sensor.cron_expr, created, sensor.timezone)
        except (InvalidCronExpressionError, InvalidTimezoneError):
            return created
    else:
        due = created + timedelta(seconds=sensor.interval_seconds or 0)
    return min(due, cap)


def _awaits_first_result(sensor: Sensor, evaluation: MemberEvaluation) -> bool:
    """True when a member is ``unknown`` only because it has no confirmed result yet.

    That is a Sensor that never ran, or one whose first results still wait for
    confirmation (``pending_state`` set while ``last_state`` is still the
    initial ``unknown``). A Sensor that ran and has no reading in waiting
    reports a real ``unknown`` (a timeout or a run error) and counts as failing.
    So does a Sensor that ever had a confirmed state (``state_since`` set): its
    ``unknown`` is real, also while a confirmation window is open.
    """
    if evaluation.raw_state != "unknown" or sensor.state_since is not None:
        return False
    if sensor.last_evaluated_at is None:
        return True
    return sensor.last_state == "unknown" and sensor.pending_state is not None


async def _claim_member_changes(
    session: AsyncSession,
    evaluations: list[_MemberRow],
) -> list[MemberChange]:
    """Compare-and-swap each member's counted state; return the worsening changes.

    The memo holds the member's **effective** state -- after the Sensor's
    ``severity`` cap and its ``for_seconds`` hold, exactly what the rollup
    folds -- so a held or capped member counts here as the Dashboard counts
    it. Members whose state did not move issue no write at all, so a steady
    Dashboard costs nothing extra per evaluation.

    A change is returned only when all of these hold:

    * this caller won the conditional ``UPDATE`` (:func:`_claim_member_state`),
      so two MEHO copies produce one notice, not two;
    * the memo was already set -- a ``NULL`` memo (a link row from before
      migration 0116) is recorded silently, so an upgrade never mails for
      problems that are already visible;
    * the edge is worsening (:func:`is_worsening`): ``ok`` / ``skip`` ->
      ``degraded`` / ``critical``, or ``degraded`` -> ``critical``. A member
      recovering while the Dashboard stays non-green is memoised but not
      mailed (#5068 boundary).

    The caller decides what a change becomes: its own "new problem" notice
    when the overall Dashboard state did not move, or a rider on the
    Dashboard notice when it did (the Dashboard mail names every non-green
    member, so the rider mails only if that mail is suppressed).
    """
    changes: list[MemberChange] = []
    for link, sensor, evaluation in evaluations:
        previous = link.last_member_state
        current = evaluation.effective_state
        if current == previous:
            continue
        won = await _claim_member_state(session, link, expected=previous, new=current)
        if not won or previous is None or not is_worsening(previous, current):
            continue
        changes.append(
            MemberChange(
                sensor_id=sensor.id,
                name=sensor.name,
                previous_state=previous,
                current_state=current,
            )
        )
    return changes


def _acknowledgement_ended(
    evaluations: list[_MemberRow],
    sensor_id: uuid.UUID,
    changes: list[MemberChange],
) -> MemberChange | None:
    """The "acknowledgement ended" change for *sensor_id*, if its warning must return.

    The Sensor's acknowledgement expired with the result that was just
    recorded (#4128). Its memos did not move, so no other change would mail.
    The change carries the member's counted state on both sides. ``None``
    when the member is green as the Dashboard counts it (nothing to warn
    about), or when this result also made it worse: its own change in
    *changes* mails already.
    """
    if any(change.sensor_id == sensor_id for change in changes):
        return None
    for _link, sensor, evaluation in evaluations:
        if sensor.id != sensor_id or evaluation.effective_state in ("ok", "skip"):
            continue
        return MemberChange(
            sensor_id=sensor.id,
            name=sensor.name,
            previous_state=evaluation.effective_state,
            current_state=evaluation.effective_state,
            acknowledgement_ended=True,
        )
    return None


def _dashboard_transition_lock_key(tenant_id: uuid.UUID, dashboard_id: uuid.UUID) -> int:
    """Map a ``(tenant, dashboard)`` pair to a stable signed-63-bit advisory-lock key.

    ``pg_advisory_xact_lock`` takes a ``bigint`` (signed 64-bit). A blake2b digest
    of the two UUIDs is deterministic and well-distributed; masking to 63 bits
    keeps it non-negative so it round-trips through asyncpg's ``bigint`` binding
    without tripping the sign bit. Mirrors
    :func:`meho_backplane.topology.scheduler._advisory_lock_key`.
    """
    digest = hashlib.blake2b(tenant_id.bytes + dashboard_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF


async def _lock_dashboard_transition(session: AsyncSession, key: int) -> None:
    """Take the transaction-scoped per-(tenant, dashboard) advisory lock on PG.

    Blocks until granted, then holds the lock until the caller's transaction
    commits / rolls back -- ``pg_advisory_xact_lock`` cannot be released manually,
    so a crash mid-claim never strands it (unlike the session-level
    ``pg_advisory_unlock`` pair the check-runner uses). A no-op on non-PostgreSQL
    dialects: the SQLite test path is single-writer, and the conditional-UPDATE
    compare-and-swap in :func:`_claim_rollup_transition` is what keeps the claim
    atomic there.
    """
    conn = await session.connection()
    if conn.dialect.name != "postgresql":
        return
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


async def _claim_rollup_transition(
    session: AsyncSession,
    dashboard_id: uuid.UUID,
    *,
    expected: str | None,
    new: str,
) -> bool:
    """Compare-and-swap the ``last_rollup_state`` memo; ``True`` iff this caller won.

    A single conditional ``UPDATE`` guarded on the memo still equalling the value
    the caller observed (``IS NOT DISTINCT FROM`` so a ``NULL`` memo compares
    cleanly). ``rowcount == 1`` means this caller moved the memo into *new* and
    owns the transition; ``rowcount == 0`` means a concurrent caller already moved
    it, so this caller must not fire. Atomic at the database independent of the
    advisory lock -- this is what makes the single-fire guarantee hold on the
    lockless SQLite path and replica-safe on Postgres.
    """
    result = await session.execute(
        update(CheckDashboard)
        .where(
            CheckDashboard.id == dashboard_id,
            CheckDashboard.last_rollup_state.is_not_distinct_from(expected),
        )
        .values(last_rollup_state=new)
    )
    return (result.rowcount or 0) == 1  # type: ignore[attr-defined]


async def _claim_member_state(
    session: AsyncSession,
    link: CheckDashboardSensor,
    *,
    expected: str | None,
    new: str,
) -> bool:
    """Compare-and-swap one link row's ``last_member_state``; ``True`` iff won.

    The member-level twin of :func:`_claim_rollup_transition`: one
    conditional ``UPDATE`` guarded on the memo still equalling the value this
    caller read (``IS NOT DISTINCT FROM`` so a ``NULL`` memo compares
    cleanly). ``rowcount == 1`` means this caller moved the memo and owns the
    change; ``0`` means a concurrent caller already moved it. Atomic at the
    database, so the single-notice guarantee holds on the lockless SQLite
    path too.
    """
    result = await session.execute(
        update(CheckDashboardSensor)
        .where(
            CheckDashboardSensor.dashboard_id == link.dashboard_id,
            CheckDashboardSensor.sensor_id == link.sensor_id,
            CheckDashboardSensor.last_member_state.is_not_distinct_from(expected),
        )
        .values(last_member_state=new)
    )
    return (result.rowcount or 0) == 1  # type: ignore[attr-defined]


async def _member_rows(
    session: AsyncSession,
    *,
    dashboard_id: uuid.UUID,
) -> list[tuple[CheckDashboardSensor, Sensor]]:
    """Load the Dashboard's members as ``(link row, sensor row)`` pairs.

    The claim needs the link row too (its ``last_member_state`` memo, #5068),
    which ``dashboard_repository.members_by_dashboard`` -- the read-path
    query -- does not return. Ordered by Sensor name so a multi-member
    change produces notices in a stable order.
    """
    stmt = (
        select(CheckDashboardSensor, Sensor)
        .join(Sensor, Sensor.id == CheckDashboardSensor.sensor_id)
        .where(CheckDashboardSensor.dashboard_id == dashboard_id)
        .order_by(Sensor.name, Sensor.id)
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    return [(link, sensor) for link, sensor in result.all()]


async def _dashboards_for_sensor(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    sensor_id: uuid.UUID,
) -> list[CheckDashboard]:
    """Return the tenant's Dashboards that reference *sensor_id*.

    Reverse membership lookup over the association table, riding
    ``check_dashboard_sensors_sensor_idx``. Tenant-scoped so a cross-tenant
    membership can never surface another tenant's Dashboard.
    """
    stmt = (
        select(CheckDashboard)
        .join(CheckDashboardSensor, CheckDashboardSensor.dashboard_id == CheckDashboard.id)
        .where(
            CheckDashboardSensor.sensor_id == sensor_id,
            CheckDashboard.tenant_id == tenant_id,
        )
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


def _member_state(sensor: Sensor) -> MemberState:
    """Project a ``sensor`` row into the fold-relevant :class:`MemberState`.

    Mirrors ``dashboard_service._member_state`` -- replicated here rather than
    imported so this module does not couple to a sibling's private helper.
    ``last_state`` is CHECK-constrained to the five-state vocabulary at the DB,
    so the narrowing cast is honest.
    """
    return MemberState(
        last_state=cast(CheckState, sensor.last_state),
        status=sensor.status,
        severity=sensor.severity,
        for_seconds=sensor.for_seconds,
        last_evaluated_at=sensor.last_evaluated_at,
        next_fire_at=sensor.next_fire_at,
        state_since=sensor.state_since,
        paused_after_refused_sign_in=sensor.status_reason == AUTH_PARK_REASON,
        resumed_after_refused_sign_in=bool(
            isinstance(sensor.last_evidence, dict)
            and sensor.last_evidence.get("resumed_after_refused_sign_in")
        ),
    )


def _member_snapshot(sensor: Sensor, evaluation: MemberEvaluation) -> _MemberSnapshot:
    """Detach a non-green member Sensor into the briefing snapshot."""
    return _MemberSnapshot(
        sensor_id=sensor.id,
        name=sensor.name,
        connector_id=sensor.connector_id,
        op_id=sensor.op_id,
        target=sensor.target,
        severity=sensor.severity,
        effective_state=evaluation.effective_state,
        last_value=sensor.last_value,
        last_evidence=sensor.last_evidence,
    )


def _dashboard_snapshot(
    dashboard: CheckDashboard, previous: str, current: str
) -> _DashboardSnapshot:
    """Detach the transitioning Dashboard into the snapshot its event needs."""
    return _DashboardSnapshot(
        dashboard_id=dashboard.id,
        name=dashboard.name,
        previous_state=previous,
        current_state=current,
        investigator_prompt=dashboard.investigator_prompt,
    )


def _dashboard_notice(
    dashboard: CheckDashboard,
    snapshot: _DashboardSnapshot,
    non_green: list[_MemberSnapshot],
    *,
    member_change: MemberChange | None = None,
    member_changes: tuple[MemberChange, ...] = (),
) -> DashboardNotice:
    """Detach the claim into the notifier's input (#2719).

    Built inside the claim transaction, while the ``check_dashboards`` row is
    still live, because the recipient config (``notify_email`` /
    ``notify_min_state``) lives on that row and the send runs on a background
    task with no session of its own. With *member_change* set the notice is
    a "new problem" notice (#5068): the Dashboard's state is unchanged and
    the change names the one member that got worse. *member_changes* rides
    on a Dashboard-edge notice: the members that got worse on that edge,
    which the notifier mails one by one only when it suppresses the
    Dashboard mail.
    """
    return DashboardNotice(
        tenant_id=dashboard.tenant_id,
        dashboard_id=snapshot.dashboard_id,
        name=snapshot.name,
        previous_state=snapshot.previous_state,
        current_state=snapshot.current_state,
        notify_email=dashboard.notify_email,
        notify_min_state=dashboard.notify_min_state,
        member_change=member_change,
        member_changes=member_changes,
        members=tuple(
            NotifyMember(
                sensor_id=m.sensor_id,
                name=m.name,
                effective_state=m.effective_state,
                last_value=m.last_value,
                last_evidence=m.last_evidence,
            )
            for m in non_green
        ),
    )


def is_worsening(previous: str, current: str) -> bool:
    """Return ``True`` iff *current* is a strictly worse non-green state.

    Fires on ``ok``/``skip`` -> ``degraded``/``critical`` and ``degraded`` ->
    ``critical``; never on an improving edge (``critical`` -> ``degraded``), an
    unchanged state, or a drop to ``unknown`` / ``skip``.
    """
    return _FIRE_RANK.get(current, 0) > _FIRE_RANK.get(previous, 0) and current in (
        "degraded",
        "critical",
    )


async def _publish_dashboard_event(
    tenant_id: uuid.UUID,
    dashboard: _DashboardSnapshot,
    *,
    group: _CauseGroup | None = None,
    known_noise: bool = False,
) -> None:
    """Publish one ``check.dashboard.changed`` event (#6180).

    *group* set: one cause group of a worsening edge (``worsening: true``).
    *group* ``None``: any other claimed edge (``worsening: false``, no cause
    group). Never raises, so a failed publish cannot stop the other groups or
    the notifier that runs beside it.
    """
    try:
        await publish_dashboard_changed(
            tenant_id=tenant_id,
            dashboard_id=dashboard.dashboard_id,
            dashboard_name=dashboard.name,
            previous_state=dashboard.previous_state,
            state=dashboard.current_state,
            worsening=group is not None,
            group_key=group.key if group is not None else None,
            members=[
                {
                    "sensor_id": str(member.sensor_id),
                    "name": member.name,
                    "state": member.effective_state,
                    "target": target_name(member.target),
                    "connector_id": member.connector_id,
                    "op_id": member.op_id,
                }
                for member in (group.members if group is not None else ())
            ],
            known_noise=known_noise,
            investigator_prompt=dashboard.investigator_prompt,
        )
    except Exception:
        _log().warning(
            "checks_dashboard_event_failed",
            dashboard_id=str(dashboard.dashboard_id),
            tenant_id=str(tenant_id),
            exc_info=True,
        )


def _schedule_investigation(
    *,
    tenant_id: uuid.UUID,
    dashboard: _DashboardSnapshot,
    members: list[_MemberSnapshot],
) -> None:
    """Spawn the correlated investigation as a tracked fire-and-forget task."""
    task = asyncio.create_task(
        _guarded_investigation(tenant_id=tenant_id, dashboard=dashboard, members=members),
        name=f"checks-investigate-{dashboard.dashboard_id}",
    )
    _INVESTIGATIONS.add(task)
    task.add_done_callback(_INVESTIGATIONS.discard)


async def _guarded_investigation(
    *,
    tenant_id: uuid.UUID,
    dashboard: _DashboardSnapshot,
    members: list[_MemberSnapshot],
) -> None:
    """Run one investigation with a top-level guard so a crash cannot leak.

    ``CancelledError`` propagates so lifespan shutdown tears the task down
    cleanly; any other exception is logged and swallowed (the containment
    contract). Per-group errors are already contained inside
    :func:`_publish_group`; this is the belt-and-braces backstop.
    """
    try:
        await run_investigation(tenant_id=tenant_id, dashboard=dashboard, members=members)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log().warning(
            "checks_investigation_failed",
            dashboard_id=str(dashboard.dashboard_id),
            tenant_id=str(tenant_id),
            exc_info=True,
        )


async def run_investigation(
    *,
    tenant_id: uuid.UUID,
    dashboard: _DashboardSnapshot,
    members: list[_MemberSnapshot],
) -> None:
    """Group the non-green members by cause and publish one event per group.

    Public so the runner-scheduled task and tests share one entry. Correlation
    (topology forward-closure + union-find) collapses members sharing a common
    cause into one group. Budget, kill switch and "one unfinished run per
    cause" are checked by the event matcher when it starts an agent, not here.
    """
    operator = investigator_operator(tenant_id)
    for group in await _correlate(operator, members):
        await _publish_group(operator, tenant_id, dashboard, group)


async def _correlate(operator: Operator, members: list[_MemberSnapshot]) -> list[_CauseGroup]:
    """Group members by shared topology closure; one group per common cause.

    Each member maps to its topology anchor via its registered target's name
    (``kind="target"``); :func:`find_dependencies` returns the forward closure.
    Two members share a group iff their closures intersect (union-find handles
    transitivity). A member whose anchor is unresolvable -- no ``name`` in the
    target dict, or an untracked / ambiguous node (:class:`NodeNotFoundError` /
    :class:`AmbiguousNodeError`, the expected state for every non-k8s target
    today) -- has no closure and forms its own singleton, so correlation
    degrades gracefully to per-Sensor investigations when topology has no data.
    """
    closures: dict[uuid.UUID, dict[tuple[str, str], int] | None] = {}
    for member in members:
        closures[member.sensor_id] = await _closure_for(operator, member)

    ids = [m.sensor_id for m in members]
    parent: dict[uuid.UUID, uuid.UUID] = {sid: sid for sid in ids}

    def find(node: uuid.UUID) -> uuid.UUID:
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(a: uuid.UUID, b: uuid.UUID) -> None:
        parent[find(a)] = find(b)

    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            ci, cj = closures[ids[i]], closures[ids[j]]
            if ci is not None and cj is not None and (ci.keys() & cj.keys()):
                union(ids[i], ids[j])

    by_member = {m.sensor_id: m for m in members}
    grouped: dict[uuid.UUID, list[_MemberSnapshot]] = {}
    for sid in ids:
        grouped.setdefault(find(sid), []).append(by_member[sid])

    groups = [
        _CauseGroup(key=_group_key(gmembers, closures), members=tuple(gmembers))
        for gmembers in grouped.values()
    ]
    # Deterministic order (the determinism the AC asserts).
    groups.sort(key=lambda g: g.key)
    return groups


async def _closure_for(
    operator: Operator, member: _MemberSnapshot
) -> dict[tuple[str, str], int] | None:
    """Return the member's forward topology closure, or ``None`` when unresolved.

    Keyed ``(kind, name) -> minimum depth``. ``None`` means "no anchor" -- the
    member forms a singleton group. Every failure is a graceful ``None``: an
    untracked / ambiguous anchor, or an unexpected topology error (logged).
    """
    anchor = _anchor_name(member.target)
    if anchor is None:
        return None
    try:
        nodes = await find_dependencies(operator, anchor, kind=_TARGET_NODE_KIND)
    except (NodeNotFoundError, AmbiguousNodeError):
        # The expected miss for every non-k8s / alias / target-less Sensor.
        return None
    except Exception:
        _log().warning(
            "checks_investigation_topology_error",
            anchor=anchor,
            tenant_id=str(operator.tenant_id),
            exc_info=True,
        )
        return None
    closure: dict[tuple[str, str], int] = {}
    for node in nodes:
        key = (node.kind, node.name)
        if key not in closure or node.depth < closure[key]:
            closure[key] = node.depth
    return closure


def _anchor_name(target: dict[str, object] | None) -> str | None:
    """Extract the topology anchor name from a Sensor's dispatch target.

    A Sensor references a registered target by name-or-alias under the ``name``
    key (the canonical dispatch-target shape). Only a non-empty string ``name``
    is a usable anchor; anything else (``None`` target, ``{"target_id": ...}``,
    a blank name) yields ``None`` -> singleton path.
    """
    if isinstance(target, dict):
        name = target.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _group_key(
    members: list[_MemberSnapshot],
    closures: dict[uuid.UUID, dict[tuple[str, str], int] | None],
) -> str:
    """Derive the deterministic key for one correlated group.

    When the group's resolved closures share a common node, the key is that
    shared node with the **maximal minimum depth** (the deepest common cause),
    ties broken lexicographically by ``(kind, name)`` -- slugified. Otherwise
    (a lone anchorless Sensor, or a transitively-linked group with no all-common
    node) the key falls back to the smallest member Sensor slug, so a singleton
    is keyed on its own Sensor (the AC's NodeNotFoundError case).
    """
    resolved = [closure for m in members if (closure := closures[m.sensor_id]) is not None]
    if resolved:
        common: set[tuple[str, str]] = set(resolved[0])
        for closure in resolved[1:]:
            common &= set(closure)
        if common:

            def _rank(node: tuple[str, str]) -> tuple[int, str, str]:
                min_depth = min(c[node] for c in resolved if node in c)
                # Largest min-depth first (negate), then (kind, name) ascending.
                return (-min_depth, node[0], node[1])

            best = min(common, key=_rank)
            # Append a digest of the original (kind, name) so two distinct
            # topology causes that slugify to the same string do not share a
            # suppression key (which would suppress one when the other is muted).
            return f"{_slugify(f'{best[0]}-{best[1]}')}-{_identity_digest(best[0], best[1])}"
    return min(_sensor_group_key(m) for m in members)


def _sensor_group_key(member: _MemberSnapshot) -> str:
    """Deterministic singleton key for an anchorless / uncorrelated Sensor."""
    return f"{_slugify(member.name)}-{member.sensor_id.hex[:8]}"


def _slugify(value: str) -> str:
    """Collapse *value* to the memory-slug alphabet (``[a-z0-9_.-]``).

    Lower-cases, replaces runs of out-of-alphabet characters with ``-``, and
    trims separators. Non-empty by construction so ``checks-noise-<key>`` always
    satisfies ``memory.schemas.SLUG_PATTERN``.
    """
    slug = _SLUGIFY_RE.sub("-", value.strip().lower()).strip("-.")
    return slug or "node"


def _identity_digest(*parts: str) -> str:
    """Short stable digest disambiguating a slug from its source identity.

    ``_slugify`` is lossy (``prod/db`` and ``prod db`` collapse to the same
    slug; a separator-only name becomes ``node``), so two distinct identities
    can otherwise share a suppression key / ``work_ref``. Appending this digest
    of the *original* parts makes the key collision-resistant while staying in
    the ``[a-z0-9_.-]`` slug alphabet.
    """
    raw = "\x00".join(parts).encode("utf-8", "surrogatepass")
    return hashlib.sha256(raw).hexdigest()[:8]


async def _publish_group(
    operator: Operator,
    tenant_id: uuid.UUID,
    dashboard: _DashboardSnapshot,
    group: _CauseGroup,
) -> None:
    """Check one cause group for known noise and publish its event.

    Contains every failure, so one group's problem never stops the other
    groups or the task.
    """
    try:
        known_noise = await _is_suppressed(MemoryService(), operator, group.key)
        await _publish_dashboard_event(tenant_id, dashboard, group=group, known_noise=known_noise)
        if known_noise:
            _log().info(
                "checks_investigation_suppressed",
                dashboard_id=str(dashboard.dashboard_id),
                group_key=group.key,
                tenant_id=str(tenant_id),
            )
    except Exception:
        _log().warning(
            "checks_investigation_failed",
            dashboard_id=str(dashboard.dashboard_id),
            group_key=group.key,
            tenant_id=str(tenant_id),
            exc_info=True,
        )


async def _is_suppressed(memory: MemoryService, operator: Operator, group_key: str) -> bool:
    """Return ``True`` iff a known-noise policy suppresses re-escalation.

    Reads the ``checks-noise-<group-key>`` tenant memory entry (if any) and
    suppresses iff its metadata ``re_escalate`` is falsey. A missing entry (novel
    red) or an ``re_escalate=true`` entry (still actionable) does not suppress.
    Decided on metadata, never body prose, so no LLM call is needed to decide.
    """
    slug = f"{NOISE_SLUG_PREFIX}{group_key}"
    # Exact (scope, slug) lookup. A ``list_memories(slug_pattern=...)`` query is
    # a *substring* filter capped at a limit, so an exact suppression entry can
    # be pushed past the cap by unrelated slugs that merely contain this one --
    # silently failing to suppress a known-noise cause (a needless agent run).
    # ``recall`` resolves the single ``(TENANT, slug)`` entry the closed loop
    # writes via ``remember`` (same scope + slug), with no cap to hide behind.
    entry = await memory.recall(operator, MemoryScope.TENANT, slug)
    if entry is None:
        return False
    return _is_falsey(entry.metadata.get("re_escalate"))


def _is_falsey(value: object) -> bool:
    """Interpret a metadata ``re_escalate`` value as an explicit false.

    Robust to the bool round-trip through the memory index and to a stringified
    ``"false"`` an operator hand-edit might leave.
    """
    if value is False:
        return True
    return isinstance(value, str) and value.strip().lower() == "false"


async def _await_pending_investigations() -> None:
    """Await all in-flight investigation tasks -- a deterministic test seam.

    Production spawns investigations fire-and-forget; tests call this to drain
    them before asserting on the invoker / memory. Mirrors the runner's
    in-flight-drain discipline.
    """
    pending = [task for task in _INVESTIGATIONS if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
