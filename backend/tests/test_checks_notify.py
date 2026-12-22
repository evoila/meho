# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the Dashboard email notifier (#2719).

Initiative #2716 (parent goal #221), Task #2719. Coverage:

* **Threshold rule** -- the ``max(rank(previous), rank(current)) >=
  rank(notify_min_state)`` matrix, including the ``critical -> ok``
  all-clear, the ``ok -> degraded`` silence at ``min_state='critical'``,
  ``unknown`` ranking with ``degraded``, and ``skip`` never clearing the
  bar on its own.
* **Unconfigured** -- a ``notify_email``-less Dashboard sends nothing.
* **Failure posture** -- a ``sent=False`` transport result and a raising
  transport are both swallowed; neither reaches the caller.
* **Message content** -- the mail names the Dashboard, the edge, and the
  non-green members; a recovery reads as an all-clear; a control-character
  Dashboard name cannot inject an SMTP header.
* **Integration through the persist seam** -- two raced
  ``investigate_on_transition`` calls on one Dashboard produce exactly one
  send (the compare-and-swap claim is the dedupe), and the recovery edge
  back to ``ok`` produces a second one.
* **Flap suppression (#2732)** -- one delivery per (dashboard, state) per
  window with re-delivery after expiry, escalation and recovery exempt,
  recovery resetting the windows (below-floor recovery included), the
  fail-open Valkey posture on claim and clear, the ``0`` knob
  short-circuiting before any Valkey call, the attempt-based claim, and
  the same flap sequence suppressed through the persist seam while the
  memo keeps advancing.
* **New problem on a red Dashboard (#5068)** -- a member getting worse
  while the Dashboard's overall state stays the same mails exactly once
  and names the member; a steady member stays silent; the floor applies
  to the member's new state; two raced evaluations mail once; a member
  change that also moves the Dashboard sends only the Dashboard mail; the
  ``for_seconds`` hold and the ``severity`` cap count as the rollup
  counts them; the member's flap window; link rows from before the memo
  record silently; and the member change never reaches the investigator.
* **Finding mail (#2721)** -- the second notice kind: verdict / summary /
  ``run_id`` / recommended action rendering, the unconfigured skip, both
  failure shapes (refused result and raising transport), header safety on
  the model-influenced subject, bounding of an unbounded model answer, and
  the off-the-caller scheduling.

:func:`~meho_backplane.connectors.mail.transport.send_email` is replaced by
a recording fake in every test, so no SMTP session is opened; the DB layer
is real against the SQLite engine from :mod:`tests.conftest`. The Valkey
client behind the #2732 suppression window is replaced by
:class:`_FakeSuppressionStore` (autouse) -- real ``SET NX EX`` semantics
with a manually-advanced TTL clock, so window expiry is driven, not
simulated by deleting keys -- and no socket ever opens.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

import meho_backplane.checks.investigate as inv
import meho_backplane.checks.notify as notify
from meho_backplane.checks.notify import (
    DashboardNotice,
    FindingNotice,
    MemberChange,
    NotifyMember,
    notify_dashboard_transition,
    notify_finding,
)
from meho_backplane.checks.repository import record_sensor_result
from meho_backplane.connectors.mail.transport import MailSendResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    CheckDashboard,
    CheckDashboardSensor,
    Sensor,
    Tenant,
)
from meho_backplane.settings import get_settings

_TENANT = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

_ASSERTION: dict[str, Any] = {
    "select": {"path": "$.count"},
    "compare": {"type": "threshold", "op": "lt", "critical": 10},
}


# ---------------------------------------------------------------------------
# Fixtures + doubles
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env :class:`Settings` requires so ``get_settings()`` constructs."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://kc.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_RUNNER_ENABLED", "false")
    # The notifier pre-screens every recipient against this floor (#2764), so
    # the ``@example.com`` addresses these tests mail to must be allowlisted;
    # a non-``example.com`` address exercises the per-entry refusal.
    monkeypatch.setenv("MAIL_RECIPIENT_ALLOWLIST", "example.com")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_notifications() -> Iterator[None]:
    """Clear the in-flight notification / investigation sets per test."""
    yield
    notify._NOTIFICATIONS.clear()
    inv._INVESTIGATIONS.clear()


class _FakeSuppressionStore:
    """Valkey double for the #2732 flap window: ``SET NX EX`` + ``DEL``.

    Models redis-py 8.0.1's awaited command shape (``set(..., nx=True,
    ex=...)`` returns ``True`` when the key was absent and ``None`` when it
    already existed -- ``parse_set_result``'s contract; ``delete(*names)``
    returns the removed count) plus a **manually-advanced TTL clock**, so
    the window-expiry assertion drives real key expiry through
    :meth:`advance` instead of deleting keys behind the code's back.
    """

    def __init__(self) -> None:
        self.now: float = 0.0
        self.set_calls: list[tuple[str, int]] = []
        self.deleted: list[str] = []
        self.set_exc: Exception | None = None
        self.delete_exc: Exception | None = None
        self._store: dict[str, float] = {}

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def _purge(self) -> None:
        self._store = {key: exp for key, exp in self._store.items() if exp > self.now}

    async def set(
        self, name: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool | None:
        if self.set_exc is not None:
            raise self.set_exc
        assert nx, "the suppression claim must be NX -- atomic check-and-claim"
        assert ex is not None and ex > 0, "the suppression claim must carry the window TTL"
        self.set_calls.append((name, ex))
        self._purge()
        if name in self._store:
            return None
        self._store[name] = self.now + ex
        return True

    async def delete(self, *names: str) -> int:
        if self.delete_exc is not None:
            raise self.delete_exc
        self.deleted.extend(names)
        self._purge()
        removed = 0
        for name in names:
            if self._store.pop(name, None) is not None:
                removed += 1
        return removed


@pytest.fixture(autouse=True)
def suppression_store(monkeypatch: pytest.MonkeyPatch) -> _FakeSuppressionStore:
    """Replace the notifier's Valkey client so no test ever opens a socket.

    Autouse because the suppression window is on by default (30 minutes):
    without this, every delivering test would attempt a real connection to
    the settings-default Valkey -- and a developer's local instance would
    leak claims across tests.
    """
    store = _FakeSuppressionStore()
    monkeypatch.setattr(notify, "get_broadcast_client", lambda: store)
    return store


class _RecordingTransport:
    """Stands in for ``send_email``; records every call, returns a preset."""

    def __init__(
        self,
        *,
        result: MailSendResult | None = None,
        exc: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result or MailSendResult(sent=True)
        self._exc = exc

    async def __call__(self, *, to: list[str], subject: str, body: str) -> MailSendResult:
        self.calls.append({"to": list(to), "subject": subject, "body": body})
        if self._exc is not None:
            raise self._exc
        return self._result


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    **kwargs: Any,
) -> _RecordingTransport:
    fake = _RecordingTransport(**kwargs)
    monkeypatch.setattr(notify, "send_email", fake)
    return fake


def _notice(
    *,
    previous: str = "ok",
    current: str = "critical",
    email: str | None = "oncall@example.com",
    min_state: str = "critical",
    members: tuple[NotifyMember, ...] = (),
    name: str = "prod-health",
    dashboard_id: UUID | None = None,
    member_change: MemberChange | None = None,
    member_changes: tuple[MemberChange, ...] = (),
) -> DashboardNotice:
    return DashboardNotice(
        tenant_id=_TENANT,
        dashboard_id=dashboard_id or uuid4(),
        name=name,
        previous_state=previous,
        current_state=current,
        notify_email=email,
        notify_min_state=min_state,
        members=members,
        member_change=member_change,
        member_changes=member_changes,
    )


def _member(
    name: str = "disk-space",
    *,
    state: str = "critical",
    last_value: object = 3,
    evidence: dict[str, object] | None = None,
    sensor_id: UUID | None = None,
) -> NotifyMember:
    return NotifyMember(
        sensor_id=sensor_id or uuid4(),
        name=name,
        effective_state=state,
        last_value=last_value,
        last_evidence=evidence if evidence is not None else {"observed": 3, "bound": 10},
    )


# ---------------------------------------------------------------------------
# Seeding helpers (integration through the persist seam)
# ---------------------------------------------------------------------------


async def _seed_tenant(tenant_id: UUID = _TENANT) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug="tenant-notify", name="Tenant Notify"))
            await session.commit()


