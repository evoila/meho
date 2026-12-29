# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Projection + shared helpers for the ``/ui/checks`` console surface (#2506).

The list / detail handlers project
:class:`~meho_backplane.checks.schemas.SensorRead` /
:class:`~meho_backplane.checks.dashboard_schemas.DashboardDetail` into the
flat dict shape the templates read. Keeping the projection here (not in the
route modules) makes the row-to-view mapping unit-testable without a FastAPI
request fixture and shares one badge vocabulary across the list + detail
pages.

UTC coercion mirrors the scheduler surface: ``DateTime(timezone=True)``
columns round-trip naive on the SQLite test driver and aware on PG, and the
templates do ``now_utc - ts`` arithmetic, so every timestamp is coerced to
tz-aware UTC before it reaches a template.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from meho_backplane.checks.auth_park import AUTH_PARK_REASON
from meho_backplane.checks.dashboard_schemas import (
    DashboardDetail,
    DashboardMemberView,
)
from meho_backplane.checks.schemas import SensorRead
from meho_backplane.checks.sensor_pause import PAUSED_BY_OPERATOR
from meho_backplane.db.timestamps import as_utc
from meho_backplane.ui.routes.scheduler.cadence import describe_cron, describe_interval

__all__ = [
    "cadence_label",
    "failed_call_line",
    "project_detail",
    "project_sensor_to_row",
    "state_badge_class",
]


#: DaisyUI badge modifier per five-state value. ``ok`` is healthy (success),
#: ``degraded`` is the middle warning, ``critical`` is the worst (error);
#: ``unknown`` (stale / never-read) and ``skip`` (unreachable-by-design) are
#: muted so a first-class non-failing state never reads as an alarm. Unknown
#: values fall through to the neutral ghost badge so a future state never
#: renders unstyled.
_STATE_BADGE: Final[dict[str, str]] = {
    "ok": "badge-success",
    "degraded": "badge-warning",
    "critical": "badge-error",
    "unknown": "badge-ghost",
    "skip": "badge-outline",
}


def state_badge_class(state: str) -> str:
    """Return the DaisyUI badge modifier class for a five-state value."""
    return _STATE_BADGE.get(state, "badge-ghost")


def failed_call_line(evidence: Mapping[str, object] | None) -> str | None:
    """One plain line about the call of a failed check run, or ``None``.

    The runner stores the HTTP status of a call that got an HTTP answer,
    and the phase of a call that got none.
    """
    if not evidence or evidence.get("reason") != "dispatch_not_ok":
        return None
    status = evidence.get("http_status")
    phase = evidence.get("phase")
    if isinstance(status, int):
        return f"Call failed: HTTP {status}"
    if isinstance(phase, str):
        return f"Call failed with no answer, at: {phase}"
    return None


#: Plain words for each Sensor pause reason.
_PAUSE_REASON_LABEL: Final[dict[str, str]] = {
    AUTH_PARK_REASON: "paused by MEHO after refused sign-ins",
    PAUSED_BY_OPERATOR: "paused by operator",
}


def _pause_reason_label(status: str, reason: str | None) -> str | None:
    if status != "paused" or not reason:
        return None
    if reason in _PAUSE_REASON_LABEL:
        return _PAUSE_REASON_LABEL[reason]
    if reason.startswith("invalid_cadence:"):
        return "paused by MEHO: invalid schedule"
    return "paused by MEHO"


def cadence_label(sensor: SensorRead) -> str:
    """How often a Sensor runs, in words; for a rare cron shape its expression."""
    kind = sensor.cadence_kind.value
    if kind == "interval" and sensor.interval_seconds is not None:
        return describe_interval(sensor.interval_seconds)
    if kind == "cron" and sensor.cron_expr:
        return f"{describe_cron(sensor.cron_expr) or sensor.cron_expr} ({sensor.timezone})"
    return kind


def project_sensor_to_row(sensor: SensorRead) -> dict[str, object]:
    """Project one Sensor into the flat dict the template reads.

    ``target_label`` is the target's detected product and version, and
    ``fit_warning`` the plain warning when the connector does not fit them
    (both from ``connector_fit``).
    """
    fit = sensor.connector_fit
    name = (sensor.target or {}).get("name")
    label = " ".join(p for p in (fit.target_product, fit.target_version) if p) if fit else ""
    return {
        "id": str(sensor.id),
        "name": sensor.name,
        "connector_id": sensor.connector_id,
        "op_id": sensor.op_id,
        "target_name": name if isinstance(name, str) else None,
        "target_label": label or None,
        "fit_warning": fit.warning if fit is not None else None,
        "status": sensor.status.value,
        "pause_reason": _pause_reason_label(sensor.status.value, sensor.status_reason),
        "cadence_label": cadence_label(sensor),
        "last_value": sensor.last_value,
        "failed_call": failed_call_line(sensor.last_evidence),
        "last_evaluated_at": as_utc(sensor.last_evaluated_at),
        "state_since": as_utc(sensor.state_since),
    }


def _project_member(member: DashboardMemberView) -> dict[str, object]:
    """Project one member row for the detail table."""
    return {
        "sensor_id": str(member.sensor_id),
        "name": member.name,
        "connector_id": member.connector_id,
        "op_id": member.op_id,
        "runner_name": member.runner_name,
        "raw_state": member.raw_state,
        "raw_state_badge": state_badge_class(member.raw_state),
        "effective_state": member.effective_state,
        "effective_state_badge": state_badge_class(member.effective_state),
        "pending": member.pending,
        "severity": member.severity.value,
        "for_seconds": member.for_seconds,
        "status": member.status.value,
        "status_reason": member.status_reason,
        "pause_reason": _pause_reason_label(member.status.value, member.status_reason),
        "state_since": as_utc(member.state_since),
        "last_value": member.last_value,
        "last_evidence": member.last_evidence,
        "failed_call": failed_call_line(member.last_evidence),
        "last_evaluated_at": as_utc(member.last_evaluated_at),
        "next_fire_at": as_utc(member.next_fire_at),
        "acknowledgement": _project_acknowledgement(member),
    }


#: Plain words for each acknowledgement reason (#4128).
_ACK_REASON_LABEL: Final[dict[str, str]] = {
    "accepted_risk": "accepted risk",
    "fix_planned": "fix planned",
    "false_alarm": "false alarm",
}


def _project_acknowledgement(member: DashboardMemberView) -> dict[str, object] | None:
    """Who acknowledged the member, until when and why; ``None`` when nobody did."""
    ack = member.acknowledgement
    if ack is None:
        return None
    return {
        "by": ack.created_by_sub,
        "until": as_utc(ack.expires_at),
        "reason": _ACK_REASON_LABEL.get(ack.reason, ack.reason),
        "note": ack.note,
    }


def project_detail(detail: DashboardDetail) -> dict[str, object]:
    """Project a Dashboard detail (+ its members) into the template context."""
    return {
        "id": str(detail.id),
        "name": detail.name,
        "description": detail.description,
        "member_count": detail.member_count,
        "state": detail.state,
        "state_badge": state_badge_class(detail.state),
        "no_answer_state": detail.no_answer_state,
        "last_mail_at": as_utc(detail.last_mail_at),
        "last_mail_sent": detail.last_mail_sent,
        "last_mail_reason": detail.last_mail_reason,
        "created_by_sub": detail.created_by_sub,
        "created_at": as_utc(detail.created_at),
        "updated_at": as_utc(detail.updated_at),
        "members": [_project_member(m) for m in detail.members],
    }
