# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Made-up rows for the pages of the Automation workspace.

Used by the behaviour tests (``automation_hub_browser.py``) and by the visual check
(``visual_hygiene_browser.py``): many Sensors in every state, long names, failed
calls, dashboards, runbooks, schedules, triggers and event sources.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta

from meho_backplane.db.models import (
    AgentDefinition,
    CheckDashboard,
    CheckDashboardSensor,
    EventSource,
    RunbookTemplate,
    ScheduledTrigger,
    Sensor,
)

_ADMIN = "made-up-admin"
#: Name, connector, operation, state, last value.
_CHECKS = (
    (
        "Disk space of the backup store",
        "backup-rest-12.x",
        "GET:/api/v1/repositories",
        "critical",
        4,
    ),
    (
        "Certificate of the customer portal for all sites of the northern region expires soon",
        "certificates-rest-2.x",
        "GET:/api/v2/certificates/{certificate_id}/chain/validity-and-revocation",
        "degraded",
        {"days_left": 12, "issuer": "Example Intermediate CA 3", "serial": "0f3a" * 12},
    ),
    ("Failed logins per hour", "logs-rest-9.x", "POST:/api/v2/events/aggregated", "ok", 17),
    ("Cluster nodes ready", "k8s-1.x", "k8s.node.list", "ok", True),
    ("Replication lag of the main database", "sql-typed-1.x", "sql.query.run", "ok", 0.42),
    ("Time difference to the NTP server", "net-typed-1.x", "net.ntp.query", "ok", None),
)
_SITES = ("Frankfurt", "Vienna", "Sarajevo", "Zurich", "Graz", "Linz", "Bern", "Bonn", "Ulm")


def row_id(tenant: uuid.UUID, name: str) -> uuid.UUID:
    return uuid.uuid5(tenant, name)


def _sensor(tenant: uuid.UUID, now: datetime, number: int, site: str) -> Sensor:
    name, connector, op_id, state, value = _CHECKS[number % len(_CHECKS)]
    paused = number % 17 == 5
    # The second one ran two days ago for the last time: its "ok" is not of now.
    late = timedelta(days=2) if number == 8 else timedelta(0)
    failed = number % 11 == 3
    return Sensor(
        id=row_id(tenant, f"sensor-{number}"),
        tenant_id=tenant,
        name=f"{name}, {site}" if number >= len(_CHECKS) else name,
        connector_id=connector,
        op_id=op_id,
        params={},
        assertion={"select": {"path": "$.count"}, "compare": {"type": "truthy"}},
        status="paused" if paused else "active",
        cadence_kind="cron" if number % 4 == 3 else "interval",
        interval_seconds=None if number % 4 == 3 else 300,
        cron_expr="0 6 * * 1-5" if number % 4 == 3 else None,
        timezone="UTC",
        next_fire_at=now + timedelta(minutes=4) - late,
        severity="critical",
        for_seconds=0,
        last_state="unknown" if failed else state,
        last_value=None if failed else value,
        last_evidence=(
            {"reason": "dispatch_not_ok", "dispatch_status": "error", "http_status": 503}
            if failed
            else {"observed": value}
        ),
        last_evaluated_at=now - timedelta(minutes=1) - late,
        state_since=now - timedelta(hours=number + 1),
        identity_sub="__sensor__",
        created_by_sub=_ADMIN,
    )


