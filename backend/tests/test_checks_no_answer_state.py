# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A Dashboard whose ``no_answer_state`` is ``critical``, through the real check runner.

A refused sign-in is stored as ``unknown``. On a Dashboard with the setting
``critical`` it turns the Dashboard red and sends one mail, also when the
Dashboard mails only at ``critical``. After the third refused sign-in MEHO
pauses the check: the Dashboard stays red and no recovery mail goes out.
After a resume and a good read the Dashboard turns green and the all-clear
mail goes out. A second Dashboard with the same check and the default
setting behaves as before.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from meho_backplane.checks import notify
from meho_backplane.checks.auth_park import AUTH_PARK_REASON
from meho_backplane.checks.runner import run_one_sensor_tick
from meho_backplane.checks.sensor_pause import set_sensor_status
from meho_backplane.connectors.mail.transport import MailSendResult
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import CheckDashboard, CheckDashboardSensor, Sensor, SensorStatus
from meho_backplane.settings import get_settings

from .test_sensor_runner import (
    _create_interval_sensor,
    _drain_in_flight,
    _force_due,
    _get_sensor,
    _ok_result,
)
from .test_sensor_runner import _settings_env as _runner_settings_env

_ = _runner_settings_env

_RED = "red@example.com"
_PLAIN = "plain@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_RUNNER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_AUTH_FAILURE_PARK_THRESHOLD", "3")
    monkeypatch.setenv("MAIL_RECIPIENT_ALLOWLIST", "example.com")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _refused_sign_in() -> OperationResult:
    return OperationResult(
        status="error",
        op_id="vmware.vm.list",
        error="connector_auth_failed: the login was refused",
        duration_ms=1.0,
        extras={"error_code": "connector_auth_failed"},
    )


async def _add_dashboard(
    sensor_id: uuid.UUID, email: str, no_answer_state: str | None
) -> uuid.UUID:
    row = await _get_sensor(sensor_id)
    dashboard_id = uuid.uuid4()
    extra = {} if no_answer_state is None else {"no_answer_state": no_answer_state}
    async with get_sessionmaker()() as session:
        session.add(
            CheckDashboard(
                id=dashboard_id,
                tenant_id=row.tenant_id,
                name=f"board-{dashboard_id.hex[:6]}",
                notify_email=email,
                notify_min_state="critical",
                created_by_sub="op-admin",
                **extra,
            )
        )
        await session.flush()
        session.add(CheckDashboardSensor(dashboard_id=dashboard_id, sensor_id=sensor_id))
        await session.commit()
    return dashboard_id


async def _board_state(dashboard_id: uuid.UUID) -> str | None:
    async with get_sessionmaker()() as session:
        row = await session.get(CheckDashboard, dashboard_id)
        assert row is not None
        return row.last_rollup_state


async def _tick(sensor_id: uuid.UUID) -> Sensor:
    await _force_due(sensor_id, datetime.now(UTC) - timedelta(seconds=1))
    await run_one_sensor_tick()
    await _drain_in_flight()
    await notify._await_pending_notifications()
    return await _get_sensor(sensor_id)


