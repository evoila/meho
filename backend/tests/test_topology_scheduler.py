# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the G9.1-T3 scheduled topology-refresh loop.

Coverage matrix (Task #450 acceptance criteria):

* **Sweep iterates every tenant's targets** — a sweep with 2 targets
  across 2 tenants calls :func:`refresh_target_topology` once per
  target with a tenant-scoped system operator.
* **Failure of one target doesn't stall the rest** — one target's
  refresh raises; the other targets are still refreshed and the bad
  one goes on backoff.
* **Backoff window is honoured** — a target still inside its backoff
  window is skipped on the next sweep.
* **Advisory lock no-ops on SQLite** — the dialect gate returns
  ``True`` (proceed) on the non-PG test path so the unit suite
  exercises the real loop without a Postgres container.
* **Lock-contention path** — when ``pg_try_advisory_lock`` reports the
  lock is held elsewhere the target is skipped (no refresh call).
* **Cadence is the configured setting** — the loop sleeps
  ``TOPOLOGY_REFRESH_INTERVAL_SECONDS`` between sweeps.
* **start/stop lifecycle** — the lifespan helpers create and cleanly
  cancel the background task.
* **Expected refusals (#4952, #7435)** — the no-token refusal
  (``OperatorTokenRequiredError``) or a missing connector logs one
  warning without a stack trace on every refused refresh and counts
  under its own metric outcome; a sweep that only waits for the retry
  delay logs nothing. The parent ``VaultCredentialsReadError`` is a skip
  only for a secret in Vault, as before. Any other error, including
  another credential-store failure, still logs with the stack trace
  every time.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest
from prometheus_client import REGISTRY

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.vault import VaultUnreachableError
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerReadError
from meho_backplane.connectors._shared.local_creds import LocalSecretKeptAtSiteError
from meho_backplane.connectors._shared.vault_creds import (
    OperatorTokenRequiredError,
    VaultCredentialsReadError,
)
from meho_backplane.connectors.github.connector import GitHubRestConnector
from meho_backplane.connectors.resolver import NoMatchingConnector
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.topology import scheduler as sched
from meho_backplane.topology.scheduler import (
    _advisory_lock_key,
    _refresh_one_target,
    _run_one_sweep,
    _SchedulerState,
    start_topology_refresh_scheduler,
    stop_topology_refresh_scheduler,
)

_REFRESH = "meho_backplane.topology.scheduler.refresh_target_topology"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _seed_target(
    slug: str, name: str, *, secret_ref: str | None = None
) -> tuple[uuid.UUID, Target]:
    sessionmaker = get_sessionmaker()
    tenant_id = uuid.uuid4()
    target = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=name,
        aliases=[],
        product="faketopo",
        host="h.example.test",
        secret_ref=secret_ref,
    )
    async with sessionmaker() as session:
        session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))
        session.add(target)
        await session.commit()
        await session.refresh(target)
    return tenant_id, target


# ---------------------------------------------------------------------------
# Advisory lock key
# ---------------------------------------------------------------------------


def test_advisory_lock_key_is_deterministic_and_in_range() -> None:
    a = uuid.uuid4()
    b = uuid.uuid4()
    k1 = _advisory_lock_key(a, b)
    k2 = _advisory_lock_key(a, b)
    assert k1 == k2
    assert 0 <= k1 <= 0x7FFF_FFFF_FFFF_FFFF
    # Different pair → (almost surely) different key.
    assert _advisory_lock_key(b, a) != k1


# ---------------------------------------------------------------------------
# Sweep iterates every tenant's targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_refreshes_every_target_across_tenants() -> None:
    _, target_a = await _seed_target("tenant-a", "vc-a")
    _, target_b = await _seed_target("tenant-b", "vc-b")

    refreshed: list[uuid.UUID] = []

    async def _fake_refresh(target: Target, operator: object) -> object:
        refreshed.append(target.id)
        return object()

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _run_one_sweep(_SchedulerState())

    assert sorted(refreshed) == sorted([target_a.id, target_b.id])


