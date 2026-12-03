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
* **Expected refusals (#4952)** — Vault's no-token refusal or a
  missing connector logs one warning without a stack trace, counts under
  its own metric outcome, and stays quiet on repeats (also when the two
  kinds alternate); any other error, including another credential-store
  failure, still logs with the stack trace every time.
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
        (NoMatchingConnector("no connector for product"), "no_connector"),
    ],
    ids=["no_credentials", "no_connector"],
)
async def test_expected_refusal_warns_once_without_traceback(exc: Exception, outcome: str) -> None:
    _, target = await _seed_target("tenant-a", "k8s-a")
    before = _refresh_count(outcome)
    errors_before = _refresh_count("error")

    first, second = await _refresh_twice(target, exc)

    assert first.warning.call_count == 1
    assert first.exception.call_count == 0
    args, kwargs = first.warning.call_args
    assert args == ("topology_refresh_target_skipped",)
    assert "exc_info" not in kwargs
    assert kwargs["target_id"] == str(target.id)
    assert kwargs["target_name"] == "k8s-a"
    assert kwargs["product"] == "faketopo"
    assert kwargs["outcome"] == outcome
    assert kwargs["reason"]

    # The repeat is counted but writes no log line at all.
    assert second.method_calls == []
    assert _refresh_count(outcome) == before + 2
    assert _refresh_count("error") == errors_before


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
    """Only Vault's no-token refusal is expected; other store failures stay errors."""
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
    """The parent error type a connector's own guard raises for a call without a person."""
    return VaultCredentialsReadError(f"target={target_name!r} has no operator JWT")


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
async def test_connector_guard_for_secret_outside_vault_skips() -> None:
    """A connector's own no-token guard is a skip for any secret store (#7435).

    The refresh calls the GitHub connector's real guard with the scheduler's
    system operator. The target's secret is in GCP Secret Manager, so the
    skip comes from the error type, not from the store of the secret.
    """
    await _seed_target("tenant-a", "gh-a", secret_ref="gsm:proj/secret#token")
    skipped_before = _refresh_count("skipped_no_credentials")
    errors_before = _refresh_count("error")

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

    assert log.exception.call_count == 0
    assert log.warning.call_count == 1
    args, kwargs = log.warning.call_args
    assert args == ("topology_refresh_target_skipped",)
    assert kwargs["target_name"] == "gh-a"
    assert kwargs["outcome"] == "skipped_no_credentials"
    assert _refresh_count("skipped_no_credentials") == skipped_before + 1
    assert _refresh_count("error") == errors_before


@pytest.mark.asyncio
async def test_alternating_refusals_warn_once_per_kind() -> None:
    """Each refusal kind warns once per target, even when the kinds alternate."""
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

    assert [log.warning.call_count for log in logs] == [1, 1, 0, 0]
    assert all(log.exception.call_count == 0 for log in logs)
    assert logs[0].warning.call_args.kwargs["outcome"] == "skipped_no_credentials"
    assert logs[1].warning.call_args.kwargs["outcome"] == "no_connector"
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
async def test_loop_sleeps_configured_interval(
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

    assert sleeps == [1234]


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
    monkeypatch.setenv("TOPOLOGY_REFRESH_INTERVAL_SECONDS", "5")
    get_settings.cache_clear()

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