async def _seed_sensor(
    *,
    name: str,
    last_state: str = "critical",
    severity: str = "critical",
    for_seconds: int = 0,
    state_since: datetime | Literal["an hour ago"] | None = "an hour ago",
    evaluated: bool = True,
    retry_times: int = 0,
) -> UUID:
    now = datetime.now(UTC)
    sensor_id = uuid4()
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            Sensor(
                id=sensor_id,
                tenant_id=_TENANT,
                name=name,
                connector_id="vmware-rest-9.0",
                op_id="vmware.vm.list",
                target=None,
                params={},
                assertion=_ASSERTION,
                status="active",
                cadence_kind="interval",
                interval_seconds=60,
                cron_expr=None,
                timezone="UTC",
                next_fire_at=now + timedelta(seconds=60),
                severity=severity,
                for_seconds=for_seconds,
                last_state=last_state,
                last_value=7,
                last_evidence={"observed": 7, "bound": 10},
                last_evaluated_at=now - timedelta(seconds=30) if evaluated else None,
                state_since=now - timedelta(hours=1)
                if state_since == "an hour ago"
                else state_since,
                retry_times=retry_times,
                identity_sub="__sensor__",
                created_by_sub="op-admin",
            )
        )
        await session.commit()
    return sensor_id


async def _seed_dashboard(
    *,
    name: str,
    sensor_ids: list[UUID],
    last_rollup_state: str | None = None,
    notify_email: str | None = "oncall@example.com",
    notify_min_state: str = "critical",
) -> UUID:
    dashboard_id = uuid4()
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            CheckDashboard(
                id=dashboard_id,
                tenant_id=_TENANT,
                name=name,
                description=None,
                last_rollup_state=last_rollup_state,
                notify_email=notify_email,
                notify_min_state=notify_min_state,
                created_by_sub="op-admin",
            )
        )
        for sid in sensor_ids:
            session.add(CheckDashboardSensor(dashboard_id=dashboard_id, sensor_id=sid))
        await session.commit()
    return dashboard_id


async def _set_sensor_state(
    sensor_id: UUID, state: str, *, state_since: datetime | None = None
) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.last_state = state
        row.state_since = state_since or datetime.now(UTC) - timedelta(hours=1)
        row.last_evaluated_at = datetime.now(UTC)
        await session.commit()


async def _member_memo(dashboard_id: UUID, sensor_id: UUID) -> str | None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        link = await session.get(CheckDashboardSensor, (dashboard_id, sensor_id))
        assert link is not None
        return link.last_member_state


async def _evaluate(sensor_id: UUID) -> None:
    """Run the persist-seam hook for *sensor_id* and drain the mail tasks."""
    await inv.investigate_on_transition(sensor_id=sensor_id, tenant_id=_TENANT)
    await notify._await_pending_notifications()


# ---------------------------------------------------------------------------
# Threshold rule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "current", "min_state", "should_send"),
    [
        # The binding rule: max(rank(previous), rank(current)) >= rank(min).
        pytest.param("ok", "critical", "critical", True, id="ok-to-critical-at-critical"),
        pytest.param("critical", "ok", "critical", True, id="critical-to-ok-all-clear"),
        pytest.param("ok", "degraded", "critical", False, id="ok-to-degraded-silent"),
        pytest.param("degraded", "ok", "critical", False, id="degraded-to-ok-silent"),
        pytest.param("ok", "degraded", "degraded", True, id="ok-to-degraded-at-degraded"),
        pytest.param("degraded", "ok", "degraded", True, id="degraded-to-ok-all-clear"),
        pytest.param("degraded", "critical", "critical", True, id="degraded-to-critical"),
        pytest.param("critical", "degraded", "critical", True, id="critical-to-degraded"),
        # unknown ranks with degraded.
        pytest.param("ok", "unknown", "degraded", True, id="unknown-ranks-degraded"),
        pytest.param("ok", "unknown", "critical", False, id="unknown-below-critical"),
        # skip ranks with ok -- it never clears the bar on its own.
        pytest.param("ok", "skip", "degraded", False, id="skip-never-fires-alone"),
        pytest.param("skip", "ok", "critical", False, id="skip-to-ok-silent"),
        pytest.param("critical", "skip", "critical", True, id="critical-to-skip-other-side"),
    ],
)
async def test_threshold_matrix(
    monkeypatch: pytest.MonkeyPatch,
    previous: str,
    current: str,
    min_state: str,
    should_send: bool,
) -> None:
    """The notify rule is symmetric in the two states and keyed on the floor."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(
        _notice(previous=previous, current=current, min_state=min_state)
    )
    assert (len(fake.calls) == 1) is should_send


@pytest.mark.asyncio
async def test_unconfigured_dashboard_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """``notify_email`` NULL is the off switch -- the transport is never reached."""
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(email=None))
    assert fake.calls == []
    assert any(entry["event"] == "checks_notify_skipped_unconfigured" for entry in logs)


@pytest.mark.asyncio
async def test_empty_email_string_is_also_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty-string recipient is treated as unset, not mailed to nobody."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(_notice(email=""))
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Failure posture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``sent=False`` refusal warn-logs its reason code and never raises."""
    _install_transport(
        monkeypatch,
        result=MailSendResult(sent=False, reason="not_in_recipient_allowlist"),
    )
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice())
    failed = [entry for entry in logs if entry["event"] == "checks_notify_failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == "not_in_recipient_allowlist"


@pytest.mark.asyncio
async def test_transport_exception_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected transport exception is contained, not propagated."""
    _install_transport(monkeypatch, exc=RuntimeError("socket exploded"))
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice())
    failed = [entry for entry in logs if entry["event"] == "checks_notify_failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == "unexpected_error"


@pytest.mark.asyncio
async def test_successful_send_logs_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delivered mail records ``checks_notify_sent`` with the edge."""
    _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(previous="critical", current="ok"))
    sent = [entry for entry in logs if entry["event"] == "checks_notify_sent"]
    assert len(sent) == 1
    assert sent[0]["previous_state"] == "critical"
    assert sent[0]["current_state"] == "ok"


# ---------------------------------------------------------------------------
# Message content
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alert_mail_names_dashboard_edge_and_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mail carries the Dashboard, the edge, and each non-green member."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(
        _notice(
            previous="ok",
            current="critical",
            members=(
                _member("disk-space", state="critical", last_value=3),
                _member("cpu-load", state="degraded", last_value=91),
            ),
        )
    )
    call = fake.calls[0]
    assert call["to"] == ["oncall@example.com"]
    assert "prod-health" in call["subject"]
    assert "ok -> critical" in call["subject"]
    assert "all clear" not in call["subject"]
    body = call["body"]
    assert "Dashboard: prod-health" in body
    assert "State: ok -> critical" in body
    for fragment in ("disk-space", "[critical]", "cpu-load", "[degraded]", "91"):
        assert fragment in body


@pytest.mark.asyncio
async def test_recovery_mail_is_an_all_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no non-green member left the mail reads as the all-clear."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(_notice(previous="critical", current="ok"))
    call = fake.calls[0]
    assert "all clear" in call["subject"]
    assert "critical -> ok" in call["subject"]
    assert "All clear" in call["body"]
    assert "State: critical -> ok" in call["body"]


@pytest.mark.asyncio
async def test_subject_folds_control_characters_in_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CR/LF-bearing Dashboard name cannot inject an SMTP header."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(_notice(name="prod\r\nBcc: attacker@evil.test"))
    subject = fake.calls[0]["subject"]
    assert "\r" not in subject
    assert "\n" not in subject


@pytest.mark.asyncio
async def test_body_bounds_members_and_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """The body caps the member list and clips each untrusted field."""
    fake = _install_transport(monkeypatch)
    members = tuple(
        _member(f"sensor-{i:03d}", last_value="x" * 5000)
        for i in range(notify._MAX_MEMBER_LINES + 5)
    )
    await notify_dashboard_transition(_notice(members=members))
    body = fake.calls[0]["body"]
    assert "sensor-000" in body
    assert f"sensor-{notify._MAX_MEMBER_LINES:03d}" not in body
    assert "further member(s) not shown" in body
    assert "x" * (notify._MAX_FIELD_CHARS + 1) not in body


# ---------------------------------------------------------------------------
# Multi-recipient fan-out (#2764)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transition_mail_fans_out_to_every_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A comma-joined ``notify_email`` delivers the identical mail to all (#2764)."""
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(_notice(email="oncall@example.com,team@example.com"))
    assert len(fake.calls) == 1, "one send fans out to every recipient"
    assert fake.calls[0]["to"] == ["oncall@example.com", "team@example.com"]