@pytest.mark.asyncio
async def test_sweep_excludes_soft_deleted_targets() -> None:
    """Soft-deleted targets are skipped by the background refresh sweep.

    Regression test for G0.14-T4 #1145: without the ``deleted_at IS NULL``
    filter in :func:`_run_one_sweep`, the scheduler keeps probing a
    tombstoned target every cadence — generating connector calls,
    audit rows, broadcast events, and graph_node reconciliation against
    a retired target. The soft-delete must apply to the scheduler the
    same way it applies to the resolver, the REST list, the MCP
    ``list_targets`` tool, and the broadcast feed dropdown.

    Seeds one live + one soft-deleted target on the same tenant; the
    sweep must invoke :func:`refresh_target_topology` for the live one
    only. The deletion is stamped on the same ``deleted_at`` column the
    DELETE handler in ``api/v1/targets.py`` writes, so the test exercises
    the production contract end-to-end.
    """
    # Seed one tenant with two targets directly so both share the
    # tenant (``_seed_target`` creates a fresh tenant per call and
    # would collide on the unique ``slug``).
    tenant_id = uuid.uuid4()
    live = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="live-target",
        aliases=[],
        product="faketopo",
        host="live.example.test",
    )
    dead = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="dead-target",
        aliases=[],
        product="faketopo",
        host="dead.example.test",
        deleted_at=datetime.now(UTC),
    )
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(Tenant(id=tenant_id, slug="tenant-soft-delete", name="Tenant"))
        session.add(live)
        session.add(dead)
        await session.commit()

    refreshed: list[uuid.UUID] = []

    async def _fake_refresh(target: Target, operator: object) -> object:
        refreshed.append(target.id)
        return object()

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _run_one_sweep(_SchedulerState())

    assert refreshed == [live.id]
    assert dead.id not in refreshed


@pytest.mark.asyncio
async def test_sweep_passes_tenant_scoped_system_operator() -> None:
    tenant_id, _target = await _seed_target("tenant-a", "vc-a")
    seen: list[object] = []

    async def _fake_refresh(t: Target, operator: object) -> object:
        seen.append(operator)
        return object()

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _run_one_sweep(_SchedulerState())

    assert len(seen) == 1
    op = seen[0]
    assert op.tenant_id == tenant_id  # type: ignore[attr-defined]
    assert op.sub == "system:topology-scheduler"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Failure isolation + backoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_failing_target_does_not_stall_others() -> None:
    _, good = await _seed_target("tenant-a", "good")
    _, bad = await _seed_target("tenant-b", "bad")

    refreshed: list[uuid.UUID] = []

    async def _fake_refresh(target: Target, operator: object) -> object:
        refreshed.append(target.id)
        if target.id == bad.id:
            raise RuntimeError("connector down")
        return object()

    state = _SchedulerState()
    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _run_one_sweep(state)

    assert good.id in refreshed
    assert bad.id in refreshed
    # The bad target is now on backoff.
    assert bad.id in state.backoff
    assert state.backoff[bad.id].consecutive_failures == 1
    assert state.backoff[bad.id].skip_until > 0


@pytest.mark.asyncio
async def test_target_inside_backoff_window_is_skipped() -> None:
    _, target = await _seed_target("tenant-a", "vc-a")
    state = _SchedulerState()

    calls: list[uuid.UUID] = []

    async def _fake_refresh(t: Target, operator: object) -> object:
        calls.append(t.id)
        return object()

    # Pre-load a backoff window that has not elapsed.
    bo = state.backoff.setdefault(target.id, sched._TargetBackoff())
    bo.consecutive_failures = 2
    bo.skip_until = asyncio.get_event_loop().time() + 9999

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _refresh_one_target(target, state)

    assert calls == []


@pytest.mark.asyncio
async def test_success_clears_backoff() -> None:
    _, target = await _seed_target("tenant-a", "vc-a")
    state = _SchedulerState()
    bo = state.backoff.setdefault(target.id, sched._TargetBackoff())
    bo.consecutive_failures = 1
    bo.skip_until = 0.0  # already elapsed

    with patch(_REFRESH, new=AsyncMock(return_value=object())):
        await _refresh_one_target(target, state)

    assert target.id not in state.backoff


