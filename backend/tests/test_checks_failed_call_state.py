# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a failed call of a Sensor counts as (``failed_call_state``).

What these tests check:

* A failed call (refused sign-in, connector error, timeout, raised error)
  of a Sensor with ``failed_call_state=critical`` stores ``critical``, keeps
  the reason, turns its Dashboard red and sends one mail at ``critical``.
* ``degraded`` stores ``degraded``.
* Without the setting a failed call stores ``unknown``, as before: the
  Dashboard is ``degraded`` and no mail goes out at ``critical``.
* The Sensor's severity still limits the Dashboard state.
* A result that is ``unknown`` for another reason stays ``unknown``. So
  does MEHO's own refusal before it calls the target (its rate limit, a
  policy denial).
* A call that waits for a person did not reach the target: it does not
  clear the count of refused sign-ins.
* Refused sign-ins are still counted and still pause the Sensor, also when
  they are stored as ``critical``.
* A satellite runner's failed call gets the same state; a refused run does
  not.
* The setting is taken at create and at edit; other values are refused.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from meho_backplane.checks import investigate as inv
from meho_backplane.checks import notify
from meho_backplane.checks.assertions import AssertionOutcome, CheckState
from meho_backplane.checks.auth_park import AUTH_PARK_REASON
from meho_backplane.checks.failed_call import apply_failed_call_state
from meho_backplane.checks.runner import _dispatch_was_ok, run_one_sensor_tick
from meho_backplane.checks.schemas import SensorCreate
from meho_backplane.checks.sensor_edit import SensorUpdate
from meho_backplane.connectors.mail.transport import MailSendResult
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import CheckDashboard, CheckDashboardSensor, Sensor
from meho_backplane.gateway.runner_checks import _outcome_for
from meho_backplane.main import app
from meho_backplane.operations._errors import result_rate_limited
from meho_backplane.runner.wire import RunnerResult
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._vault_fakes import install_fake_vault
from .test_checks_edit import _headers, _seed_sensor, _setup
from .test_checks_edit import _settings_env as _edit_settings_env
from .test_checks_notify import _FakeSuppressionStore
from .test_sensor_runner import (
    _create_interval_sensor,
    _drain_in_flight,
    _force_due,
    _get_sensor,
    _ok_result,
)
from .test_sensor_runner import _settings_env as _runner_settings_env