@pytest.mark.asyncio
async def test_transition_mail_drops_only_the_refused_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused recipient never silences delivery to the allowlisted rest (#2764).

    The allowlist floor is ``example.com`` (the settings fixture); the
    ``@blocked.test`` entry is refused per-entry and warn-logged, while the
    allowlisted address still receives the mail in one ``send_email`` call --
    the transport's own all-or-nothing screen is deliberately left untouched.
    """
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(email="oncall@example.com,stranger@blocked.test"))
    assert len(fake.calls) == 1, "the allowlisted recipient still receives the mail"
    assert fake.calls[0]["to"] == ["oncall@example.com"]
    refused = [e for e in logs if e["event"] == "checks_notify_recipient_refused"]
    assert len(refused) == 1
    assert refused[0]["recipient"] == "stranger@blocked.test"


@pytest.mark.asyncio
async def test_transition_mail_drops_a_recipient_whose_local_part_is_not_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listed domain does not admit a local part outside letters, digits and ``. _ + -``.

    The alert path never passes through the ``mail.send`` schema, so the
    allowlist gate alone must refuse ``%`` and ``!`` in the local part. The
    plain recipient still receives the mail.
    """
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_dashboard_transition(
            _notice(
                email="oncall@example.com,box%other.test@example.com,other.test!box@example.com"
            )
        )
    assert len(fake.calls) == 1, "the plain recipient still receives the mail"
    assert fake.calls[0]["to"] == ["oncall@example.com"]
    assert [e["recipient"] for e in logs if e["event"] == "checks_notify_recipient_refused"] == [
        "box%other.test@example.com",
        "other.test!box@example.com",
    ]


@pytest.mark.asyncio
async def test_transition_mail_all_recipients_refused_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When every configured recipient is refused there is nothing to send (#2764)."""
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(email="a@blocked.test,b@blocked.test"))
    assert fake.calls == []
    assert any(e["event"] == "checks_notify_no_allowed_recipients" for e in logs)
    assert [e["recipient"] for e in logs if e["event"] == "checks_notify_recipient_refused"] == [
        "a@blocked.test",
        "b@blocked.test",
    ]


@pytest.mark.asyncio
async def test_one_suppression_claim_per_edge_regardless_of_recipients(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """A multi-recipient Dashboard claims exactly one flap window per edge (#2764).

    The suppression key carries no recipient segment, so N recipients cannot
    burn N windows -- one claim covers the whole fan-out.
    """
    fake = _install_transport(monkeypatch)
    await notify_dashboard_transition(
        _notice(email="oncall@example.com,team@example.com", dashboard_id=uuid4())
    )
    assert len(fake.calls) == 1
    assert len(fake.calls[0]["to"]) == 2, "both recipients received the one mail"
    assert len(suppression_store.set_calls) == 1, "exactly one claim covers every recipient"


# ---------------------------------------------------------------------------
# Integration through the persist seam
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_transitions_send_exactly_one_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two raced persists on one Dashboard mail once -- the CAS claim dedupes.

    Then a recovery to ``ok`` mails a second time: the notifier acts on both
    edge directions, unlike the investigator's worsening-only gate.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])

    await asyncio.gather(
        inv.investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT),
        inv.investigate_on_transition(sensor_id=sid_b, tenant_id=_TENANT),
    )
    await notify._await_pending_notifications()

    assert len(fake.calls) == 1, "the compare-and-swap claim must dedupe the raced edge"
    assert "ok -> critical" in fake.calls[0]["subject"]
    assert "sensor-a" in fake.calls[0]["body"]
    assert "sensor-b" in fake.calls[0]["body"]

    # Recovery: both members go green, the Dashboard folds back to ok.
    await _set_sensor_state(sid_a, "ok")
    await _set_sensor_state(sid_b, "ok")
    await inv.investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT)
    await notify._await_pending_notifications()

    assert len(fake.calls) == 2, "the recovery edge must mail the all-clear"
    assert "all clear" in fake.calls[1]["subject"]
    assert "critical -> ok" in fake.calls[1]["subject"]

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dash)
        assert row is not None
        assert row.last_rollup_state == "ok"


@pytest.mark.asyncio
async def test_unconfigured_dashboard_sends_nothing_through_the_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Dashboard with no recipient transitions silently (the default row)."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid = await _seed_sensor(name="lonely", last_state="critical")
    await _seed_dashboard(name="quiet", sensor_ids=[sid], notify_email=None)

    await inv.investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    await notify._await_pending_notifications()

    assert fake.calls == []


@pytest.mark.asyncio
async def test_send_failure_through_the_seam_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken MTA cannot convert a committed claim into a persist failure."""
    _install_transport(monkeypatch, exc=RuntimeError("MTA down"))
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid = await _seed_sensor(name="crit", last_state="critical")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid])

    await inv.investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    await notify._await_pending_notifications()

    # The memo still advanced: the claim is independent of delivery.
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dash)
        assert row is not None
        assert row.last_rollup_state == "critical"


@pytest.mark.asyncio
async def test_investigator_gate_is_unchanged_by_the_notify_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovery edge notifies but never schedules an investigation."""
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid = await _seed_sensor(name="recovering", last_state="ok")
    await _seed_dashboard(name="prod-health", sensor_ids=[sid], last_rollup_state="critical")

    await inv.investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    await notify._await_pending_notifications()

    assert fired == [], "the improving edge must not reach the investigator"
    assert len(fake.calls) == 1, "the improving edge must reach the notifier"


# ---------------------------------------------------------------------------
# Flap suppression (#2732)
# ---------------------------------------------------------------------------


_WINDOW_SECONDS = 30 * 60  # the settings default the fixture leaves in place


