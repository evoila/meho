# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the scheduler UI view-projection helpers (Task #1826).

These cover the pure functions in
:mod:`meho_backplane.ui.routes.scheduler.views` without a FastAPI request
fixture: the status badge mapping, the schedule summary, and the agent-name
map projection. The UTC helper is tested in ``tests/test_db_timestamps.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from meho_backplane.db.models import (
    ScheduledTriggerInFlightPolicy,
    ScheduledTriggerKind,
    ScheduledTriggerStatus,
)
from meho_backplane.scheduler.schemas import ScheduledTriggerRead
from meho_backplane.ui.routes.scheduler.views import (
    project_trigger_to_view,
    status_badge_class,
)

_AGENT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _read(
    *,
    kind: ScheduledTriggerKind = ScheduledTriggerKind.CRON,
    cron_expr: str | None = "*/15 * * * *",
    fire_at: datetime | None = None,
    status: ScheduledTriggerStatus = ScheduledTriggerStatus.ACTIVE,
    next_fire_at: datetime | None = None,
    work_ref: str | None = None,
    skip_count: int = 0,
    last_skip_reason: str | None = None,
    last_skipped_at: datetime | None = None,
) -> ScheduledTriggerRead:
    now = datetime(2026, 6, 18, 12, 0, tzinfo=UTC)
    return ScheduledTriggerRead(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_definition_id=_AGENT_ID,
        kind=kind,
        cron_expr=cron_expr,
        timezone="UTC",
        fire_at=fire_at,
        event_filter=None,
        status=status,
        in_flight_policy=ScheduledTriggerInFlightPolicy.FAIL_INTO_AUDIT,
        next_fire_at=next_fire_at,
        last_fired_at=None,
        last_skip_reason=last_skip_reason,
        last_skipped_at=last_skipped_at,
        skip_count=skip_count,
        inputs=None,
        identity_sub="__scheduler__",
        created_by_sub="op-admin",
        work_ref=work_ref,
        created_at=now,
        updated_at=now,
    )


def test_status_badge_mapping() -> None:
    """Each status maps to a distinct DaisyUI badge; unknown falls back to ghost."""
    assert status_badge_class("active") == "badge-success"
    assert status_badge_class("paused") == "badge-warning"
    assert status_badge_class("fired") == "badge-info"
    assert status_badge_class("cancelled") == "badge-ghost"
    assert status_badge_class("future-state") == "badge-ghost"


def test_project_cron_trigger_summary() -> None:
    """A cron trigger says its schedule in words, and keeps its expression."""
    view = project_trigger_to_view(
        _read(kind=ScheduledTriggerKind.CRON, cron_expr="0 9 * * *"),
        agent_names={_AGENT_ID: "nightly"},
    )
    assert view["schedule_words"] == "Every day at 09:00"
    assert view["cron_expr"] == "0 9 * * *"
    assert view["agent_name"] == "nightly"
    assert view["status_badge"] == "badge-success"


def test_project_one_off_trigger_summary() -> None:
    """A one-off trigger says its moment to the minute, in UTC."""
    fire = datetime(2026, 7, 1, 9, 30, tzinfo=UTC)
    view = project_trigger_to_view(
        _read(
            kind=ScheduledTriggerKind.ONE_OFF,
            cron_expr=None,
            fire_at=fire,
        ),
        agent_names={},
    )
    assert view["schedule_words"] == "Once, 2026-07-01 09:30 UTC"
    # No name in the map -> short-id fallback.
    assert str(view["agent_name"]).endswith("…")


def test_project_coerces_naive_next_fire() -> None:
    """A naive next_fire_at coerces to UTC-aware so the relative-time macro is safe."""
    naive_next = datetime(2026, 6, 18, 13, 0)
    view = project_trigger_to_view(
        _read(next_fire_at=naive_next),
        agent_names={_AGENT_ID: "nightly"},
    )
    next_fire = view["next_fire_at"]
    assert isinstance(next_fire, datetime)
    assert next_fire.tzinfo is UTC


def test_project_surfaces_skip_state() -> None:
    """The projection carries skip_count + last_skip_reason for the list badge (#2327)."""
    view = project_trigger_to_view(
        _read(skip_count=4, last_skip_reason="credentials_unresolved"),
        agent_names={_AGENT_ID: "nightly"},
    )
    assert view["skip_count"] == 4
    assert view["last_skip_reason"] == "credentials_unresolved"


def test_project_healthy_trigger_has_zero_skip_count() -> None:
    """A never-skipped trigger projects skip_count 0 and no reason."""
    view = project_trigger_to_view(_read(), agent_names={_AGENT_ID: "nightly"})
    assert view["skip_count"] == 0
    assert view["last_skip_reason"] is None