@pytest.mark.asyncio
async def test_a_refused_sign_in_turns_the_board_red_until_a_good_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mails: list[dict[str, Any]] = []
    pause_mails: list[list[str]] = []

    async def _send_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        mails.append({"to": list(to), "subject": subject})
        return MailSendResult(sent=True)

    async def _send_pause_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        pause_mails.append(list(to))
        return MailSendResult(sent=True)

    results: list[Callable[[], OperationResult]] = []

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        return results.pop(0)()

    monkeypatch.setattr(notify, "send_email", _send_email)
    monkeypatch.setattr("meho_backplane.checks.park_notify.send_email", _send_pause_email)
    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)
    good: Callable[[], OperationResult] = lambda: _ok_result({"count": 1})  # noqa: E731
    results.extend([good, _refused_sign_in, _refused_sign_in, _refused_sign_in, good])

    sensor_id = await _create_interval_sensor()
    red = await _add_dashboard(sensor_id, _RED, "critical")
    plain = await _add_dashboard(sensor_id, _PLAIN, None)
    boards: Callable[[], Awaitable[tuple[str | None, str | None]]] = lambda: _both(red, plain)  # noqa: E731

    assert (await _tick(sensor_id)).last_state == "ok"
    assert await boards() == ("ok", "ok")
    assert mails == []

    # A refused sign-in: stored as unknown, the board with the setting is red, one mail.
    row = await _tick(sensor_id)
    assert (row.last_state, row.status) == ("unknown", "active")
    assert await boards() == ("critical", "degraded")
    assert [m["to"] for m in mails] == [[_RED]]

    # The second refused sign-in changes nothing; the third pauses the check.
    await _tick(sensor_id)
    row = await _tick(sensor_id)
    assert (row.status, row.status_reason) == ("paused", AUTH_PARK_REASON)
    # The board with the setting stays red and sends no recovery mail. The
    # board without it leaves the paused check out, as before.
    assert await boards() == ("critical", "skip")
    assert [m["to"] for m in mails] == [[_RED]]
    assert len(pause_mails) == 2

    # Resumed and a good read: green, and the all-clear mail goes out.
    resumed = await set_sensor_status(row.tenant_id, sensor_id, SensorStatus.ACTIVE)
    assert resumed is not None
    row = await _tick(sensor_id)
    assert (row.last_state, row.status) == ("ok", "active")
    assert await boards() == ("ok", "ok")
    assert [m["to"] for m in mails] == [[_RED], [_RED]]
    assert results == []


async def _both(red: uuid.UUID, plain: uuid.UUID) -> tuple[str | None, str | None]:
    return await _board_state(red), await _board_state(plain)


async def _set_hold(sensor_id: uuid.UUID, for_seconds: int) -> None:
    async with get_sessionmaker()() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.for_seconds = for_seconds
        await session.commit()


@pytest.mark.asyncio
async def test_a_pause_inside_the_hold_time_turns_the_board_red_with_one_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a ten-minute hold, the refused sign-ins wait in the hold; the pause counts at once."""
    mails: list[list[str]] = []

    async def _send_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        mails.append(list(to))
        return MailSendResult(sent=True)

    async def _send_pause_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        return MailSendResult(sent=True)

    results = [_ok_result({"count": 1}), _refused_sign_in(), _refused_sign_in(), _refused_sign_in()]

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        return results.pop(0)

    monkeypatch.setattr(notify, "send_email", _send_email)
    monkeypatch.setattr("meho_backplane.checks.park_notify.send_email", _send_pause_email)
    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)

    sensor_id = await _create_interval_sensor()
    await _set_hold(sensor_id, 600)
    red = await _add_dashboard(sensor_id, _RED, "critical")
    plain = await _add_dashboard(sensor_id, _PLAIN, None)

    assert (await _tick(sensor_id)).last_state == "ok"
    assert await _both(red, plain) == ("ok", "ok")

    # Refused sign-ins 1 and 2 wait in the hold time: still ok, no mail.
    for _ in range(2):
        row = await _tick(sensor_id)
        assert (row.last_state, row.status) == ("unknown", "active")
        assert await _both(red, plain) == ("ok", "ok")
    assert mails == []

    # Refused sign-in 3 pauses the check. The board with the setting turns
    # red at once and sends one mail; the board without it leaves the check out.
    row = await _tick(sensor_id)
    assert (row.status, row.status_reason) == ("paused", AUTH_PARK_REASON)
    assert await _both(red, plain) == ("critical", "skip")
    assert mails == [[_RED]]
    assert results == []


async def _set_retries(sensor_id: uuid.UUID, retry_times: int) -> None:
    async with get_sessionmaker()() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.retry_times = retry_times
        await session.commit()


@pytest.mark.asyncio
async def test_resume_inside_hold_time_with_refused_sign_in_stays_red_and_sends_no_all_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming inside a ``for:`` hold sends no all-clear on another refused sign-in."""
    mails: list[list[str]] = []

    async def _send_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        mails.append(list(to))
        return MailSendResult(sent=True)

    async def _send_pause_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        return MailSendResult(sent=True)

    results = [
        _ok_result({"count": 1}),
        _refused_sign_in(),
        _refused_sign_in(),
        _refused_sign_in(),
        _refused_sign_in(),
        _ok_result({"count": 1}),
    ]

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        return results.pop(0)

    monkeypatch.setattr(notify, "send_email", _send_email)
    monkeypatch.setattr("meho_backplane.checks.park_notify.send_email", _send_pause_email)
    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)

    sensor_id = await _create_interval_sensor()
    await _set_hold(sensor_id, 600)
    red = await _add_dashboard(sensor_id, _RED, "critical")
    plain = await _add_dashboard(sensor_id, _PLAIN, None)

    assert (await _tick(sensor_id)).last_state == "ok"
    assert await _both(red, plain) == ("ok", "ok")

    for _ in range(3):
        row = await _tick(sensor_id)
    assert (row.status, row.status_reason) == ("paused", AUTH_PARK_REASON)
    state_since_at_pause = row.state_since
    assert await _both(red, plain) == ("critical", "skip")
    assert mails == [[_RED]]

    # Resume inside the 600s hold; next sign-in is refused again.
    resumed = await set_sensor_status(row.tenant_id, sensor_id, SensorStatus.ACTIVE)
    assert resumed is not None
    assert resumed.before["last_state"] == "unknown"
    assert resumed.after["last_state"] == "unknown"
    # state_since stays truthful (not pushed back into the past).
    assert (await _get_sensor(sensor_id)).state_since == state_since_at_pause
    # Next tick hits another refused sign-in: critical board stays red, plain respects the hold.
    row = await _tick(sensor_id)
    assert (row.last_state, row.status) == ("unknown", "active")
    assert await _both(red, plain) == ("critical", "ok")
    assert mails == [[_RED]]

    # Only a real good read turns the dashboard green and sends the all-clear.
    row = await _tick(sensor_id)
    assert row.last_state == "ok"
    assert await _both(red, plain) == ("ok", "ok")
    assert mails == [[_RED], [_RED]]
    assert results == []