@pytest.mark.asyncio
async def test_flap_within_window_delivers_once_per_state(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """``critical <-> unknown`` flapping mails once per distinct state per window.

    The realistic flap shape: a member Sensor going stale and back derives
    ``unknown`` and returns, so the Dashboard re-crosses the same two states.
    Each repeat crossing inside the window is suppressed with a structured
    log; once the window expires the same sequence delivers again.
    """
    fake = _install_transport(monkeypatch)
    dash = uuid4()
    flap = [
        ("critical", "unknown"),
        ("unknown", "critical"),
        ("critical", "unknown"),
        ("unknown", "critical"),
    ]

    with capture_logs() as logs:
        for previous, current in flap:
            await notify_dashboard_transition(
                _notice(previous=previous, current=current, dashboard_id=dash)
            )

    assert ["-> unknown" in c["subject"] for c in fake.calls] == [True, False]
    assert len(fake.calls) == 2, "one delivery per distinct state inside the window"
    suppressed = [e for e in logs if e["event"] == "checks_notify_suppressed"]
    assert len(suppressed) == 2
    assert {e["current_state"] for e in suppressed} == {"unknown", "critical"}

    suppression_store.advance(_WINDOW_SECONDS + 1)
    for previous, current in flap:
        await notify_dashboard_transition(
            _notice(previous=previous, current=current, dashboard_id=dash)
        )

    assert len(fake.calls) == 4, "an expired window delivers the same states again"
    assert all(ex == _WINDOW_SECONDS for _, ex in suppression_store.set_calls)


@pytest.mark.asyncio
async def test_escalation_is_never_suppressed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``critical`` page right after a ``degraded`` notice delivers both."""
    fake = _install_transport(monkeypatch)
    dash = uuid4()

    await notify_dashboard_transition(
        _notice(previous="ok", current="degraded", min_state="degraded", dashboard_id=dash)
    )
    await notify_dashboard_transition(
        _notice(previous="degraded", current="critical", min_state="degraded", dashboard_id=dash)
    )

    assert len(fake.calls) == 2, "a different state is a different key -- never suppressed"
    assert "-> degraded" in fake.calls[0]["subject"]
    assert "-> critical" in fake.calls[1]["subject"]


@pytest.mark.asyncio
async def test_recovery_is_never_suppressed_and_resets_windows(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """The all-clear always delivers, and it ends the incident's windows.

    ``ok -> critical -> ok -> critical -> ok`` inside one window: every edge
    mails. The second ``critical`` is a *new* incident (the recovery cleared
    the keys), and the second all-clear is exempt from suppression outright.
    """
    fake = _install_transport(monkeypatch)
    dash = uuid4()
    for previous, current in [
        ("ok", "critical"),
        ("critical", "ok"),
        ("ok", "critical"),
        ("critical", "ok"),
    ]:
        await notify_dashboard_transition(
            _notice(previous=previous, current=current, dashboard_id=dash)
        )

    assert len(fake.calls) == 4, "recovery must deliver and reset the flap windows"
    assert suppression_store.deleted, "the recovery crossing clears the suppression keys"


@pytest.mark.asyncio
async def test_below_floor_recovery_still_resets_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovery too quiet to mail still ends the incident.

    At the default ``critical`` floor, ``degraded -> ok`` sends nothing --
    but the next ``critical`` crossing is a new incident and must page, so
    the clear runs before the floor gate, not behind it.
    """
    fake = _install_transport(monkeypatch)
    dash = uuid4()
    for previous, current in [
        ("ok", "critical"),  # mails, claims the critical window
        ("critical", "degraded"),  # mails (critical side), claims degraded
        ("degraded", "ok"),  # below the critical floor: silent, but clears
        ("ok", "critical"),  # new incident -- must mail again
    ]:
        await notify_dashboard_transition(
            _notice(previous=previous, current=current, dashboard_id=dash)
        )

    subjects = [c["subject"] for c in fake.calls]
    assert len(subjects) == 3
    assert "-> critical" in subjects[0]
    assert "-> degraded" in subjects[1]
    assert "-> critical" in subjects[2], "the below-floor recovery must have reset the window"


@pytest.mark.asyncio
async def test_valkey_failure_on_claim_fails_open(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """A Valkey teardown never drops a page -- deliver, warn, move on."""
    fake = _install_transport(monkeypatch)
    suppression_store.set_exc = RuntimeError("valkey down")

    with capture_logs() as logs:
        await notify_dashboard_transition(_notice())

    assert len(fake.calls) == 1, "suppression is fail-open: the mail must be sent"
    failed = [e for e in logs if e["event"] == "checks_notify_suppression_failed"]
    assert len(failed) == 1
    assert failed[0]["phase"] == "claim"


@pytest.mark.asyncio
async def test_valkey_failure_on_clear_fails_open(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """A failing key clear never blocks the all-clear mail."""
    fake = _install_transport(monkeypatch)
    suppression_store.delete_exc = RuntimeError("valkey down")

    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(previous="critical", current="ok"))

    assert len(fake.calls) == 1
    failed = [e for e in logs if e["event"] == "checks_notify_suppression_failed"]
    assert len(failed) == 1
    assert failed[0]["phase"] == "clear"


@pytest.mark.asyncio
async def test_window_zero_disables_and_skips_valkey(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``0`` restores one-mail-per-edge and short-circuits before any Valkey call."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setenv("CHECKS_NOTIFY_SUPPRESSION_WINDOW_MINUTES", "0")
    get_settings.cache_clear()
    monkeypatch.setattr(
        notify,
        "get_broadcast_client",
        lambda: pytest.fail("window 0 must not touch Valkey"),
    )
    dash = uuid4()

    for _ in range(2):
        await notify_dashboard_transition(_notice(dashboard_id=dash))
    await notify_dashboard_transition(_notice(previous="critical", current="ok", dashboard_id=dash))

    assert len(fake.calls) == 3, "no suppression and no clear when the window is 0"


@pytest.mark.asyncio
async def test_failed_send_still_claims_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window bounds attempts, not confirmed deliveries.

    The claim is atomic check-and-claim *before* the send (claiming after
    would race a slow SMTP session against the next flap edge), so a failed
    attempt is not retried by the next same-state crossing -- the #2719
    one-attempt-per-claimed-transition contract, now per window.
    """
    fake = _install_transport(monkeypatch, exc=RuntimeError("MTA down"))
    dash = uuid4()

    with capture_logs() as logs:
        await notify_dashboard_transition(_notice(dashboard_id=dash))
        await notify_dashboard_transition(_notice(dashboard_id=dash))

    assert len(fake.calls) == 1, "the second same-state edge is suppressed, not retried"
    assert any(e["event"] == "checks_notify_failed" for e in logs)
    assert any(e["event"] == "checks_notify_suppressed" for e in logs)


@pytest.mark.asyncio
async def test_flap_through_the_seam_is_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Suppression bounds delivery only -- the memo keeps advancing per edge.

    A member flapping ``critical <-> degraded`` through the real persist
    seam mails once per state; every edge still moves
    ``last_rollup_state`` (the claim, the broadcast event, and the
    investigator gate are deliberately untouched by #2732).
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid = await _seed_sensor(name="flappy", last_state="critical")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid], notify_min_state="degraded")

    for state in ("degraded", "critical", "degraded"):
        await inv.investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
        await notify._await_pending_notifications()
        await _set_sensor_state(sid, state)
    await inv.investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    await notify._await_pending_notifications()

    assert len(fake.calls) == 2, "one mail per distinct state inside the window"
    assert "-> critical" in fake.calls[0]["subject"]
    assert "-> degraded" in fake.calls[1]["subject"]
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dash)
        assert row is not None
        assert row.last_rollup_state == "degraded", "the memo must advance on every edge"


# ---------------------------------------------------------------------------
# New problem on a red Dashboard (#5068)
# ---------------------------------------------------------------------------


def _change(
    name: str = "sensor-b",
    *,
    previous: str = "ok",
    current: str = "critical",
    sensor_id: UUID | None = None,
) -> MemberChange:
    return MemberChange(
        sensor_id=sensor_id or uuid4(),
        name=name,
        previous_state=previous,
        current_state=current,
    )


@pytest.mark.asyncio
async def test_new_problem_mail_names_the_member_and_marks_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The subject names the member and its edge; the body marks it ``(new)``."""
    fake = _install_transport(monkeypatch)
    sid_b = uuid4()
    members = (_member("sensor-a"), _member("sensor-b", sensor_id=sid_b))
    await notify_dashboard_transition(
        _notice(
            previous="critical",
            current="critical",
            members=members,
            member_change=_change(sensor_id=sid_b),
        )
    )
    assert len(fake.calls) == 1
    assert fake.calls[0]["subject"] == (
        "[MEHO] prod-health: new problem sensor-b ok -> critical (dashboard still critical)"
    )
    body = fake.calls[0]["body"]
    assert "State: critical (unchanged)" in body
    assert "New problem: sensor-b ok -> critical" in body
    assert "- sensor-a [critical]\n" in body, "the old problem is listed, unmarked"
    assert "- sensor-b [critical] (new)\n" in body, "the new problem is marked"
    assert body.index("sensor-b [critical] (new)") < body.index("sensor-a [critical]"), (
        "the new problem leads the list"
    )


@pytest.mark.asyncio
async def test_new_problem_is_shown_beyond_the_member_line_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new problem that sorts past the line limit is still shown and marked.

    The members arrive sorted by name. With more failing members than the
    mail shows, the new one would fall off the end; the body lists it first
    instead, and the limit drops an old problem.
    """
    fake = _install_transport(monkeypatch)
    sid_new = uuid4()
    total = notify._MAX_MEMBER_LINES + 5
    members = tuple(
        _member(f"sensor-{i:03d}", sensor_id=sid_new if i == total - 1 else None)
        for i in range(total)
    )
    await notify_dashboard_transition(
        _notice(
            previous="critical",
            current="critical",
            members=members,
            member_change=_change(f"sensor-{total - 1:03d}", sensor_id=sid_new),
        )
    )
    body = fake.calls[0]["body"]
    assert f"- sensor-{total - 1:03d} [critical] (new)\n" in body
    assert "- sensor-000 [critical]\n" in body
    assert f"sensor-{notify._MAX_MEMBER_LINES - 1:03d}" not in body, "an old one gives way"
    assert "(5 further member(s) not shown.)" in body


@pytest.mark.asyncio
async def test_new_problem_subject_folds_control_characters_in_the_member_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Sensor name is operator text too -- it cannot inject a header."""
    fake = _install_transport(monkeypatch)
    sid = uuid4()
    await notify_dashboard_transition(
        _notice(
            previous="critical",
            current="critical",
            members=(_member("evil\r\nBcc: x", sensor_id=sid),),
            member_change=_change("evil\r\nBcc: x", sensor_id=sid),
        )
    )
    assert "\n" not in fake.calls[0]["subject"]
    assert "\r" not in fake.calls[0]["subject"]


@pytest.mark.asyncio
async def test_member_getting_worse_on_a_red_dashboard_mails_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The issue's own scenario, through the persist seam.

    Sensor A makes the Dashboard ``critical`` (one Dashboard mail). Sensor B
    then turns ``ok -> critical`` with the Dashboard still ``critical``:
    exactly one more mail, naming B. B staying ``critical`` on the next
    evaluations sends nothing. The member change never reaches the
    investigator.
    """
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])

    await _evaluate(sid_a)
    assert len(fake.calls) == 1
    assert "ok -> critical" in fake.calls[0]["subject"]
    assert len(fired) == 1, "the Dashboard edge reaches the investigator"
    assert await _member_memo(dash, sid_a) == "critical"
    assert await _member_memo(dash, sid_b) == "ok"

    await _set_sensor_state(sid_b, "critical")
    await _evaluate(sid_b)

    assert len(fake.calls) == 2, "the new problem must mail although the Dashboard stayed red"
    assert fake.calls[1]["subject"] == (
        "[MEHO] prod-health: new problem sensor-b ok -> critical (dashboard still critical)"
    )
    assert "- sensor-b [critical] (new)" in fake.calls[1]["body"]
    assert "- sensor-a [critical]\n" in fake.calls[1]["body"]
    assert len(fired) == 1, "a member change never reaches the investigator"
    assert await _member_memo(dash, sid_b) == "critical"

    for _ in range(2):
        await _evaluate(sid_b)
        await _evaluate(sid_a)
    assert len(fake.calls) == 2, "a member that stays critical sends nothing new"
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dash)
        assert row is not None
        assert row.last_rollup_state == "critical"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("floor", "expect_mail"),
    [
        pytest.param("critical", False, id="degraded-below-critical-floor"),
        pytest.param("degraded", True, id="degraded-at-degraded-floor"),
    ],
)
async def test_new_problem_floor_applies_to_the_member_state(
    monkeypatch: pytest.MonkeyPatch,
    floor: str,
    expect_mail: bool,
) -> None:
    """``notify_min_state`` is judged on the member's new state."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    dash = await _seed_dashboard(
        name="prod-health", sensor_ids=[sid_a, sid_b], notify_min_state=floor
    )
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    await _set_sensor_state(sid_b, "degraded")
    with capture_logs() as logs:
        await _evaluate(sid_b)

    assert len(fake.calls) == (2 if expect_mail else 1)
    if expect_mail:
        assert "new problem sensor-b ok -> degraded" in fake.calls[1]["subject"]
    else:
        below = [e for e in logs if e["event"] == "checks_notify_skipped_below_threshold"]
        assert [e["member_name"] for e in below] == ["sensor-b"]
    assert await _member_memo(dash, sid_b) == "degraded", "the memo advances either way"


@pytest.mark.asyncio
async def test_concurrent_evaluations_send_one_new_problem_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two raced evaluations on a steady red Dashboard mail the new problem once.

    The link row's compare-and-swap is the claim: only the caller that moved
    B's memo ``ok -> critical`` owns the notice.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    await _set_sensor_state(sid_b, "critical")
    await asyncio.gather(
        inv.investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT),
        inv.investigate_on_transition(sensor_id=sid_b, tenant_id=_TENANT),
    )
    await notify._await_pending_notifications()

    assert len(fake.calls) == 2, "the member compare-and-swap must dedupe the raced change"
    assert "new problem sensor-b" in fake.calls[1]["subject"]


@pytest.mark.asyncio
async def test_member_change_that_moves_the_dashboard_sends_only_the_dashboard_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When B's change also moves the overall state, today's Dashboard mail is the one mail."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="degraded")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    dash = await _seed_dashboard(
        name="prod-health", sensor_ids=[sid_a, sid_b], notify_min_state="degraded"
    )
    await _evaluate(sid_a)
    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]

    await _set_sensor_state(sid_b, "critical")
    await _evaluate(sid_b)

    assert len(fake.calls) == 2
    assert fake.calls[1]["subject"] == "[MEHO] prod-health: degraded -> critical"
    assert "new problem" not in fake.calls[1]["subject"]
    assert "sensor-b" in fake.calls[1]["body"]
    assert await _member_memo(dash, sid_b) == "critical", "the memo is brought up to date"


