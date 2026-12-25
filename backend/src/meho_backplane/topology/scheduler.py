# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Scheduled background topology-refresh loop.

Initiative #363 (G9.1), Task #450 (T3). :func:`start_topology_refresh_scheduler`
returns an :class:`asyncio.Task` the FastAPI lifespan owns: it sweeps
every tenant's targets on the fixed 3600 s
(:data:`REFRESH_INTERVAL_SECONDS`) cadence, calling
:func:`~meho_backplane.topology.refresh.refresh_target_topology`
per target.

Why ``asyncio.create_task`` and not APScheduler 4.x
---------------------------------------------------

Task #450's body prefers APScheduler 4.x **but explicitly allows**
reusing an in-lifespan ``asyncio`` loop instead. APScheduler 4.x has
never shipped a stable release — only ``4.0.0aN`` alphas, which the
maintainer documents as "should NOT be used in production". The chassis
ships to a production governance backplane and follows a "no new
substrate / minimal dependencies" discipline (``CLAUDE.md``). A stdlib
``asyncio`` loop registered in the lifespan is zero-dependency, is the
issue's own stated fallback, and is the same shape the lifespan already
uses for other long-lived resources. APScheduler can be revisited once
4.x is stable and a richer scheduling need (cron expressions, persisted
jobs) actually exists.

Stampede protection
-------------------

Two backplane replicas share one Postgres. Without coordination both
would refresh the same target every cadence, doubling discovery load on
the vendor API. Each ``(tenant, target)`` refresh is wrapped in a
session-level PostgreSQL advisory lock keyed on a stable 63-bit hash of
``(tenant_id, target_id)``: ``pg_try_advisory_lock`` (non-blocking — a
replica that loses the race skips that target this sweep rather than
queueing) and ``pg_advisory_unlock`` on the way out. On non-PostgreSQL
dialects (the SQLite unit-test path) the lock is a no-op: the test
process is single-replica so there is nothing to stampede.

Failure isolation + backoff
---------------------------

Every per-target refresh runs inside its own ``try`` / ``except`` so one
bad target (unreachable connector, malformed hints) never stalls the
rest of the sweep. A failing target is put on exponential backoff —
``2 x interval`` per consecutive failure, capped at 4 h — tracked
in-memory; a success clears the backoff. The next sweep skips a target
still inside its backoff window.

