# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Eight checks and hint values are fixed, and an old variable changes none of them.

Until v0.53.0 an install variable could set each one. These tests set the old
variables to a value that used to change or break the behaviour, or that is no
number at all, and check that MEHO works as with none of them set.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from meho_backplane.broadcast import get_broadcast_client, reset_broadcast_client_for_testing
from meho_backplane.broadcast.reflex import REFLEX_ADVISORY_EXTRAS_KEY, build_reflex_advisory
from meho_backplane.broadcast.target_advisory import (
    ADVISORY_EXTRAS_KEY,
    build_target_activity_advisory,
)
from meho_backplane.checks import investigate, watchdog
from meho_backplane.checks.advisory import CHECKS_ADVISORY_EXTRAS_KEY, build_checks_alert_advisory
from meho_backplane.checks.auth_park import AUTH_PARK_REASON, count_auth_outcome
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentRunStatus
from meho_backplane.gateway.deadman import _run_one_tick
from meho_backplane.removed_variables import REMOVED_VARIABLES
from meho_backplane.settings import get_settings
from tests import test_checks_advisory as checks_hint
from tests import test_gateway_deadman as deadman
from tests import test_reflex_advisory as reflex_hint
from tests.broadcast_admission_helpers import seed_announcement
from tests.test_sensor_runner import _create_interval_sensor, _get_sensor

#: Each old variable and the fixed value that took its place.
_FIXED = {
    "CHECKS_INVESTIGATION_POLL_TIMEOUT_SECONDS": 600,
    "GATEWAY_RUNNER_STALE_AFTER_MULTIPLIER": 3,
    "SENSOR_AUTH_FAILURE_PARK_THRESHOLD": 3,
    "SENSOR_RUNNER_STALL_AFTER_TICKS": 6,
    "CHECKS_ALERT_ADVISORY_WINDOW_MINUTES": 30,
    "DISPATCH_ACTIVITY_ADVISORY_WINDOW_MINUTES": 30,
    "REFLEX_ADVISORY_WINDOW_MINUTES": 30,
    "APPROVAL_OUTCOME_UNKNOWN_AFTER_MINUTES": 15,
}

_REQUIRED = {
    "KEYCLOAK_ISSUER_URL": "https://keycloak.test/realms/meho",
    "KEYCLOAK_AUDIENCE": "meho-backplane",
    "VAULT_ADDR": "https://vault.test",
    "BROADCAST_REDIS_URL": "redis://broadcast.test:6379",
}

_PRINT_THE_VALUES = """
from meho_backplane.broadcast import reflex, target_advisory
from meho_backplane.checks import advisory, auth_park, investigate, watchdog
from meho_backplane.gateway import deadman
from meho_backplane.operations import approval_outcome_check
from meho_backplane.settings import get_settings

get_settings()
print(
    investigate.POLL_TIMEOUT_SECONDS, deadman.STALE_AFTER_SECONDS // 30,
    auth_park.AUTH_FAILURE_LIMIT, watchdog.STALL_AFTER_TICKS, advisory.WINDOW_MINUTES,
    target_advisory.WINDOW_MINUTES, reflex.WINDOW_MINUTES,
    approval_outcome_check.OUTCOME_UNKNOWN_AFTER_MINUTES,
)
"""

_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000beef")