@pytest.mark.asyncio
async def test_member_hold_counts_as_the_dashboard_counts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member inside its ``for_seconds`` hold sends nothing until the hold ends."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", for_seconds=3600)
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    await _set_sensor_state(sid_b, "critical", state_since=datetime.now(UTC))
    await _evaluate(sid_b)
    assert len(fake.calls) == 1, "a held member still counts as ok"
    assert await _member_memo(dash, sid_b) == "ok"

    await _set_sensor_state(sid_b, "critical", state_since=datetime.now(UTC) - timedelta(hours=2))
    await _evaluate(sid_b)
    assert len(fake.calls) == 2, "the hold ending is the member's edge"
    assert "new problem sensor-b ok -> critical" in fake.calls[1]["subject"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("floor", "expect_mail"),
    [
        pytest.param("critical", False, id="capped-degraded-below-critical-floor"),
        pytest.param("degraded", True, id="capped-degraded-at-degraded-floor"),
    ],
)
async def test_member_severity_cap_counts_as_the_dashboard_counts_it(
    monkeypatch: pytest.MonkeyPatch,
    floor: str,
    expect_mail: bool,
) -> None:
    """A ``severity=degraded`` member turning ``critical`` counts as ``degraded``."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", severity="degraded")
    dash = await _seed_dashboard(
        name="prod-health", sensor_ids=[sid_a, sid_b], notify_min_state=floor
    )
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    await _set_sensor_state(sid_b, "critical")
    await _evaluate(sid_b)

    assert len(fake.calls) == (2 if expect_mail else 1)
    if expect_mail:
        assert "new problem sensor-b ok -> degraded" in fake.calls[1]["subject"]
    assert await _member_memo(dash, sid_b) == "degraded"


@pytest.mark.asyncio
async def test_member_flap_inside_the_window_is_suppressed(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """The member's own ``(dashboard, sensor, state)`` window bounds repeats.

    B turning ``critical``, recovering (no mail -- the Dashboard stays red
    because of A), and turning ``critical`` again inside the window mails
    once; after the window expires the same sequence mails again. The
    member key is distinct from the Dashboard-level keys.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    with capture_logs() as logs:
        for state in ("critical", "ok", "critical"):
            await _set_sensor_state(sid_b, state)
            await _evaluate(sid_b)

    assert len(fake.calls) == 2, "the repeat inside the window is suppressed"
    suppressed = [e for e in logs if e["event"] == "checks_notify_suppressed"]
    assert [e["member_name"] for e in suppressed] == ["sensor-b"]
    member_key = f"meho:checks:notify:{_TENANT}:{dash}:member:{sid_b}:critical"
    assert [name for name, _ in suppression_store.set_calls] == [
        f"meho:checks:notify:{_TENANT}:{dash}:critical",
        f"meho:checks:notify:{_TENANT}:{dash}:member:{sid_a}:critical",
        member_key,
        member_key,
    ]

    suppression_store.advance(_WINDOW_SECONDS + 1)
    for state in ("ok", "critical"):
        await _set_sensor_state(sid_b, state)
        await _evaluate(sid_b)
    assert len(fake.calls) == 3, "an expired window delivers the member again"


@pytest.mark.asyncio
async def test_dashboard_mail_claims_only_the_members_it_shows(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """A member the line limit dropped keeps its own window.

    More failing members than the mail shows: the Dashboard mail lists the
    first ``_MAX_MEMBER_LINES`` and claims only those. The last member was
    never named, so when it recovers and fails again inside the window it
    is mailed as a new problem. A member the mail did show, going through
    the same recover-and-fail-again, stays suppressed.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    total = notify._MAX_MEMBER_LINES + 1
    sids = [await _seed_sensor(name=f"sensor-{i:03d}") for i in range(total)]
    dash = await _seed_dashboard(name="prod-health", sensor_ids=sids)
    sid_shown, sid_omitted = sids[1], sids[-1]

    await _evaluate(sids[0])
    assert len(fake.calls) == 1
    body = fake.calls[0]["body"]
    assert "- sensor-001 [critical]\n" in body
    assert f"sensor-{total - 1:03d}" not in body
    assert "(1 further member(s) not shown.)" in body
    member_keys = [name for name, _ in suppression_store.set_calls if f":{dash}:member:" in name]
    assert member_keys == [
        f"meho:checks:notify:{_TENANT}:{dash}:member:{sid}:critical"
        for sid in sids[: notify._MAX_MEMBER_LINES]
    ], "only the members the mail shows are claimed"

    for state in ("ok", "critical"):
        await _set_sensor_state(sid_omitted, state)
        await _evaluate(sid_omitted)
    assert len(fake.calls) == 2, "a member the mail never named must still mail"
    assert fake.calls[1]["subject"] == (
        f"[MEHO] prod-health: new problem sensor-{total - 1:03d} ok -> critical "
        "(dashboard still critical)"
    )
    assert f"- sensor-{total - 1:03d} [critical] (new)\n" in fake.calls[1]["body"]

    with capture_logs() as logs:
        for state in ("ok", "critical"):
            await _set_sensor_state(sid_shown, state)
            await _evaluate(sid_shown)
    assert len(fake.calls) == 2, "a member the mail showed is still inside its window"
    suppressed = [e for e in logs if e["event"] == "checks_notify_suppressed"]
    assert [e["member_name"] for e in suppressed] == ["sensor-001"]


@pytest.mark.asyncio
async def test_new_problem_behind_a_suppressed_dashboard_mail_still_mails_once(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """A member turning red for the first time is not hidden by the Dashboard's window.

    A turns ``critical`` (mail) and drops to ``degraded`` (mail). Inside the
    same window B turns ``critical`` for the first time. The Dashboard edge
    ``degraded -> critical`` is suppressed by A's earlier mail, so B is
    mailed on its own, exactly once. B staying ``critical`` sends nothing;
    A going back to ``critical`` sends nothing either, because the first
    Dashboard mail already reported A at ``critical`` inside the window.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])
    await _evaluate(sid_a)
    await _set_sensor_state(sid_a, "degraded")
    await _evaluate(sid_a)
    assert [c["subject"] for c in fake.calls] == [
        "[MEHO] prod-health: ok -> critical",
        "[MEHO] prod-health: critical -> degraded",
    ]

    await _set_sensor_state(sid_b, "critical")
    with capture_logs() as logs:
        await _evaluate(sid_b)

    assert len(fake.calls) == 3, "B must mail although the Dashboard edge is suppressed"
    assert fake.calls[2]["subject"] == (
        "[MEHO] prod-health: new problem sensor-b ok -> critical (dashboard degraded -> critical)"
    )
    body = fake.calls[2]["body"]
    assert "State: degraded -> critical" in body
    assert "- sensor-b [critical] (new)\n" in body
    assert "- sensor-a [degraded]\n" in body
    suppressed = [e for e in logs if e["event"] == "checks_notify_suppressed"]
    assert [(e["previous_state"], e["current_state"]) for e in suppressed] == [
        ("degraded", "critical")
    ], "only the Dashboard edge was suppressed"
    assert await _member_memo(dash, sid_b) == "critical"
    assert f"meho:checks:notify:{_TENANT}:{dash}:member:{sid_b}:critical" in [
        name for name, _ in suppression_store.set_calls
    ], "B's mail claims B's own window"

    for _ in range(2):
        await _evaluate(sid_b)
        await _evaluate(sid_a)
    assert len(fake.calls) == 3, "B staying critical sends nothing new"

    await _set_sensor_state(sid_a, "critical")
    await _evaluate(sid_a)
    assert len(fake.calls) == 3, "A was already reported at critical inside the window"

    suppression_store.advance(_WINDOW_SECONDS + 1)
    for state in ("ok", "critical"):
        await _set_sensor_state(sid_b, state)
        await _evaluate(sid_b)
    assert len(fake.calls) == 4, "after the window B's next problem mails again"
    assert "new problem sensor-b" in fake.calls[3]["subject"]