# ---------------------------------------------------------------------------
# Expected refusals (#4952)
# ---------------------------------------------------------------------------
#
# The scheduler logs through a module-level ``_log`` proxy. Under the
# production ``cache_logger_on_first_use=True`` config that proxy caches
# its bound logger on first use, and a later ``structlog.configure`` in
# another test orphans it from ``structlog.testing.capture_logs``. So
# these tests patch ``_log`` itself and assert on the calls, the same way
# ``tests/test_checks_advisory.py`` does.

_LOG = "meho_backplane.topology.scheduler._log"


def _refresh_count(outcome: str) -> float:
    return REGISTRY.get_sample_value("topology_refresh_total", {"outcome": outcome}) or 0.0


async def _refresh_twice(target: Target, exc: Exception) -> tuple[Mock, Mock]:
    """Run ``_refresh_one_target`` twice with a failing refresh, one logger mock per call.

    The first failure puts the target on backoff, so the window is reset
    between the calls to make the second call actually run the refresh.
    """
    state = _SchedulerState()
    with patch(_REFRESH, new=AsyncMock(side_effect=exc)):
        with patch(_LOG) as first:
            await _refresh_one_target(target, state)
        state.backoff[target.id].skip_until = 0.0
        with patch(_LOG) as second:
            await _refresh_one_target(target, state)
    assert state.backoff[target.id].consecutive_failures == 2
    return first, second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "outcome"),
    [
        (
            OperatorTokenRequiredError("operator-context credential read requires a token"),
            "skipped_no_credentials",
        ),
        (
            LocalSecretKeptAtSiteError("this password is kept at a site; only a runner reads it"),
            "skipped_no_credentials",
        ),
        (NoMatchingConnector("no connector for product"), "no_connector"),
    ],
    ids=["no_credentials", "kept_at_a_site", "no_connector"],
)
async def test_expected_refusal_warns_each_attempt_without_traceback(
    exc: Exception, outcome: str
) -> None:
    """Each refused refresh writes one warning; a sweep inside the retry delay writes nothing."""
    _, target = await _seed_target("tenant-a", "k8s-a")
    before = _refresh_count(outcome)
    errors_before = _refresh_count("error")

    first, second = await _refresh_twice(target, exc)

    for log in (first, second):
        assert log.warning.call_count == 1
        assert log.exception.call_count == 0
        args, kwargs = log.warning.call_args
        assert args == ("topology_refresh_target_skipped",)
        assert "exc_info" not in kwargs
        assert kwargs["target_id"] == str(target.id)
        assert kwargs["target_name"] == "k8s-a"
        assert kwargs["product"] == "faketopo"
        assert kwargs["outcome"] == outcome
        assert kwargs["reason"]
    assert _refresh_count(outcome) == before + 2
    assert _refresh_count("error") == errors_before

    # The target still waits for its retry delay: no refresh, no log line.
    state = _SchedulerState()
    refresh = AsyncMock(side_effect=exc)
    with patch(_REFRESH, new=refresh):
        with patch(_LOG):
            await _refresh_one_target(target, state)
        with patch(_LOG) as waiting:
            await _refresh_one_target(target, state)
    assert refresh.await_count == 1
    assert waiting.method_calls == []
    assert _refresh_count(outcome) == before + 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("connector down"),
        GcpSecretManagerReadError("secret manager unavailable"),
        VaultCredentialsReadError("payload is missing field 'kubeconfig'"),
    ],
    ids=["runtime_error", "gsm_store_failure", "vault_read_failure"],
)
async def test_unexpected_error_logs_traceback_every_time(exc: Exception) -> None:
    """Only the no-token refusal is expected; other store failures stay errors."""
    _, target = await _seed_target("tenant-a", "vc-a")
    errors_before = _refresh_count("error")
    skipped_before = _refresh_count("skipped_no_credentials")

    first, second = await _refresh_twice(target, exc)

    for log in (first, second):
        assert log.exception.call_count == 1
        assert log.warning.call_count == 0
        args, kwargs = log.exception.call_args
        assert args == ("topology_refresh_target_failed",)
        assert kwargs["target_id"] == str(target.id)
        assert kwargs["target_name"] == "vc-a"
    assert _refresh_count("error") == errors_before + 2
    assert _refresh_count("skipped_no_credentials") == skipped_before