def _schedules(tenant: uuid.UUID, now: datetime, agent: uuid.UUID) -> Iterator[ScheduledTrigger]:
    rows: tuple[dict[str, object], ...] = (
        {"kind": "cron", "cron_expr": "0 6 * * 1,2,3,4,5", "timezone": "Europe/Vienna"},
        {"kind": "cron", "cron_expr": "*/15 * * * *", "work_ref": "gh:example/ops#3100"},
        {"kind": "cron", "cron_expr": "10-50/7 8-18 1,15 * *", "skip_count": 3},
        {"kind": "one_off", "fire_at": now + timedelta(days=3)},
        {"kind": "one_off", "fire_at": now - timedelta(days=3), "status": "fired"},
        {
            "kind": "event",
            "event_filter": {
                "source": {"kind": "sensor", "id": str(row_id(tenant, "sensor-0"))},
                "worsening": True,
            },
        },
        {
            "kind": "event",
            "event_filter": {"source": {"kind": "dashboard"}},
            "status": "cancelled",
        },
        {"kind": "event", "event_filter": {"type": "connector.fingerprint.changed"}},
    )
    for number, row in enumerate(rows):
        timed = row["kind"] != "event" and row.get("status", "active") == "active"
        yield ScheduledTrigger(
            **{
                "id": row_id(tenant, f"trigger-{number}"),
                "tenant_id": tenant,
                "agent_definition_id": agent,
                "timezone": "UTC",
                "inputs": {"prompt": "Look at it."},
                "next_fire_at": now + timedelta(hours=number + 1) if timed else None,
                "last_fired_at": now - timedelta(hours=number + 1) if number % 2 else None,
                "last_skip_reason": "the last run is not done" if row.get("skip_count") else None,
                "created_by_sub": _ADMIN,
                "created_at": now - timedelta(minutes=number),
            }
            | row
        )


def first_rows(tenant: uuid.UUID, word: str, now: datetime) -> list[object]:
    """What the other rows point at; flush them first."""
    rows: list[object] = [
        AgentDefinition(
            id=row_id(tenant, "agent"),
            tenant_id=tenant,
            name=f"{word}-morning-check",
            identity_ref="__scheduler__",
            model_tier="standard",
            system_prompt="Made up.",
            turn_budget=5,
            created_by_sub=_ADMIN,
        )
    ]
    rows += [_sensor(tenant, now, n, _SITES[n // 6 % len(_SITES)]) for n in range(54)]
    rows += [
        CheckDashboard(
            id=row_id(tenant, f"dashboard-{number}"),
            tenant_id=tenant,
            name=f"{word} {site}" if number else f"{word} everything that customers use every day",
            description="Storage, certificates and logins of one site. "
            * (3 if number == 0 else 1),
            notify_min_state="critical",
            created_by_sub=_ADMIN,
        )
        for number, site in enumerate((*_SITES, "Test"))
    ]
    return rows


def other_rows(tenant: uuid.UUID, word: str, now: datetime) -> list[object]:
    """The members of the dashboards, the schedules, the event sources and the runbooks."""
    rows: list[object] = [
        CheckDashboardSensor(
            dashboard_id=row_id(tenant, f"dashboard-{dashboard}"),
            sensor_id=row_id(tenant, f"sensor-{number}"),
        )
        for number in range(48)
        for dashboard in {number // 6, 0 if number % 2 else number // 6}
    ]
    # One Sensor is on five dashboards: its cell says "and 2 more".
    rows += [
        CheckDashboardSensor(
            dashboard_id=row_id(tenant, f"dashboard-{dashboard}"),
            sensor_id=row_id(tenant, "sensor-0"),
        )
        for dashboard in range(1, 5)
    ]
    rows += _schedules(tenant, now, row_id(tenant, "agent"))
    rows += [
        EventSource(
            tenant_id=tenant,
            name=name,
            slug=f"{word}-{slug}",
            kind="generic-json",
            auth_strategy="hmac-sha256",
            created_by_sub=_ADMIN,
        )
        for name, slug in (
            ("Alerts of the monitoring", "alerts"),
            ("Ticket system of the customer, all queues of the northern region", "tickets-north"),
        )
    ]
    rows += [
        RunbookTemplate(
            tenant_id=tenant,
            slug=f"{word}-{slug}",
            version=version,
            title=title,
            description="Made up.",
            status=status,
            created_by=_ADMIN,
            edited_by=_ADMIN,
            steps=[
                {
                    "id": "look",
                    "title": "Look",
                    "body": "Look at it.",
                    "type": "manual",
                    "verify": {"type": "confirm", "prompt": "Done?"},
                }
            ],
        )
        for slug, title, status, version in (
            ("restart-web", "Restart the web servers one after the other", "published", 4),
            ("renew-certificate", "Renew the certificate of the customer portal", "draft", 1),
            ("old-failover", "Move the database to the second site by hand", "deprecated", 2),
        )
    ]
    return rows