@pytest.mark.asyncio
async def test_suppressed_dashboard_mail_falls_back_to_its_member_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The notifier alone: riders mail only when the Dashboard mail is suppressed.

    The first Dashboard mail goes out and claims its members' windows, so
    its rider (A) never mails on its own. The second, same-state Dashboard
    mail is suppressed; its rider B mails once through B's own window, and
    a repeat of the same rider inside the window is suppressed.
    """
    fake = _install_transport(monkeypatch)
    dash = uuid4()
    sid_a, sid_b = uuid4(), uuid4()
    member_a = _member("sensor-a", sensor_id=sid_a)
    member_b = _member("sensor-b", sensor_id=sid_b)
    change_a = _change("sensor-a", sensor_id=sid_a)
    change_b = _change("sensor-b", sensor_id=sid_b)

    await notify_dashboard_transition(
        _notice(dashboard_id=dash, members=(member_a,), member_changes=(change_a,))
    )
    assert [c["subject"] for c in fake.calls] == ["[MEHO] prod-health: ok -> critical"]

    for _ in range(2):
        await notify_dashboard_transition(
            _notice(
                previous="degraded",
                dashboard_id=dash,
                members=(member_a, member_b),
                member_changes=(change_a, change_b),
            )
        )
    assert [c["subject"] for c in fake.calls] == [
        "[MEHO] prod-health: ok -> critical",
        "[MEHO] prod-health: new problem sensor-b ok -> critical (dashboard degraded -> critical)",
    ]


@pytest.mark.asyncio
async def test_links_from_before_the_memo_record_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link row with no memo yet (pre-0116) takes the current state without mail.

    The upgrade case: the Dashboard is already red and its memo set, the
    link rows are ``NULL``. The first claim records every member's state
    and sends nothing -- the problems are already visible on the Dashboard.
    A member getting worse *after* that mails as usual.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical")
    sid_c = await _seed_sensor(name="sensor-c", last_state="ok")
    dash = await _seed_dashboard(
        name="prod-health", sensor_ids=[sid_a, sid_b, sid_c], last_rollup_state="critical"
    )

    await _evaluate(sid_b)

    assert fake.calls == [], "an upgrade must not mail for problems already on the board"
    assert await _member_memo(dash, sid_a) == "critical"
    assert await _member_memo(dash, sid_b) == "critical"
    assert await _member_memo(dash, sid_c) == "ok"

    await _set_sensor_state(sid_c, "critical")
    await _evaluate(sid_c)
    assert len(fake.calls) == 1
    assert "new problem sensor-c ok -> critical" in fake.calls[0]["subject"]


@pytest.mark.asyncio
async def test_new_dashboard_waiting_for_members_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6008: the first fold of a new Dashboard is not an alert.

    Sensor B has not run yet, so the Dashboard folds to ``degraded`` only
    because of it. No mail, no investigation, no broadcast. When B then
    reports ``ok`` the Dashboard stays green and still sends nothing: no
    false "back to ok" mail either.
    """
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    published: list[Any] = []

    async def _record_publish(*args: Any, **kwargs: Any) -> None:
        published.append(args)

    monkeypatch.setattr(inv, "_publish_dashboard_event", _record_publish)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    dash = await _seed_dashboard(
        name="new-board", sensor_ids=[sid_a, sid_b], notify_min_state="degraded"
    )

    await _evaluate(sid_a)
    await _evaluate(sid_a)

    assert fake.calls == []
    assert fired == []
    assert published == []
    assert await _rollup_memo(dash) is None, "no state is recorded while waiting"

    await _set_sensor_state(sid_b, "ok")
    await _evaluate(sid_b)
    assert fake.calls == []
    assert fired == []
    assert published == []
    assert await _rollup_memo(dash) == "ok"


async def _rollup_memo(dashboard_id: UUID) -> str | None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dashboard_id)
        assert row is not None
        return row.last_rollup_state


async def _record(sensor_id: UUID, state: str, evaluated_at: datetime) -> None:
    """Persist one result through the confirmation gate, as the runner does."""
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        await record_sensor_result(
            session,
            sensor_id=sensor_id,
            state=state,  # type: ignore[arg-type]
            value=7,
            evidence={"observed": 7, "bound": 10},
            evaluated_at=evaluated_at,
        )
        await session.commit()


@pytest.mark.asyncio
async def test_new_dashboard_stays_silent_until_results_are_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6008: unconfirmed healthy results keep a new Dashboard silent.

    Both Sensors need three equal results (``retry_times: 2``) before a state
    counts. Until then they count as ``unknown`` and the Dashboard folds to
    ``degraded``. The hook runs after every result. Nothing is sent at any
    point: no mail, no investigation, no event. A real failure afterwards
    still mails.
    """
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    published: list[Any] = []

    async def _record_publish(*args: Any, **kwargs: Any) -> None:
        published.append(args)

    monkeypatch.setattr(inv, "_publish_dashboard_event", _record_publish)
    await _seed_tenant()
    sid_a = await _seed_sensor(
        name="sensor-a", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    dash = await _seed_dashboard(
        name="new-board", sensor_ids=[sid_a, sid_b], notify_min_state="degraded"
    )

    start = datetime.now(UTC) - timedelta(minutes=5)
    for tick in range(3):
        for sid in (sid_a, sid_b):
            await _record(sid, "ok", start + timedelta(seconds=tick * 10))
            await _evaluate(sid)
            assert fake.calls == []
            assert fired == []
            assert published == []
        if tick < 2:
            assert await _rollup_memo(dash) is None
    assert await _rollup_memo(dash) == "ok"

    for tick in range(3, 6):
        await _record(sid_a, "critical", start + timedelta(seconds=tick * 10))
        await _evaluate(sid_a)
    assert len(fake.calls) == 1
    assert "ok -> critical" in fake.calls[0]["subject"]


@pytest.mark.asyncio
async def test_new_dashboard_mails_when_a_member_reports_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6008: a finished run that reports ``unknown`` is a failure, not a wait.

    Sensor B has one healthy result that still waits for confirmation
    (``retry_times: 2``), so it keeps the new Dashboard silent. Sensor A
    (``retry_times: 0``) then finishes runs that report ``unknown`` (as a
    timeout or a run error does). That alerts at once, and only once.
    """
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid_a = await _seed_sensor(
        name="sensor-a", last_state="unknown", evaluated=False, state_since=None
    )
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    dash = await _seed_dashboard(
        name="new-board", sensor_ids=[sid_a, sid_b], notify_min_state="degraded"
    )

    start = datetime.now(UTC) - timedelta(minutes=5)
    await _record(sid_b, "ok", start)
    await _evaluate(sid_b)
    assert fake.calls == []
    assert await _rollup_memo(dash) is None

    for tick in range(1, 3):
        await _record(sid_a, "unknown", start + timedelta(seconds=tick * 10))
        await _evaluate(sid_a)
    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert len(fired) == 1
    assert await _rollup_memo(dash) == "degraded"