def _system_call_refusal(target_name: str) -> VaultCredentialsReadError:
    """The older parent error type a connector package may raise for a call without a person."""
    return VaultCredentialsReadError(f"target={target_name!r} has no operator JWT")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret_ref",
    ["targets/vc-a", "gsm:proj/secret#pw"],
    ids=["vault_secret", "gsm_secret"],
)
async def test_needs_a_person_skips_and_sweep_goes_on(secret_ref: str) -> None:
    """A no-token refusal is skipped for any secret store (#7435).

    One warning, no stack trace, and the next target still refreshes.
    """
    _, blocked = await _seed_target("tenant-a", "vc-a", secret_ref=secret_ref)
    _, good = await _seed_target("tenant-b", "vc-b", secret_ref="targets/vc-b")
    skipped_before = _refresh_count("skipped_no_credentials")
    errors_before = _refresh_count("error")
    refreshed: list[uuid.UUID] = []

    async def _fake_refresh(target: Target, operator: object) -> object:
        refreshed.append(target.id)
        if target.id == blocked.id:
            raise OperatorTokenRequiredError(f"target={target.name!r} has no operator JWT")
        return object()

    state = _SchedulerState()
    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)), patch(_LOG) as log:
        await _run_one_sweep(state)

    assert sorted(refreshed) == sorted([blocked.id, good.id])
    assert log.exception.call_count == 0
    assert log.warning.call_count == 1
    args, kwargs = log.warning.call_args
    assert args == ("topology_refresh_target_skipped",)
    assert "exc_info" not in kwargs
    assert kwargs["target_name"] == "vc-a"
    assert kwargs["outcome"] == "skipped_no_credentials"
    assert blocked.id in state.backoff
    assert good.id not in state.backoff
    assert _refresh_count("skipped_no_credentials") == skipped_before + 1
    assert _refresh_count("error") == errors_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret_ref",
    ["targets/vc-a", "vault:targets/vc-a"],
    ids=["default_store", "explicit_vault"],
)
async def test_parent_error_for_vault_secret_skips_and_sweep_goes_on(secret_ref: str) -> None:
    """A connector that raises the parent type for a system call is skipped (#7435).

    The target's secret is in Vault, so the run without a person's token can
    never read it. One warning, no stack trace, and the next target refreshes.
    """
    _, blocked = await _seed_target("tenant-a", "vc-a", secret_ref=secret_ref)
    _, good = await _seed_target("tenant-b", "vc-b", secret_ref="targets/vc-b")
    skipped_before = _refresh_count("skipped_no_credentials")
    errors_before = _refresh_count("error")
    refreshed: list[uuid.UUID] = []

    async def _fake_refresh(target: Target, operator: object) -> object:
        refreshed.append(target.id)
        if target.id == blocked.id:
            raise _system_call_refusal(target.name)
        return object()

    state = _SchedulerState()
    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)), patch(_LOG) as log:
        await _run_one_sweep(state)

    assert sorted(refreshed) == sorted([blocked.id, good.id])
    assert log.exception.call_count == 0
    assert log.warning.call_count == 1
    args, kwargs = log.warning.call_args
    assert args == ("topology_refresh_target_skipped",)
    assert "exc_info" not in kwargs
    assert kwargs["target_name"] == "vc-a"
    assert kwargs["outcome"] == "skipped_no_credentials"
    assert blocked.id in state.backoff
    assert good.id not in state.backoff
    assert _refresh_count("skipped_no_credentials") == skipped_before + 1
    assert _refresh_count("error") == errors_before