_ = (_edit_settings_env, _runner_settings_env)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_RUNNER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_AUTH_FAILURE_PARK_THRESHOLD", "3")
    monkeypatch.setenv("MAIL_RECIPIENT_ALLOWLIST", "example.com")
    monkeypatch.setattr(notify, "get_broadcast_client", _FakeSuppressionStore)
    get_settings.cache_clear()
    yield
    notify._NOTIFICATIONS.clear()
    inv._INVESTIGATIONS.clear()
    get_settings.cache_clear()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The subjects of the Dashboard mails, in order."""
    subjects: list[str] = []

    async def _send_email(*, to: list[str], subject: str, body: str) -> MailSendResult:
        subjects.append(subject)
        return MailSendResult(sent=True)

    monkeypatch.setattr(notify, "send_email", _send_email)
    return subjects


def _auth_failed() -> OperationResult:
    return OperationResult(
        status="error",
        op_id="vmware.vm.list",
        error="connector_auth_failed: the login was refused",
        duration_ms=1.0,
        extras={"error_code": "connector_auth_failed"},
    )


def _connector_error() -> OperationResult:
    return OperationResult(status="error", op_id="vmware.vm.list", error="boom", duration_ms=1.0)


def _meho_rate_limit() -> OperationResult:
    return result_rate_limited(
        "vmware.vm.list", kind="rate", limit=60, retry_after_seconds=30, duration_ms=1.0
    )


def _meho_policy_denial() -> OperationResult:
    return OperationResult(
        status="denied", op_id="vmware.vm.list", error="denied: policy", duration_ms=1.0
    )


def _timeout() -> OperationResult:
    raise TimeoutError


def _raises() -> OperationResult:
    raise RuntimeError("transport broke")


#: Each kind of failed call: how the dispatch fails, and the stored reason.
_FAILURES: dict[str, tuple[Callable[[], OperationResult], str]] = {
    "refused_sign_in": (_auth_failed, "dispatch_not_ok"),
    "connector_error": (_connector_error, "dispatch_not_ok"),
    "timeout": (_timeout, "evaluation_timeout"),
    "raised_error": (_raises, "dispatch_error"),
}


def _use_dispatch(monkeypatch: pytest.MonkeyPatch, *steps: Callable[[], OperationResult]) -> None:
    queue = list(steps)

    async def _dispatch(**_kwargs: Any) -> OperationResult:
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        return step()

    monkeypatch.setattr("meho_backplane.checks.runner.dispatch", _dispatch)


async def _sensor(failed_call_state: str, severity: str = "critical") -> uuid.UUID:
    sensor_id = await _create_interval_sensor()
    async with get_sessionmaker()() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.failed_call_state = failed_call_state
        row.severity = severity
        await session.commit()
    return sensor_id


async def _dashboard(sensor_id: uuid.UUID) -> uuid.UUID:
    """A Dashboard that is ``ok`` and mails only at ``critical``."""
    row = await _get_sensor(sensor_id)
    dashboard_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            CheckDashboard(
                id=dashboard_id,
                tenant_id=row.tenant_id,
                name=f"board-{dashboard_id.hex[:6]}",
                last_rollup_state="ok",
                notify_email="oncall@example.com",
                notify_min_state="critical",
                created_by_sub="op-admin",
            )
        )
        await session.flush()
        session.add(
            CheckDashboardSensor(
                dashboard_id=dashboard_id, sensor_id=sensor_id, last_member_state="ok"
            )
        )
        await session.commit()
    return dashboard_id


async def _tick(sensor_id: uuid.UUID) -> Sensor:
    await _force_due(sensor_id, datetime.now(UTC) - timedelta(seconds=1))
    await run_one_sensor_tick()
    await _drain_in_flight()
    await notify._await_pending_notifications()
    return await _get_sensor(sensor_id)


async def _board_state(dashboard_id: uuid.UUID) -> str | None:
    async with get_sessionmaker()() as session:
        board = await session.get(CheckDashboard, dashboard_id)
        assert board is not None
        return board.last_rollup_state


# ---------------------------------------------------------------------------
# The central check loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_FAILURES))
async def test_failed_call_counts_as_critical_turns_the_board_red_and_mails_once(
    monkeypatch: pytest.MonkeyPatch, sent: list[str], kind: str
) -> None:
    step, reason = _FAILURES[kind]
    _use_dispatch(monkeypatch, step)
    sensor_id = await _sensor("critical")
    dashboard_id = await _dashboard(sensor_id)

    row = await _tick(sensor_id)

    assert row.last_state == "critical"
    assert row.last_evidence is not None
    assert row.last_evidence["reason"] == reason
    assert await _board_state(dashboard_id) == "critical"
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_FAILURES))
async def test_without_the_setting_a_failed_call_stays_unknown(
    monkeypatch: pytest.MonkeyPatch, sent: list[str], kind: str
) -> None:
    step, reason = _FAILURES[kind]
    _use_dispatch(monkeypatch, step)
    sensor_id = await _create_interval_sensor()
    assert (await _get_sensor(sensor_id)).failed_call_state == "unknown"
    dashboard_id = await _dashboard(sensor_id)

    row = await _tick(sensor_id)

    assert row.last_state == "unknown"
    assert row.last_evidence is not None
    assert row.last_evidence["reason"] == reason
    assert await _board_state(dashboard_id) == "degraded"
    assert sent == []


@pytest.mark.asyncio
async def test_failed_call_counts_as_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_dispatch(monkeypatch, _connector_error)
    sensor_id = await _sensor("degraded")
    assert (await _tick(sensor_id)).last_state == "degraded"


@pytest.mark.asyncio
async def test_severity_still_limits_the_board(
    monkeypatch: pytest.MonkeyPatch, sent: list[str]
) -> None:
    _use_dispatch(monkeypatch, _auth_failed)
    sensor_id = await _sensor("critical", severity="degraded")
    dashboard_id = await _dashboard(sensor_id)

    row = await _tick(sensor_id)

    assert row.last_state == "critical"
    assert await _board_state(dashboard_id) == "degraded"
    assert sent == []


@pytest.mark.asyncio
async def test_unknown_for_another_reason_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The call worked, but the rule cannot read the answer: not a failed call."""
    _use_dispatch(monkeypatch, lambda: _ok_result({"other": 1}))
    sensor_id = await _sensor("critical")
    row = await _tick(sensor_id)
    assert row.last_state == "unknown"
    assert row.last_evidence is not None
    assert row.last_evidence["reason"] != "dispatch_not_ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "state"),
    [
        (_meho_rate_limit, "unknown"),
        (_meho_policy_denial, "unknown"),
        (_connector_error, "critical"),
    ],
)
async def test_meho_own_refusal_stays_unknown_a_connector_error_does_not(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[str],
    step: Callable[[], OperationResult],
    state: str,
) -> None:
    """MEHO refused before it called the target: not a failed call."""
    _use_dispatch(monkeypatch, step)
    sensor_id = await _sensor("critical")
    dashboard_id = await _dashboard(sensor_id)

    row = await _tick(sensor_id)

    assert row.last_state == state
    assert row.last_evidence is not None
    assert row.last_evidence["reason"] == "dispatch_not_ok"
    assert row.last_evidence["dispatch_status"] == step().status
    expected_board = "critical" if state == "critical" else "degraded"
    assert await _board_state(dashboard_id) == expected_board
    assert len(sent) == (1 if state == "critical" else 0)