@pytest.mark.asyncio
async def test_new_dashboard_with_a_failing_member_still_mails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6008: a new Dashboard over a really failing member alerts at once.

    The failing Sensor A is evaluated first while B is still unreported:
    the first state is already red, so the alert goes out. Recovery later
    still mails the all-clear.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    await _seed_dashboard(name="new-board", sensor_ids=[sid_a, sid_b])

    await _evaluate(sid_a)
    assert len(fake.calls) == 1
    assert "ok -> critical" in fake.calls[0]["subject"]

    await _set_sensor_state(sid_a, "ok")
    await _set_sensor_state(sid_b, "ok")
    await _evaluate(sid_a)
    assert len(fake.calls) == 2
    assert "critical -> ok" in fake.calls[1]["subject"]


@pytest.mark.asyncio
async def test_new_dashboard_failure_after_a_silent_first_state_mails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6008: the silent first state must not hide the first real failure."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    await _seed_dashboard(name="new-board", sensor_ids=[sid_a, sid_b])

    await _evaluate(sid_a)
    assert fake.calls == []

    await _set_sensor_state(sid_b, "critical")
    await _evaluate(sid_b)
    assert len(fake.calls) == 1
    assert "ok -> critical" in fake.calls[0]["subject"]


async def _make_overdue(sensor_id: UUID) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.next_fire_at = datetime.now(UTC) - timedelta(minutes=5)
        await session.commit()


@pytest.mark.asyncio
async def test_member_added_to_an_ok_dashboard_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a never-run member added to an ``ok`` Dashboard is not an alert."""
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    published: list[Any] = []

    async def _record_publish(*args: Any, **kwargs: Any) -> None:
        published.append(args)

    monkeypatch.setattr(inv, "_publish_dashboard_event", _record_publish)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )

    await _evaluate(sid_a)
    await _evaluate(sid_a)

    assert fake.calls == []
    assert fired == []
    assert published == []
    assert await _rollup_memo(dash) == "ok", "the stored state stays"
    assert await _member_memo(dash, sid_b) is None, "member memos stay as they are"


@pytest.mark.asyncio
async def test_member_added_to_an_ok_dashboard_waits_for_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a new member whose first results wait for confirmation sends nothing."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )

    start = datetime.now(UTC) - timedelta(minutes=5)
    for tick in range(3):
        await _record(sid_b, "ok", start + timedelta(seconds=tick * 10))
        await _evaluate(sid_b)
        assert fake.calls == []
        assert await _rollup_memo(dash) == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_state", ["degraded", "critical"])
async def test_member_added_to_an_ok_dashboard_alerts_on_a_confirmed_failure(
    monkeypatch: pytest.MonkeyPatch, bad_state: str
) -> None:
    """#6711: a new member whose first confirmed result is bad alerts at once."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )

    await _set_sensor_state(sid_b, bad_state)
    await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert f"ok -> {bad_state}" in fake.calls[0]["subject"]


@pytest.mark.asyncio
async def test_overdue_member_added_to_an_ok_dashboard_alerts_as_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a new member that never ran and is overdue alerts as ``degraded``."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )
    await _make_overdue(sid_b)

    await _evaluate(sid_a)

    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert await _rollup_memo(dash) == "degraded"


@pytest.mark.asyncio
async def test_member_added_to_an_ok_dashboard_does_not_hide_a_real_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: another member that really fails at the same time still alerts."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    await _seed_dashboard(name="old-board", sensor_ids=[sid_a, sid_b], last_rollup_state="ok")

    await _evaluate(sid_a)

    assert len(fake.calls) == 1
    assert "ok -> critical" in fake.calls[0]["subject"]


async def _make_old(sensor_id: UUID, hours: int) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(hours=hours)
        await session.commit()


@pytest.mark.asyncio
async def test_new_member_with_flipping_results_alerts_after_the_wait_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: results that never confirm end the wait at a fixed limit.

    The member runs (it is never overdue), but its results flip between
    ``degraded`` and ``critical``, so each one opens a new confirmation
    window and no state is ever confirmed. Once the fixed limit after
    ``created_at`` has passed, the Dashboard alerts, once.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )
    await _make_old(sid_b, hours=10)

    start = datetime.now(UTC) - timedelta(hours=10)
    for tick in range(40):
        state = "degraded" if tick % 2 == 0 else "critical"
        await _record(sid_b, state, start + timedelta(minutes=tick * 15))
        await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert await _rollup_memo(dash) == "degraded"


@pytest.mark.asyncio
async def test_member_with_a_confirmed_unknown_alerts_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a member that had a confirmed ``unknown`` does not wait.

    Its confirmation window is open, but it already has a confirmed state
    (``state_since`` is set), so its ``unknown`` is real.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="unknown", retry_times=2)
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )
    await _record(sid_b, "ok", datetime.now(UTC))

    await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert await _rollup_memo(dash) == "degraded"


@pytest.mark.asyncio
async def test_member_with_recorded_unknown_results_alerts_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: ``unknown`` results recorded by the runner count as a confirmed state.

    The Sensor starts as ``unknown`` and its first results are ``unknown`` too,
    so its state never changes. Recording them still sets ``state_since``, so
    a later confirmation window does not make it look like a first result.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    start = datetime.now(UTC) - timedelta(minutes=5)
    await _record(sid_b, "unknown", start)
    await _record(sid_b, "unknown", start + timedelta(seconds=10))
    await _record(sid_b, "ok", start + timedelta(seconds=20))
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )

    await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert await _rollup_memo(dash) == "degraded"


async def _make_yearly_cron(sensor_id: UUID) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(Sensor, sensor_id)
        assert row is not None
        row.cadence_kind = "cron"
        row.interval_seconds = None
        row.cron_expr = "0 0 1 1 *"
        await session.commit()


@pytest.mark.asyncio
async def test_new_member_with_a_yearly_cron_alerts_after_one_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a rare cron does not move the end of the wait far out.

    The first due time of a yearly cron can be months after ``created_at``.
    The wait counts from that time, but at most one day after ``created_at``.
    """
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", evaluated=False, state_since=None, retry_times=2
    )
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="ok",
        notify_min_state="degraded",
    )
    await _make_yearly_cron(sid_b)
    await _make_old(sid_b, hours=30)

    start = datetime.now(UTC) - timedelta(hours=5)
    for tick in range(20):
        state = "degraded" if tick % 2 == 0 else "critical"
        await _record(sid_b, state, start + timedelta(minutes=tick * 15))
        await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert "ok -> degraded" in fake.calls[0]["subject"]
    assert await _rollup_memo(dash) == "degraded"


def test_wait_limit_counts_run_time_and_runner_tick() -> None:
    """#6711: each step of the confirmation window adds the run time limit and a tick."""
    created = datetime(2026, 8, 4, 12, 0, 0, tzinfo=UTC)
    sensor = Sensor(
        cadence_kind="interval",
        interval_seconds=60,
        cron_expr=None,
        timezone="UTC",
        next_fire_at=None,
        retry_times=5,
        retry_backoff_seconds=10,
        created_at=created,
    )
    from meho_backplane.checks import runner as checks_runner

    tick = checks_runner.TICK_INTERVAL_SECONDS
    step = 10 + inv._RUN_TIME_LIMIT_SECONDS + tick
    limit = created + timedelta(seconds=60 + 6 * step + inv._STALE_GRACE_SECONDS)

    assert not inv._wait_is_over(sensor, created + timedelta(seconds=60 + 6 * 10 + 61))
    assert not inv._wait_is_over(sensor, limit)
    assert inv._wait_is_over(sensor, limit + timedelta(seconds=1))


