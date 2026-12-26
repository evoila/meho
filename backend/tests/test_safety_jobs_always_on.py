# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Six safety jobs always run, at fixed times in the code.

The jobs end waiting approvals and time-bounded grants on time, raise an
alarm for a silent satellite runner and for an unreported remote write, and
take back stuck agent runs and operation runs. Older releases read 16
install variables for them. An install can still set those variables: each
job starts, and every value stays as it is in the code.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane import main as main_module
from meho_backplane.agent import limits
from meho_backplane.agent import reaper as agent_run_reaper
from meho_backplane.agents import grant_expiry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentPermission, AuditLog, Tenant
from meho_backplane.gateway import deadman, unreported_mint
from meho_backplane.operations import approval_expiry, operation_run, operation_run_reaper
from meho_backplane.operations.budget_enforcement import EnforcementContext
from meho_backplane.settings import get_settings

#: Job: the module, its start function in ``main``, the variable that turned
#: it off, the variable that set how often it runs, and the fixed time.
_JOBS: dict[str, tuple[ModuleType, str, str, str, int]] = {
    "approval expiry": (
        approval_expiry,
        "start_approval_expiry_sweeper",
        "APPROVAL_EXPIRY_ENABLED",
        "APPROVAL_EXPIRY_TICK_INTERVAL_SECONDS",
        300,
    ),
    "grant expiry": (
        grant_expiry,
        "start_grant_expiry_sweeper",
        "GRANT_EXPIRY_ENABLED",
        "GRANT_EXPIRY_TICK_INTERVAL_SECONDS",
        300,
    ),
    "silent runner alarm": (
        deadman,
        "start_gateway_deadman_sweeper",
        "GATEWAY_DEADMAN_ENABLED",
        "GATEWAY_DEADMAN_TICK_INTERVAL_SECONDS",
        30,
    ),
    "unreported write alarm": (
        unreported_mint,
        "start_gateway_unreported_mint_sweeper",
        "GATEWAY_UNREPORTED_MINT_ENABLED",
        "GATEWAY_UNREPORTED_MINT_TICK_INTERVAL_SECONDS",
        60,
    ),
    "agent run reaper": (
        agent_run_reaper,
        "start_agent_run_reaper",
        "AGENT_RUN_REAPER_ENABLED",
        "AGENT_RUN_REAPER_TICK_INTERVAL_SECONDS",
        30,
    ),
    "operation run reaper": (
        operation_run_reaper,
        "start_operation_run_reaper",
        "OPERATION_RUN_REAPER_ENABLED",
        "OPERATION_RUN_REAPER_TICK_INTERVAL_SECONDS",
        30,
    ),
}
_EACH_JOB = pytest.mark.parametrize("job", sorted(_JOBS))


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _wait_forever() -> None:
    await asyncio.Event().wait()