@pytest.mark.asyncio
async def test_a_call_that_waits_for_a_person_does_not_clear_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner skips such a call, so it never reached the target."""
    _use_dispatch(monkeypatch, _auth_failed)
    sensor_id = await _sensor("critical")
    assert (await _tick(sensor_id)).auth_failure_count == 1

    monkeypatch.setattr("meho_backplane.checks.runner.call_always_waits", lambda *_a: True)
    row = await _tick(sensor_id)

    assert row.last_evidence is not None
    assert row.last_evidence["reason"] == "op_waits_for_person"
    assert row.last_state == "unknown"
    assert row.auth_failure_count == 1


@pytest.mark.asyncio
async def test_refused_sign_ins_stored_as_critical_still_pause_the_sensor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_dispatch(monkeypatch, _auth_failed)
    sensor_id = await _sensor("critical")
    row = await _tick(sensor_id)
    assert (row.last_state, row.status, row.auth_failure_count) == ("critical", "active", 1)
    row = await _tick(sensor_id)
    assert (row.status, row.auth_failure_count) == ("active", 2)
    row = await _tick(sensor_id)
    assert row.status == "paused"
    assert row.status_reason == AUTH_PARK_REASON


@pytest.mark.asyncio
async def test_a_failed_call_stored_as_critical_does_not_reset_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_dispatch(monkeypatch, _auth_failed, _connector_error, _timeout, _raises, _auth_failed)
    sensor_id = await _sensor("critical")
    counts = [(await _tick(sensor_id)).auth_failure_count for _ in range(5)]
    assert counts == [1, 1, 1, 1, 2]


def _outcome(state: CheckState, evidence: dict[str, Any]) -> AssertionOutcome:
    return AssertionOutcome(state=state, value=None, evidence=evidence)


@pytest.mark.parametrize(
    ("outcome", "ok"),
    [
        (_outcome("critical", {"reason": "dispatch_not_ok"}), False),
        (_outcome("degraded", {"reason": "evaluation_timeout"}), False),
        (_outcome("critical", {"reason": "dispatch_error"}), False),
        (_outcome("unknown", {"reason": "no_target", "dispatch_error": "x"}), False),
        (_outcome("unknown", {"reason": "op_waits_for_person"}), False),
        (_outcome("critical", {"observed": 42}), True),
        (_outcome("unknown", {"reason": "missing key"}), True),
    ],
)
def test_dispatch_was_ok_reads_the_reason_not_the_state(
    outcome: AssertionOutcome, ok: bool
) -> None:
    assert _dispatch_was_ok(outcome) is ok


def test_apply_keeps_unknown_and_other_states() -> None:
    failed = _outcome("unknown", {"reason": "dispatch_not_ok"})
    assert apply_failed_call_state(failed, "unknown") is failed
    critical = apply_failed_call_state(failed, "critical")
    assert (critical.state, critical.evidence) == ("critical", failed.evidence)
    ok = _outcome("ok", {})
    assert apply_failed_call_state(ok, "critical") is ok


# ---------------------------------------------------------------------------
# A satellite runner's result
# ---------------------------------------------------------------------------


def _runner_result(status: str, **extra: Any) -> RunnerResult:
    return RunnerResult(
        result_uid="r1", check_ref="c1", op_id="vmware.vm.list", status=status, **extra
    )


@pytest.mark.parametrize(
    ("status", "extra", "state"),
    [
        ("error", {"error": "boom"}, "critical"),
        ("error", {"error": "refused", "error_code": "connector_auth_failed"}, "critical"),
        ("refused", {"error": "not safe"}, "unknown"),
    ],
)
def test_runner_failed_call_gets_the_chosen_state(
    status: str, extra: dict[str, Any], state: str
) -> None:
    sensor: Any = SimpleNamespace(failed_call_state="critical", assertion={})
    outcome = _outcome_for(
        sensor, _runner_result(status, **extra), too_large=False, received_at=datetime.now(UTC)
    )
    assert outcome.state == state
    assert outcome.evidence["reason"] == f"runner_{status}"


def test_runner_answer_too_large_stays_unknown() -> None:
    sensor: Any = SimpleNamespace(failed_call_state="critical", assertion={})
    outcome = _outcome_for(
        sensor, _runner_result("ok", result={}), too_large=True, received_at=datetime.now(UTC)
    )
    assert outcome.state == "unknown"


# ---------------------------------------------------------------------------
# Create and edit
# ---------------------------------------------------------------------------


def _create_body(**extra: Any) -> dict[str, Any]:
    return {
        "name": "s1",
        "connector_id": "vmware-rest-9.0",
        "op_id": "vmware.vm.list",
        "assertion": {
            "select": {"path": "$.count"},
            "compare": {"type": "threshold", "op": "gt", "critical": 10},
        },
        "cadence_kind": "interval",
        "interval_seconds": 60,
        **extra,
    }


def test_create_defaults_to_unknown_and_refuses_other_values() -> None:
    assert SensorCreate.model_validate(_create_body()).failed_call_state == "unknown"
    body = _create_body(failed_call_state="critical")
    assert SensorCreate.model_validate(body).failed_call_state == "critical"
    for bad in ("ok", "skip", ""):
        with pytest.raises(ValidationError):
            SensorCreate.model_validate(_create_body(failed_call_state=bad))
    with pytest.raises(ValidationError):
        SensorUpdate.model_validate({"failed_call_state": "ok"})


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    install_fake_vault(monkeypatch)
    yield TestClient(app)


@pytest.mark.asyncio
async def test_edit_sets_the_failed_call_state(client: TestClient) -> None:
    await _setup()
    sensor_id = await _seed_sensor(name="edit-me")
    key = make_rsa_keypair("kid-failed-call")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        resp = client.patch(
            f"/api/v1/sensors/{sensor_id}",
            json={"failed_call_state": "critical"},
            headers=_headers(key),
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["failed_call_state"] == "critical"
    assert (await _get_sensor(sensor_id)).failed_call_state == "critical"