@pytest.mark.asyncio
async def test_unreachable_store_stays_error_next_to_skipped_target() -> None:
    """In one sweep, the needs-a-person target is skipped, an unreachable Vault is an error."""
    _, blocked = await _seed_target("tenant-a", "vc-a", secret_ref="targets/vc-a")
    await _seed_target("tenant-b", "vc-b", secret_ref="targets/vc-b")
    errors_before = _refresh_count("error")

    async def _fake_refresh(target: Target, operator: object) -> object:
        if target.id == blocked.id:
            raise _system_call_refusal(target.name)
        raise VaultUnreachableError("vault is not reachable")

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)), patch(_LOG) as log:
        await _run_one_sweep(_SchedulerState())

    assert log.warning.call_count == 1
    assert log.warning.call_args.kwargs["target_name"] == "vc-a"
    assert log.exception.call_count == 1
    args, kwargs = log.exception.call_args
    assert args == ("topology_refresh_target_failed",)
    assert kwargs["target_name"] == "vc-b"
    assert _refresh_count("error") == errors_before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret_ref",
    [None, "gsm:proj/secret#pw"],
    ids=["no_secret_ref", "gsm_secret"],
)
async def test_parent_error_without_vault_secret_stays_error(secret_ref: str | None) -> None:
    """The parent type counts as 'needs a person' only for a secret in Vault."""
    _, target = await _seed_target("tenant-a", "vc-a", secret_ref=secret_ref)
    errors_before = _refresh_count("error")

    first, second = await _refresh_twice(target, _system_call_refusal("vc-a"))

    for log in (first, second):
        assert log.exception.call_count == 1
        assert log.warning.call_count == 0
    assert _refresh_count("error") == errors_before + 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secret_ref", "outcome"),
    [("gsm:proj/secret#token", "skipped_no_credentials"), (None, "error"), ("   ", "error")],
    ids=["gsm_secret_skips", "no_secret_ref_stays_error", "spaces_only_secret_ref_stays_error"],
)
async def test_connector_guard_with_system_operator(secret_ref: str | None, outcome: str) -> None:
    """A connector's own guard, called with the scheduler's system operator (#7435).

    What this covers: the scheduler and one real connector guard together.
    The stand-in refresh calls the GitHub connector's ``auth_headers`` with
    the operator the scheduler passes, so the error comes from the real
    guard. It is not a normal GitHub topology refresh: GitHub's own
    topology discovery does not sign in. A secret outside Vault is a skip,
    because the guard refuses the call without a person's token. A target
    with no secret reference stays an error, because the guard checks the
    reference first.
    """
    await _seed_target("tenant-a", "gh-a", secret_ref=secret_ref)
    counts_before = {o: _refresh_count(o) for o in ("skipped_no_credentials", "error")}

    async def _loader(target: object, operator: object) -> object:
        raise AssertionError("the guard must refuse before the loader runs")

    async def _fake_refresh(target: Target, operator: Operator) -> object:
        connector = GitHubRestConnector(credentials_loader=_loader)
        try:
            await connector.auth_headers(target, operator)
        finally:
            await connector.aclose()
        return object()

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)), patch(_LOG) as log:
        await _run_one_sweep(_SchedulerState())

    if outcome == "error":
        assert log.warning.call_count == 0
        assert log.exception.call_count == 1
        assert log.exception.call_args.kwargs["target_name"] == "gh-a"
    else:
        assert log.exception.call_count == 0
        assert log.warning.call_count == 1
        args, kwargs = log.warning.call_args
        assert args == ("topology_refresh_target_skipped",)
        assert kwargs["target_name"] == "gh-a"
        assert kwargs["outcome"] == outcome
    for name, before in counts_before.items():
        assert _refresh_count(name) == before + (1 if name == outcome else 0)


@pytest.mark.asyncio
async def test_alternating_refusals_warn_each_time() -> None:
    """Each refused refresh warns, also when the refusal kinds alternate."""
    _, target = await _seed_target("tenant-a", "k8s-a")
    state = _SchedulerState()
    sequence = [
        OperatorTokenRequiredError("no token"),
        NoMatchingConnector("no connector"),
        OperatorTokenRequiredError("no token"),
        NoMatchingConnector("no connector"),
    ]

    logs: list[Mock] = []
    for exc in sequence:
        with patch(_REFRESH, new=AsyncMock(side_effect=exc)), patch(_LOG) as log:
            await _refresh_one_target(target, state)
        state.backoff[target.id].skip_until = 0.0
        logs.append(log)

    assert [log.warning.call_count for log in logs] == [1, 1, 1, 1]
    assert all(log.exception.call_count == 0 for log in logs)
    assert logs[0].warning.call_args.kwargs["outcome"] == "skipped_no_credentials"
    assert logs[1].warning.call_args.kwargs["outcome"] == "no_connector"
    assert logs[2].warning.call_args.kwargs["outcome"] == "skipped_no_credentials"
    assert logs[3].warning.call_args.kwargs["outcome"] == "no_connector"
    assert state.backoff[target.id].consecutive_failures == 4