@pytest.mark.asyncio
async def test_resume_with_three_retries_and_refused_sign_in_stays_red_and_sends_no_all_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming an auth-parked check with 3 retries sends no all-clear when sign-in fails again."""
    mails: list[list[str]] = []

    async def _send_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        mails.append(list(to))
        return MailSendResult(sent=True)

    async def _send_pause_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        return MailSendResult(sent=True)

    results = [
        _ok_result({"count": 1}),
        _refused_sign_in(),
        _refused_sign_in(),
        _refused_sign_in(),
        _refused_sign_in(),
    ]

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        return results.pop(0)

    monkeypatch.setattr(notify, "send_email", _send_email)
    monkeypatch.setattr("meho_backplane.checks.park_notify.send_email", _send_pause_email)
    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)

    sensor_id = await _create_interval_sensor()
    red = await _add_dashboard(sensor_id, _RED, "critical")

    assert (await _tick(sensor_id)).last_state == "ok"
    assert await _board_state(red) == "ok"
    await _set_retries(sensor_id, 3)

    # Three refused sign-ins leave last_state="ok" (3 <= retry_times=3) but park the sensor.
    for _ in range(3):
        row = await _tick(sensor_id)
    assert (row.status, row.status_reason) == ("paused", AUTH_PARK_REASON)
    assert row.last_state == "ok"
    assert await _board_state(red) == "critical"
    assert mails == [[_RED]]

    # Resume and hit another refused sign-in: board must stay red with no all-clear mail.
    resumed = await set_sensor_status(row.tenant_id, sensor_id, SensorStatus.ACTIVE)
    assert resumed is not None
    assert resumed.before["last_state"] == "ok"
    assert resumed.after["last_state"] == "unknown"
    assert await _board_state(red) == "critical"
    row = await _tick(sensor_id)
    assert (row.last_state, row.status) == ("unknown", "active")
    assert await _board_state(red) == "critical"
    assert mails == [[_RED]]
    assert results == []


@pytest.mark.asyncio
async def test_resuming_operator_paused_sensor_keeps_last_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual operator pause + resume leaves a healthy sensor's ``last_state`` intact."""

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        return _ok_result({"count": 1})

    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)
    sensor_id = await _create_interval_sensor()
    row = await _tick(sensor_id)
    assert row.last_state == "ok"

    paused = await set_sensor_status(row.tenant_id, sensor_id, SensorStatus.PAUSED)
    assert paused is not None
    resumed = await set_sensor_status(row.tenant_id, sensor_id, SensorStatus.ACTIVE)
    assert resumed is not None
    assert "last_state" not in resumed.after
    after = await _get_sensor(sensor_id)
    assert after.last_state == "ok"