@pytest.fixture(autouse=True, params=["0", "1", "1000", "", "not a number"])
def _old_value(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every old variable is set to one value that used to change or break something."""
    for name, value in {**_REQUIRED, **dict.fromkeys(_FIXED, request.param)}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()
    yield
    reset_broadcast_client_for_testing()
    get_settings.cache_clear()


@pytest.mark.parametrize("_old_value", ["1", "not a number"], indirect=True)
def test_a_fresh_start_with_old_values_has_the_fixed_values() -> None:
    run = subprocess.run(
        [sys.executable, "-c", _PRINT_THE_VALUES],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    printed = [int(word) for word in run.stdout.splitlines()[-1].split()]
    assert printed == list(_FIXED.values())


@pytest.mark.parametrize("_old_value", ["1"], indirect=True)
@pytest.mark.parametrize("name", list(_FIXED))
def test_the_start_warning_names_the_fixed_value(name: str) -> None:
    assert str(_FIXED[name]) in REMOVED_VARIABLES[name]


async def test_a_sensor_pauses_at_the_third_refused_login_and_no_other_tenant_does() -> None:
    mine = await _create_interval_sensor()
    other = await _create_interval_sensor(tenant_id=_OTHER_TENANT)
    paused = []
    for _ in range(3):
        async with get_sessionmaker()() as session, session.begin():
            paused.append(
                await count_auth_outcome(session, mine, auth_failed=True, dispatch_ok=False)
            )
    assert paused == [False, False, True]
    row = await _get_sensor(mine)
    assert (row.status, row.status_reason) == ("paused", AUTH_PARK_REASON)
    untouched = await _get_sensor(other)
    assert (untouched.status, untouched.auth_failure_count) == ("active", 0)


async def test_a_runner_is_silent_after_90_seconds_and_not_before() -> None:
    late, fresh = uuid.uuid4(), uuid.uuid4()
    # Both tenants have a runner of the same name; only the late one is flagged.
    for tenant, age in ((late, 100), (fresh, 80)):
        await deadman._seed_runner(
            tenant_id=tenant,
            runner_id=uuid.uuid4(),
            name="site-a",
            last_seen_age_seconds=age,
            tenant_slug=f"t-{tenant.hex[:8]}",
        )
    await _run_one_tick()
    assert await deadman._stale_at(late, "site-a") is not None
    assert await deadman._stale_at(fresh, "site-a") is None


def test_the_checks_runner_is_stuck_after_60_seconds() -> None:
    assert watchdog.sensor_runner_liveness().stall_threshold_seconds == 60.0


async def test_the_wait_for_an_investigation_ends_after_600_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=0.0)

    async def _sleep(seconds: float) -> None:
        clock.now += seconds

    async def _still_running(*_args: object) -> SimpleNamespace:
        return SimpleNamespace(status=AgentRunStatus.RUNNING)

    monkeypatch.setattr(investigate, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(investigate, "asyncio", SimpleNamespace(sleep=_sleep))
    monkeypatch.setattr(
        investigate, "get_agent_invoker", lambda: SimpleNamespace(poll=_still_running)
    )
    assert await investigate._poll_to_terminal(checks_hint._operator(), uuid.uuid4()) is None
    assert clock.now == 600.0


async def test_the_alarm_hint_shows_once_in_30_minutes_and_only_in_its_tenant() -> None:
    await checks_hint._seed_dashboard()
    store = checks_hint._FakeNxStore()
    with checks_hint._patch_nx(store):
        first = await build_checks_alert_advisory(checks_hint._operator())
        again = await build_checks_alert_advisory(checks_hint._operator())
        other = await build_checks_alert_advisory(checks_hint._operator(tenant_id=_OTHER_TENANT))
    assert len(first[CHECKS_ADVISORY_EXTRAS_KEY]) == 1
    assert (again, other) == ({}, {})
    assert set(store.ex_values) == {30 * 60}


async def test_the_activity_hint_covers_30_minutes_and_only_its_tenant() -> None:
    now = datetime.now(UTC)
    for sub, minutes_ago in (("recent", 29), ("old", 31)):
        await seed_announcement(
            checks_hint._TENANT,
            principal_sub=sub,
            activity="a change",
            target="cluster-x",
            ttl_minutes=60,
            ts=now - timedelta(minutes=minutes_ago),
        )

    async def _seen_by(tenant_id: uuid.UUID) -> list[str]:
        hint = await build_target_activity_advisory(
            checks_hint._operator(tenant_id=tenant_id), op_class="write", target_name="cluster-x"
        )
        return [entry["principal_sub"] for entry in hint.get(ADVISORY_EXTRAS_KEY, [])]

    assert await _seen_by(checks_hint._TENANT) == ["recent"]
    assert await _seen_by(_OTHER_TENANT) == []


async def test_the_repeat_hint_shows_once_in_30_minutes() -> None:
    store = reflex_hint._FakeSetStore()
    session_id = uuid.uuid4()
    with reflex_hint._patch_set(store), reflex_hint._bound_session(session_id):
        hints = [
            await build_reflex_advisory(reflex_hint._operator(), op_class="read", target_name=None)
            for _ in range(2)
        ]
    assert REFLEX_ADVISORY_EXTRAS_KEY in hints[0]
    assert hints[1] == {}
    assert set(store.ex_values) == {30 * 60}


async def test_a_hint_that_cannot_be_looked_up_never_fails_the_call() -> None:
    await checks_hint._seed_dashboard()
    broken = OSError("the store is down")
    with patch.object(get_broadcast_client(), "pipeline", side_effect=broken):
        assert await build_checks_alert_advisory(checks_hint._operator()) == {}