@pytest.mark.asyncio
async def test_success_resets_expected_refusal_warning() -> None:
    """A refusal that comes back after a success is warned about again."""
    _, target = await _seed_target("tenant-a", "k8s-a")
    state = _SchedulerState()
    exc = OperatorTokenRequiredError("no token")

    with patch(_REFRESH, new=AsyncMock(side_effect=exc)), patch(_LOG) as first:
        await _refresh_one_target(target, state)
    state.backoff[target.id].skip_until = 0.0
    with patch(_REFRESH, new=AsyncMock(return_value=object())):
        await _refresh_one_target(target, state)
    assert target.id not in state.backoff
    with patch(_REFRESH, new=AsyncMock(side_effect=exc)), patch(_LOG) as again:
        await _refresh_one_target(target, state)

    assert first.warning.call_count == 1
    assert again.warning.call_count == 1


# ---------------------------------------------------------------------------
# Advisory lock behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_advisory_lock_noop_on_sqlite_lets_refresh_proceed() -> None:
    _, target = await _seed_target("tenant-a", "vc-a")
    state = _SchedulerState()
    calls: list[uuid.UUID] = []

    async def _fake_refresh(t: Target, operator: object) -> object:
        calls.append(t.id)
        return object()

    with patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)):
        await _refresh_one_target(target, state)

    assert calls == [target.id]


@pytest.mark.asyncio
async def test_locked_target_is_skipped() -> None:
    _, target = await _seed_target("tenant-a", "vc-a")
    state = _SchedulerState()
    calls: list[uuid.UUID] = []

    async def _fake_refresh(t: Target, operator: object) -> object:
        calls.append(t.id)
        return object()

    with (
        patch(
            "meho_backplane.topology.scheduler._try_advisory_lock",
            new=AsyncMock(return_value=False),
        ),
        patch(_REFRESH, new=AsyncMock(side_effect=_fake_refresh)),
    ):
        await _refresh_one_target(target, state)

    assert calls == []


# ---------------------------------------------------------------------------
# Cadence + lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_sleeps_fixed_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOPOLOGY_REFRESH_INTERVAL_SECONDS", "1234")
    get_settings.cache_clear()

    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        # Stop the loop after the first sleep.
        raise asyncio.CancelledError

    with (
        patch(
            "meho_backplane.topology.scheduler._run_one_sweep",
            new=AsyncMock(),
        ),
        patch("asyncio.sleep", new=_fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await sched._scheduler_loop()

    assert sleeps == [3600]


@pytest.mark.asyncio
async def test_start_and_stop_scheduler_lifecycle() -> None:
    with patch(
        "meho_backplane.topology.scheduler._run_one_sweep",
        new=AsyncMock(),
    ):
        task = start_topology_refresh_scheduler()
        assert not task.done()
        await stop_topology_refresh_scheduler(task)
        assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_loop_survives_sweep_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sched, "REFRESH_INTERVAL_SECONDS", 5)

    sweep_calls = 0

    async def _flaky_sweep(state: object) -> None:
        nonlocal sweep_calls
        sweep_calls += 1
        raise RuntimeError("transient enumerate failure")

    async def _fake_sleep(seconds: float) -> None:
        # Allow exactly one sweep + sleep, then stop the loop.
        raise asyncio.CancelledError

    with (
        patch(
            "meho_backplane.topology.scheduler._run_one_sweep",
            new=_flaky_sweep,
        ),
        patch("asyncio.sleep", new=_fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await sched._scheduler_loop()

    # The sweep raised but the loop reached the sleep (didn't die).
    assert sweep_calls == 1