def _record_starts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace every start function of ``main`` with an idle task; return the names started."""
    started: list[str] = []

    def spy(name: str) -> Any:
        def start() -> asyncio.Task[None]:
            started.append(name)
            return asyncio.create_task(_wait_forever(), name=name)

        return start

    for name in [name for name in vars(main_module) if name.startswith("start_")]:
        monkeypatch.setattr(main_module, name, spy(name))
    return started


async def _cancel(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@_EACH_JOB
@pytest.mark.parametrize("value", ["false", "0", "", "not a boolean"])
async def test_the_job_starts_when_its_old_switch_says_off(
    monkeypatch: pytest.MonkeyPatch, job: str, value: str
) -> None:
    _, start_name, switch, _, _ = _JOBS[job]
    monkeypatch.setenv(switch, value)
    get_settings.cache_clear()
    names = _record_starts(monkeypatch)
    tasks: list[asyncio.Task[None]] = []
    try:
        main_module._start_background_tasks(tasks)
        assert names.count(start_name) == 1
    finally:
        await _cancel(tasks)


@_EACH_JOB
@pytest.mark.parametrize("value", ["7", "0", "-1", "", "not a number"])
async def test_the_job_waits_its_fixed_time_also_after_a_failed_run(
    monkeypatch: pytest.MonkeyPatch, job: str, value: str
) -> None:
    """The old variable changes nothing, and a run that fails does not end the job."""
    module, start_name, _, tick, seconds = _JOBS[job]
    monkeypatch.setenv(tick, value)
    get_settings.cache_clear()
    waits: list[float] = []
    runs: list[int] = []

    async def sleep(delay: float) -> None:
        waits.append(delay)
        if len(waits) == 3:
            raise asyncio.CancelledError

    async def fail(**_: Any) -> None:
        runs.append(1)
        raise RuntimeError("the database is away")

    run_name = "sweep_expired_approvals" if module is approval_expiry else "_run_one_tick"
    monkeypatch.setattr(module, run_name, fail)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    task = getattr(module, start_name)()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert waits == [seconds] * 3
    assert len(runs) == 2


def test_the_run_limits_and_leases_stay_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENT_RUN_REAPER_MAX_PER_TICK",
        "AGENT_RUN_LEASE_TTL_SECONDS",
        "OPERATION_RUN_REAPER_MAX_PER_TICK",
        "OPERATION_RUN_LEASE_TTL_SECONDS",
    ):
        monkeypatch.setenv(name, "10")
    get_settings.cache_clear()
    assert agent_run_reaper.MAX_PER_TICK == operation_run_reaper.MAX_PER_TICK == 50
    assert limits.RUN_LEASE_SECONDS == operation_run.LEASE_TTL_SECONDS == 60
    context = EnforcementContext.from_settings(get_settings())
    assert context.cancel_charge_window_seconds == 60


async def test_no_background_jobs_starts_no_job(
    monkeypatch: pytest.MonkeyPatch, no_background_jobs: None
) -> None:
    names = _record_starts(monkeypatch)
    before = asyncio.all_tasks()
    tasks = await main_module._start_background_tasks_or_none()
    idle = asyncio.all_tasks() - before
    try:
        assert names == []
        assert {task.get_name() for task in idle} == {"no-background-job"}
        assert tasks.grant_expiry is None
    finally:
        await _cancel(list(idle))


async def test_two_copies_of_grant_expiry_keep_live_grants_of_both_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grant expiry takes no lock: a second run right after the first changes nothing."""
    monkeypatch.setenv("GRANT_EXPIRY_ENABLED", "false")
    get_settings.cache_clear()
    now = datetime.now(UTC)
    tenants = [uuid.uuid4(), uuid.uuid4()]
    async with get_sessionmaker()() as session:
        for number, tenant_id in enumerate(tenants):
            session.add(Tenant(id=tenant_id, slug=f"jobs-{number}", name=f"Jobs {number}"))
        await session.flush()
        for tenant_id in tenants:
            for pattern, ends in (
                ("old.*", now - timedelta(minutes=1)),
                ("live.*", now + timedelta(hours=1)),
                ("no-end.*", None),
            ):
                session.add(
                    AgentPermission(
                        tenant_id=tenant_id,
                        principal_sub="agent:one",
                        op_pattern=pattern,
                        verdict="auto-execute",
                        created_by_sub="admin",
                        expires_at=ends,
                    )
                )
        await session.commit()

    await grant_expiry._run_one_tick()
    await grant_expiry._run_one_tick()

    async with get_sessionmaker()() as session:
        left = (
            await session.execute(select(AgentPermission.tenant_id, AgentPermission.op_pattern))
        ).all()
        rows = (
            await session.execute(
                select(AuditLog.tenant_id).where(AuditLog.path == grant_expiry._GRANT_EXPIRE_PATH)
            )
        ).all()
    assert sorted(left) == sorted((t, p) for t in tenants for p in ("live.*", "no-end.*"))
    assert sorted(row[0] for row in rows) == sorted(tenants)
