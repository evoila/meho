# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Projection + shared helpers for the scheduler UI surface (Task #1826).

The list / detail handlers project
:class:`~meho_backplane.scheduler.schemas.ScheduledTriggerRead` rows into
the flat dict shape the templates read. Keeping the projection here (not
in the route modules) means the row-to-view mapping is unit-testable
without a FastAPI request fixture and the same shape feeds both the
list rows and the detail page.

UTC coercion
------------

``ScheduledTriggerRead`` carries several ``DateTime(timezone=True)``
columns (``next_fire_at`` / ``last_fired_at`` / ``fire_at`` /
``created_at`` / ``updated_at``). On PostgreSQL the ORM round-trips
them tz-aware; on the SQLite ``aiosqlite`` test driver they come back
naive (the chassis fixture leaves ``detect_types`` unset). The list
template's ``_relative_time`` macro does ``now_utc - ts`` arithmetic,
which raises ``TypeError: can't subtract offset-naive and offset-aware
datetimes`` on a naive value. :func:`~meho_backplane.db.timestamps.as_utc` normalises every
timestamp before it reaches the template -- the same shape the
connectors list view applies (#873).
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Final

from meho_backplane.db.timestamps import as_utc
from meho_backplane.scheduler.schemas import ScheduledTriggerRead
from meho_backplane.ui.formatters import format_utc
from meho_backplane.ui.routes.scheduler.cadence import describe_cron

__all__ = [
    "KIND_LABELS",
    "KindFilterValue",
    "StatusFilterValue",
    "project_trigger_to_view",
    "schedule_words",
    "status_badge_class",
]


class KindFilterValue(StrEnum):
    """Closed enum of the trigger ``kind`` values exposed in the filter URL.

    Mirrors the wire-level :data:`~meho_backplane.scheduler.schemas.KindFilter`
    literal (``cron`` / ``one_off`` / ``event``). The ``str`` mixin keeps
    the template's ``{{ kind_filter }}`` rendering + ``selected`` matching
    stable, and an out-of-enum value fails Pydantic validation at the HTTP
    boundary with a 422 rather than silently filtering nothing.
    """

    CRON = "cron"
    ONE_OFF = "one_off"
    EVENT = "event"


class StatusFilterValue(StrEnum):
    """Closed enum of the trigger ``status`` values exposed in the filter URL.

    Mirrors :data:`~meho_backplane.scheduler.schemas.StatusFilter`.
    """

    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    FIRED = "fired"


#: DaisyUI badge modifier per status -- ``active`` is the live healthy
#: state (success), ``paused`` is operator-suspended (warning), ``fired``
#: is the terminal one-off completion (info), ``cancelled`` is the
#: terminal operator stop (ghost/muted). Unknown values fall through to
#: the neutral ghost badge so a future status never renders unstyled.
_STATUS_BADGE: Final[dict[str, str]] = {
    StatusFilterValue.ACTIVE.value: "badge-success",
    StatusFilterValue.PAUSED.value: "badge-warning",
    StatusFilterValue.FIRED.value: "badge-info",
    StatusFilterValue.CANCELLED.value: "badge-ghost",
}


#: The filter value -> what the page calls it.
KIND_LABELS: Final[dict[str, str]] = {
    KindFilterValue.CRON.value: "On a schedule",
    KindFilterValue.ONE_OFF.value: "Once",
    KindFilterValue.EVENT.value: "On an event",
}


def status_badge_class(status_value: str) -> str:
    """Return the DaisyUI badge modifier class for a trigger status."""
    return _STATUS_BADGE.get(status_value, "badge-ghost")


def schedule_words(trigger: ScheduledTriggerRead, *, starts_on: str | None = None) -> str:
    """When the trigger runs, in words.

    *starts_on* names the Sensor or Dashboard of an event trigger. Without it the
    trigger has its own event filter, which the detail page shows.
    """
    if trigger.cron_expr is not None:
        return describe_cron(trigger.cron_expr) or "Custom schedule"
    if trigger.fire_at is not None:
        return f"Once, {format_utc(trigger.fire_at)}"
    return f"On a change of {starts_on}" if starts_on else "On a matching event"


def project_trigger_to_view(
    trigger: ScheduledTriggerRead,
    *,
    agent_names: dict[uuid.UUID, str],
    starts_on: str | None = None,
) -> dict[str, object]:
    """Project one trigger row into the flat dict the templates read.

    *agent_names* maps ``agent_definition_id`` -> the resolved
    definition name (looked up once per page render by the handler). A
    missing id (definition deleted after the trigger was created) falls
    back to the short id prefix so the row still renders meaningfully.
    """
    agent_name = agent_names.get(trigger.agent_definition_id)
    return {
        "id": str(trigger.id),
        "kind": trigger.kind.value,
        "status": trigger.status.value,
        "status_badge": status_badge_class(trigger.status.value),
        "schedule_words": schedule_words(trigger, starts_on=starts_on),
        "cron_expr": trigger.cron_expr,
        "timezone": trigger.timezone,
        "next_fire_at": as_utc(trigger.next_fire_at),
        "last_fired_at": as_utc(trigger.last_fired_at),
        # Skip-state projection (#2327): a non-zero count drives a warning
        # badge next to the status so a silently-skipping 'active' trigger
        # no longer reads as healthy at a glance in the list.
        "skip_count": trigger.skip_count,
        "last_skip_reason": trigger.last_skip_reason,
        "agent_name": agent_name or f"{str(trigger.agent_definition_id)[:8]}…",
        "agent_definition_id": str(trigger.agent_definition_id),
        "work_ref": trigger.work_ref,
    }