Expected refusals (#4952)
-------------------------

Four failures are expected outcomes, not crashes, and are not logged with
a stack trace:

* The target's sign-in needs a person. The scheduled run carries
  ``raw_jwt=""``. MEHO does not read a target's credentials from Vault
  without a person's token, and the connectors' own guards in front of
  their credential caches refuse such a call for any credential store.
  Both raise
  :class:`~meho_backplane.connectors._shared.vault_creds.OperatorTokenRequiredError`
  (#7435). A connector package should raise this type for the same
  case. A target with a background login never counts as this case. For
  now the scheduler also counts the parent type
  :class:`~meho_backplane.connectors._shared.vault_creds.VaultCredentialsReadError`
  as this case when the target's ``secret_ref`` points at Vault, for
  packages that still raise the older type: a call without a person's
  token can never read such a secret. The error text is never read.
  Every other error stays an error, also the parent type for a secret
  in another store and a target with no ``secret_ref`` (for a call
  without a person's token, the guards check the reference first).
* The target has a background login, but it cannot be used (#7447): the
  check runner's service login is not set up, or the path is the same
  secret as ``secret_ref``
  (:class:`~meho_backplane.targets.background_login.BackgroundLoginUnavailableError`).
* The target's password is kept at a site (a ``local:`` reference), so only
  the runner of that site can read it
  (:class:`~meho_backplane.connectors._shared.local_creds.LocalSecretKeptAtSiteError`).
* No connector supports the target's product
  (:class:`~meho_backplane.connectors.resolver.NoMatchingConnector`).
  That is a problem in the target record, not in the code.

All still go on backoff. They count under their own metric outcome
(``skipped_no_credentials`` / ``no_connector``), and each refused
refresh logs one ``warning`` line without a stack trace. A sweep that
skips the target because it still waits for its retry delay logs
nothing. Any other failure, including a credential store that cannot be
reached, still counts as ``error`` and logs the stack trace every time.

Background login (#7447)
------------------------

A target with a ``background_secret_ref`` is refreshed with that login and
nothing else. The secret is read with the check runner's service login, and
the refresh gets a copy of the target that carries the background login
(:mod:`meho_backplane.targets.background_login`). There is no fallback to
``secret_ref``: when the background login cannot be used, the target is
skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Final

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.runner_identity import check_runner_jwt
from meho_backplane.connectors._shared.credential_backend import parse_credential_scheme
from meho_backplane.connectors._shared.local_creds import LocalSecretKeptAtSiteError
from meho_backplane.connectors._shared.vault_creds import (
    OperatorTokenRequiredError,
    VaultCredentialsReadError,
)
from meho_backplane.connectors.resolver import NoMatchingConnector
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target, Tenant
from meho_backplane.metrics import TOPOLOGY_REFRESH_TOTAL, note_loop_tick
from meho_backplane.settings import get_settings
from meho_backplane.targets.background_login import (
    BackgroundLoginUnavailableError,
    with_background_login,
)
from meho_backplane.topology.refresh import refresh_target_topology

__all__ = [
    "start_topology_refresh_scheduler",
    "stop_topology_refresh_scheduler",
]

_log = structlog.get_logger(__name__)

#: The acting identity for scheduler-driven refreshes. The refresh
#: service writes one ``audit_log`` row per refresh; a stable synthetic
#: sub makes scheduled refreshes filterable in audit queries and
#: distinct from operator-driven ones (same pattern the connectors use
#: for system-context operators).
_SYSTEM_OPERATOR_SUB = "system:topology-scheduler"

#: Per-target backoff ceiling: a permanently-failing target is retried
#: at most every 4 hours regardless of how small the base interval is.
_MAX_BACKOFF_SECONDS = 4 * 3600

#: Expected per-target refusals (#4952): the metric ``outcome`` and the
#: plain reason the warning carries.
_NEEDS_A_PERSON: tuple[str, str] = (
    "skipped_no_credentials",
    "the scheduled refresh runs without a person's token, and MEHO reads the "
    "target's credentials only for a logged-in person, so run "
    "'meho topology refresh <target>' as a logged-in operator",
)
_NO_BACKGROUND_LOGIN: tuple[str, str] = (
    "skipped_no_credentials",
    "the scheduled refresh cannot use the target's background login, and it never "
    "uses the main login instead; the detail names what to fix",
)
_KEPT_AT_A_SITE: tuple[str, str] = (
    "skipped_no_credentials",
    "the target's password is kept at a site, and only the runner of that site reads it",
)
_NO_CONNECTOR: tuple[str, str] = (
    "no_connector",
    "no registered connector supports the target's product and version; fix the target record",
)


def _advisory_lock_key(tenant_id: uuid.UUID, target_id: uuid.UUID) -> int:
    """Map a ``(tenant, target)`` pair to a stable signed-63-bit lock key.

    ``pg_advisory_lock`` takes a ``bigint`` (signed 64-bit). A blake2b
    digest of the two UUIDs gives a deterministic, well-distributed key;
    masking to 63 bits keeps it non-negative so it round-trips through
    asyncpg's ``bigint`` binding without overflow on the sign bit.
    """
    digest = hashlib.blake2b(tenant_id.bytes + target_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF


@dataclass
class _TargetBackoff:
    """In-memory per-target failure state for the backoff ladder."""

    consecutive_failures: int = 0
    #: ``time.monotonic()`` value before which the target is skipped.
    skip_until: float = 0.0


@dataclass
class _SchedulerState:
    """Mutable per-process scheduler state (backoff table)."""

    backoff: dict[uuid.UUID, _TargetBackoff] = field(default_factory=dict)


def _system_operator(tenant_id: uuid.UUID) -> Operator:
    """Build the synthetic per-tenant operator scheduled refreshes run as.

    ``raw_jwt`` is the empty string — a scheduled refresh has no person's
    token to forward. MEHO reads a target's credentials from Vault only
    under a person's token (the guard in
    :meth:`~meho_backplane.connectors._shared.vault_creds.VaultCredentialBackend.load_secret_data`),
    and the connectors' own guards in front of their credential caches
    refuse a call without one for any credential store. So a connector
    that needs the target's credentials to fill the map refuses the
    scheduled run with an
    :class:`~meho_backplane.connectors._shared.vault_creds.OperatorTokenRequiredError`.
    The scheduler reports that as an expected outcome (#4952, #7435); an
    operator updates such targets with ``meho topology refresh <target>``.
    ``OPERATOR`` role satisfies the model's required field; the refresh
    path does not gate on role.
    """
    return Operator(
        sub=_SYSTEM_OPERATOR_SUB,
        name=None,
        email=None,
        raw_jwt="",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        in_code_kind="system",
    )


async def _background_operator(tenant_id: uuid.UUID) -> Operator:
    """Build the operator that reads a background login: the check runner's token.

    The same rule as for the check runner holds: on a Vault install the
    service login needs a Vault role of its own, so the read never runs under
    the shared, wider role. ``check_runner_dispatch`` picks that role and
    keeps each Vault read inside the tenant's folder.

    Raises :class:`BackgroundLoginUnavailableError` naming the setting to fix.
    """
    # Imported here: the check runner pulls in the dispatcher.
    from meho_backplane.checks.runner import sensor_runner_refusal

    settings = get_settings()
    if not (
        settings.check_runner_client_id and settings.check_runner_client_secret.get_secret_value()
    ):
        raise BackgroundLoginUnavailableError(
            "the check runner's service login is not set; set CHECK_RUNNER_CLIENT_ID "
            "and CHECK_RUNNER_CLIENT_SECRET"
        )
    refusal = sensor_runner_refusal()
    if refusal is not None:
        raise BackgroundLoginUnavailableError(refusal)
    token = await check_runner_jwt()
    if not token:
        raise BackgroundLoginUnavailableError(
            "the login server gave no token for the check runner's service login "
            "(CHECK_RUNNER_CLIENT_ID); see the log line check_runner_token_failed"
        )
    return _system_operator(tenant_id).model_copy(
        update={"raw_jwt": token, "check_runner_dispatch": True}
    )


async def _refresh(target: Target) -> None:
    """Refresh *target* with its background login when it has one, else as before."""
    if not target.background_secret_ref:
        await refresh_target_topology(target, _system_operator(target.tenant_id))
        return
    background_target = with_background_login(target)
    operator = await _background_operator(target.tenant_id)
    await refresh_target_topology(background_target, operator, login="background")


async def _try_advisory_lock(session: AsyncSession, key: int) -> bool:
    """Acquire a session-level PG advisory lock; ``True`` on non-PG.

    Returns ``True`` when the lock is held (or the dialect has no
    advisory locks, i.e. the single-replica SQLite test path) and the
    caller should proceed with the refresh; ``False`` when another
    replica holds it and this target should be skipped this sweep.
    """
    conn = await session.connection()
    if conn.dialect.name != "postgresql":
        return True
    locked = await session.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})
    return bool(locked)


async def _advisory_unlock(session: AsyncSession, key: int) -> None:
    """Release a session-level PG advisory lock; no-op on non-PG."""
    conn = await session.connection()
    if conn.dialect.name != "postgresql":
        return
    await session.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})


async def _refresh_one_target(
    target: Target,
    state: _SchedulerState,
) -> None:
    """Refresh a single target under its advisory lock, isolating failure.

    A lock-session is opened solely to host the advisory lock for the
    duration of the refresh (the refresh service opens its own
    transactional session for the reconcile). The lock is released in a
    ``finally`` so a crash mid-refresh never strands it for the rest of
    the connection's life.
    """
    target_id = target.id
    tenant_id = target.tenant_id
    bo = state.backoff.get(target_id)
    if bo is not None and time.monotonic() < bo.skip_until:
        return

    key = _advisory_lock_key(tenant_id, target_id)
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as lock_session:
        if not await _try_advisory_lock(lock_session, key):
            TOPOLOGY_REFRESH_TOTAL.labels(outcome="skipped_locked").inc()
            _log.info(
                "topology_refresh_skipped_locked",
                target_id=str(target_id),
                tenant_id=str(tenant_id),
            )
            return
        try:
            await _refresh(target)
            TOPOLOGY_REFRESH_TOTAL.labels(outcome="ok").inc()
            state.backoff.pop(target_id, None)
        except Exception as exc:
            _record_failure(target, state, exc)
        finally:
            await _advisory_unlock(lock_session, key)


def _secret_is_in_vault(target: Target) -> bool:
    """Return ``True`` when *target*'s ``secret_ref`` resolves to the Vault store.

    Read from the target record, the same way the shared loader picks the
    store: an explicit ``<kind>:`` prefix, else the deployment default.
    """
    ref = (target.secret_ref or "").strip()
    if not ref:
        return False
    kind = parse_credential_scheme(ref) or get_settings().credential_backend
    return kind == "vault"


def _needs_a_person(exc: Exception, target: Target) -> bool:
    """Return ``True`` when *exc* means the target's sign-in needs a person (#7435).

    MEHO's Vault reader and the connectors' own guards raise
    :class:`OperatorTokenRequiredError`, for any store. A connector
    package should raise it too. A package that still raises the parent
    :class:`VaultCredentialsReadError` for the same case is counted only
    when the target's secret is in Vault: the parent type alone also
    covers other read faults (no ``secret_ref``, a missing field), and a
    run without a person's token can never read a Vault secret, so that
    refusal is the real reason.
    """
    if isinstance(exc, OperatorTokenRequiredError):
        return True
    return isinstance(exc, VaultCredentialsReadError) and _secret_is_in_vault(target)


def _classify_expected_refusal(exc: Exception, target: Target) -> tuple[str, str] | None:
    """Return ``(outcome, reason)`` when *exc* is an expected refusal, else ``None``."""
    if isinstance(exc, BackgroundLoginUnavailableError):
        return _NO_BACKGROUND_LOGIN
    if isinstance(exc, LocalSecretKeptAtSiteError):
        return _KEPT_AT_A_SITE
    # A refresh with a background login has a token: its errors are real ones.
    if not target.background_secret_ref and _needs_a_person(exc, target):
        return _NEEDS_A_PERSON
    if isinstance(exc, NoMatchingConnector):
        return _NO_CONNECTOR
    return None


#: Fixed topology refresh cadence in seconds (3600 s = 1 h).
REFRESH_INTERVAL_SECONDS: Final[int] = 3600


def _record_failure(target: Target, state: _SchedulerState, exc: Exception) -> None:
    """Put *target* on backoff and report the failure.

    Must be called from inside the ``except`` block that caught *exc*:
    the unexpected-error branch uses ``_log.exception``, which reads the
    active exception for the stack trace.

    An expected refusal (see :func:`_classify_expected_refusal`) counts under its
    own metric outcome and logs one ``warning`` without a stack trace on
    every refused refresh (#7435). Anything
    else counts as ``error`` and logs ``topology_refresh_target_failed``
    with the full stack trace on every failure.
    """
    bo = state.backoff.setdefault(target.id, _TargetBackoff())
    bo.consecutive_failures += 1
    interval = REFRESH_INTERVAL_SECONDS
    delay = min(interval * (2**bo.consecutive_failures), _MAX_BACKOFF_SECONDS)
    bo.skip_until = time.monotonic() + delay

    expected = _classify_expected_refusal(exc, target)
    if expected is None:
        TOPOLOGY_REFRESH_TOTAL.labels(outcome="error").inc()
        _log.exception(
            "topology_refresh_target_failed",
            target_id=str(target.id),
            target_name=target.name,
            tenant_id=str(target.tenant_id),
            product=target.product,
            consecutive_failures=bo.consecutive_failures,
            backoff_seconds=delay,
        )
        return

    outcome, reason = expected
    TOPOLOGY_REFRESH_TOTAL.labels(outcome=outcome).inc()
    _log.warning(
        "topology_refresh_target_skipped",
        target_id=str(target.id),
        target_name=target.name,
        tenant_id=str(target.tenant_id),
        product=target.product,
        outcome=outcome,
        reason=reason,
        detail=str(exc),
        backoff_seconds=delay,
    )


async def _run_one_sweep(state: _SchedulerState) -> None:
    """Walk every tenant's live targets once, refreshing each in isolation.

    Targets are enumerated tenant-by-tenant so the per-tenant boundary
    the rest of the graph enforces is visible in the iteration shape
    itself. A failure refreshing any single target is swallowed by
    :func:`_refresh_one_target`; this sweep always completes.

    Soft-deleted targets (``deleted_at IS NOT NULL``, G0.14-T4 #1145)
    are excluded — same filter the resolver, REST list, MCP
    ``list_targets``, and the broadcast feed dropdown apply. Without
    this, a tenant_admin's DELETE would leave the scheduler probing
    the dead row every cadence: connector calls, audit rows, broadcast
    events, and graph_node reconciliation against a retired target,
    partially defeating the credential-hygiene use-case the soft-delete
    surface exists to enable.
    """
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        tenant_ids = list((await session.execute(select(Tenant.id))).scalars().all())
        targets_by_tenant: dict[uuid.UUID, list[Target]] = {}
        for tid in tenant_ids:
            rows = list(
                (
                    await session.execute(
                        select(Target).where(
                            Target.tenant_id == tid,
                            Target.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            targets_by_tenant[tid] = rows

    for targets in targets_by_tenant.values():
        for target in targets:
            await _refresh_one_target(target, state)


async def _scheduler_loop() -> None:
    """The forever loop: sweep, sleep one cadence, repeat.

    The loop body is fully guarded so a transient failure enumerating
    tenants/targets logs and waits for the next cadence rather than
    killing the background task (which would silently stop all
    scheduled refreshes until the next process restart).
    ``asyncio.CancelledError` propagates so lifespan shutdown can stop
    the task cleanly.
    """
    state = _SchedulerState()
    _log.info(
        "topology_refresh_scheduler_started",
        interval_seconds=REFRESH_INTERVAL_SECONDS,
    )
    while True:
        try:
            await _run_one_sweep(state)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("topology_refresh_sweep_failed")
        note_loop_tick("topology_scheduler", REFRESH_INTERVAL_SECONDS)
        await asyncio.sleep(REFRESH_INTERVAL_SECONDS)


def start_topology_refresh_scheduler() -> asyncio.Task[None]:
    """Start the background refresh loop and return its task.

    Registered in :func:`meho_backplane.main.lifespan`. The returned
    task is cancelled on lifespan shutdown; the caller awaits the
    cancellation so the loop unwinds cleanly. Returning the task (rather
    than fire-and-forgetting) keeps a strong reference alive — an
    un-referenced task can be garbage-collected mid-flight.
    """
    return asyncio.create_task(_scheduler_loop(), name="topology-refresh-scheduler")


async def stop_topology_refresh_scheduler(task: asyncio.Task[None]) -> None:
    """Cancel the scheduler task and await its unwind.

    Swallows the expected :class:`asyncio.CancelledError`; any other
    exception surfaced during unwind propagates so a broken shutdown is
    visible rather than silently swallowed.
    """
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