def test_run_time_limit_matches_the_runner() -> None:
    """The wait uses the same run time limit as the check runner."""
    from meho_backplane.checks import runner

    assert inv._RUN_TIME_LIMIT_SECONDS == runner._EVAL_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_first_unknown_result_keeps_the_hold_of_an_old_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: a first ``unknown`` result does not start a ``for_seconds`` hold again.

    An old member reported only ``unknown`` and has no ``state_since``. Its
    next ``unknown`` result sets ``state_since`` to ``created_at``, so the
    hold has long passed and the ``degraded`` Dashboard stays as it is: no
    all-clear mail, and later no new alert.
    """
    fake = _install_transport(monkeypatch)
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(
        name="sensor-b", last_state="unknown", state_since=None, for_seconds=600
    )
    await _make_old(sid_b, hours=10)
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="degraded",
        notify_min_state="degraded",
    )
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        link = await session.get(CheckDashboardSensor, (dash, sid_b))
        assert link is not None
        link.last_member_state = "degraded"
        await session.commit()

    await _record(sid_b, "unknown", datetime.now(UTC))
    await _evaluate(sid_b)

    assert fake.calls == []
    assert fired == []
    assert await _rollup_memo(dash) == "degraded"


@pytest.mark.asyncio
async def test_member_added_to_a_degraded_dashboard_keeps_member_memos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6711: during the wait on a ``degraded`` Dashboard, member memos stay as they are."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="ok")
    sid_b = await _seed_sensor(name="sensor-b", last_state="ok", evaluated=False, state_since=None)
    dash = await _seed_dashboard(
        name="old-board",
        sensor_ids=[sid_a, sid_b],
        last_rollup_state="degraded",
        notify_min_state="degraded",
    )
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        link = await session.get(CheckDashboardSensor, (dash, sid_a))
        assert link is not None
        link.last_member_state = "degraded"
        await session.commit()

    await _evaluate(sid_a)

    assert fake.calls == []
    assert await _rollup_memo(dash) == "degraded"
    assert await _member_memo(dash, sid_a) == "degraded", "the old member memo stays"
    assert await _member_memo(dash, sid_b) is None, "the new member memo stays"


@pytest.mark.asyncio
async def test_member_recovery_on_a_red_dashboard_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member recovering while the Dashboard stays red is memoised, not mailed."""
    fake = _install_transport(monkeypatch)
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **_: None)
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical")
    dash = await _seed_dashboard(name="prod-health", sensor_ids=[sid_a, sid_b])
    await _evaluate(sid_a)
    assert len(fake.calls) == 1

    await _set_sensor_state(sid_b, "ok")
    await _evaluate(sid_b)

    assert len(fake.calls) == 1
    assert await _member_memo(dash, sid_b) == "ok"


# ---------------------------------------------------------------------------
# Finding mail (#2721)
# ---------------------------------------------------------------------------


def _finding(
    *,
    verdict: str = "actionable",
    summary: str = "Datastore ds-01 is 98% full.",
    evidence: tuple[str, ...] = ("capacity 98%",),
    action: str | None = "Reclaim thin-provisioned space.",
    email: str | None = "oncall@example.com",
    name: str = "prod-health",
) -> FindingNotice:
    return FindingNotice(
        dashboard_id=uuid4(),
        dashboard_name=name,
        run_id=uuid4(),
        verdict=verdict,
        summary=summary,
        evidence=evidence,
        recommended_action=action,
        recipient=email,
    )


@pytest.mark.asyncio
async def test_finding_mail_carries_verdict_summary_and_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mail names the verdict, the summary, the run, and the action."""
    fake = _install_transport(monkeypatch)
    notice = _finding()

    await notify_finding(notice)

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["to"] == ["oncall@example.com"]
    assert call["subject"] == "[MEHO] investigation actionable: prod-health"
    body = call["body"]
    assert "Datastore ds-01 is 98% full." in body
    assert str(notice.run_id) in body
    assert "capacity 98%" in body
    assert "Reclaim thin-provisioned space." in body
    # The advisory-only disclaimer rides with the action, not without it.
    assert "diagnose-only" in body


@pytest.mark.asyncio
async def test_finding_mail_fans_out_to_every_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The finding mail fans out to the same recipient list as the transition (#2764)."""
    fake = _install_transport(monkeypatch)
    await notify_finding(_finding(email="oncall@example.com,team@example.com"))
    assert len(fake.calls) == 1
    assert fake.calls[0]["to"] == ["oncall@example.com", "team@example.com"]


@pytest.mark.asyncio
async def test_finding_mail_drops_only_the_refused_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused finding recipient drops only itself; the rest still get mailed (#2764)."""
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_finding(_finding(email="oncall@example.com,stranger@blocked.test"))
    assert fake.calls[0]["to"] == ["oncall@example.com"]
    refused = [e for e in logs if e["event"] == "checks_notify_recipient_refused"]
    assert len(refused) == 1
    assert refused[0]["recipient"] == "stranger@blocked.test"


@pytest.mark.asyncio
async def test_finding_mail_all_recipients_refused_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finding whose every recipient is refused sends nothing, warn-logged (#2764)."""
    fake = _install_transport(monkeypatch)
    with capture_logs() as logs:
        await notify_finding(_finding(email="a@blocked.test,b@blocked.test"))
    assert fake.calls == []
    assert any(e["event"] == "checks_finding_email_no_allowed_recipients" for e in logs)


@pytest.mark.asyncio
async def test_finding_mail_without_action_omits_the_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benign finding renders no recommended-action section."""
    fake = _install_transport(monkeypatch)

    await notify_finding(_finding(verdict="benign", action=None))

    body = fake.calls[0]["body"]
    assert "## Recommended action" not in body
    assert "## Summary" in body


@pytest.mark.asyncio
async def test_finding_mail_is_skipped_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No recipient -> no send, one structured skip log."""
    fake = _install_transport(monkeypatch)

    with capture_logs() as logs:
        await notify_finding(_finding(email=None))

    assert fake.calls == []
    assert any(e["event"] == "checks_finding_email_skipped_unconfigured" for e in logs)


@pytest.mark.asyncio
async def test_finding_mail_refusal_is_logged_with_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``sent=False`` transport result surfaces the transport's reason code."""
    _install_transport(
        monkeypatch,
        result=MailSendResult(sent=False, reason="not_in_recipient_allowlist"),
    )

    with capture_logs() as logs:
        await notify_finding(_finding())

    failed = [e for e in logs if e["event"] == "checks_finding_email_failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == "not_in_recipient_allowlist"


@pytest.mark.asyncio
async def test_finding_mail_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising transport is swallowed -- the investigation seam sees nothing."""
    _install_transport(monkeypatch, exc=RuntimeError("MTA down"))

    with capture_logs() as logs:
        await notify_finding(_finding())

    failed = [e for e in logs if e["event"] == "checks_finding_email_failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == "unexpected_error"


@pytest.mark.asyncio
async def test_finding_subject_folds_control_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newline-bearing Dashboard name cannot inject an SMTP header."""
    fake = _install_transport(monkeypatch)

    await notify_finding(_finding(name="prod\r\nBcc: attacker@evil.test"))

    subject = fake.calls[0]["subject"]
    assert "\r" not in subject and "\n" not in subject
    assert "Bcc: attacker@evil.test" in subject, "the text survives, folded to one line"


@pytest.mark.asyncio
async def test_finding_mail_bounds_a_runaway_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ChecksFinding`` fields are model output with no schema bound; the mail bounds them."""
    fake = _install_transport(monkeypatch)
    evidence = tuple(f"line-{i}" for i in range(notify._MAX_EVIDENCE_LINES + 5))

    await notify_finding(_finding(summary="x" * 12_000, evidence=evidence))

    body = fake.calls[0]["body"]
    assert "x" * (notify._MAX_FINDING_CHARS + 1) not in body
    assert body.count("\n- line-") == notify._MAX_EVIDENCE_LINES
    assert "5 further line(s) not shown." in body


@pytest.mark.asyncio
async def test_finding_mail_has_no_state_floor_and_no_flap_window(
    monkeypatch: pytest.MonkeyPatch,
    suppression_store: _FakeSuppressionStore,
) -> None:
    """The #2732 decision, pinned: finding mail gates on ``notify_email`` alone.

    ``notify_min_state`` is a floor over a transition *edge* and a finding
    is not an edge; the investigator's fire gate is the volume control. So
    a finding about a Dashboard whose ``degraded`` incident never reached
    the default ``critical`` transition floor still mails, and repeated
    findings are not flap-suppressed -- no Valkey key is ever touched.
    """
    fake = _install_transport(monkeypatch)
    dash = uuid4()

    for _ in range(2):
        await notify_finding(
            FindingNotice(
                dashboard_id=dash,
                dashboard_name="prod-health",
                run_id=uuid4(),
                verdict="actionable",
                summary="Sensor degraded below the paging floor.",
                evidence=(),
                recommended_action=None,
                recipient="oncall@example.com",
            )
        )

    assert len(fake.calls) == 2, "no floor and no window applies to finding mail"
    assert suppression_store.set_calls == []
    assert suppression_store.deleted == []


@pytest.mark.asyncio
async def test_finding_send_is_scheduled_off_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``schedule_finding_notification`` returns before the send completes."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow(*, to: list[str], subject: str, body: str) -> MailSendResult:
        started.set()
        await release.wait()
        return MailSendResult(sent=True)

    monkeypatch.setattr(notify, "send_email", _slow)

    notify.schedule_finding_notification(_finding())
    await started.wait()  # the caller already returned; the send is in flight
    release.set()
    await notify._await_pending_notifications()

    assert set() == notify._NOTIFICATIONS or all(t.done() for t in notify._NOTIFICATIONS)
