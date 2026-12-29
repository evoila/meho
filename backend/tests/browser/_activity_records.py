# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Made-up records of the Activity pages, for the browser tests.

Two operations with every kind of field, with long names and long texts, a target
for them, and audit rows of three days. One row is a failed run with a trace. The
announcements of the live feed come as the text of its stream.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from meho_backplane.broadcast.agent_events import AgentAnnouncementEvent
from meho_backplane.db.models import AuditEventClass, AuditLog, EndpointDescriptor, Target
from meho_backplane.flight_recorder import SpanInput, record_trace

CONNECTOR = "gh-rest-3"
RUN_OP = "POST:/orgs/{organisation}/virtual-machine-templates/{template}/deployments"
DELETE_OP = "DELETE:/orgs/{organisation}/virtual-machine-templates/{template}"
SECRET = "made-up-secret-9a3d"
RUN_OP_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
DELETE_OP_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
FAILED_ROW_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")

_ORG = {
    "type": "string",
    "description": "The organisation that owns the template",
    "x-meho-param-loc": "path",
}
_TEMPLATE = {
    "type": "string",
    "description": "The name of the template",
    "examples": ["ubuntu-24.04-hardened"],
    "x-meho-param-loc": "path",
}
RUN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["organisation", "template", "body"],
    "properties": {
        "organisation": _ORG,
        "template": _TEMPLATE,
        "dry_run": {"type": "boolean", "default": False, "x-meho-param-loc": "query"},
        "body": {
            "type": "object",
            "x-meho-param-loc": "body",
            "description": "The new machine",
            "required": ["name", "size", "admin_password"],
            "properties": {
                "name": {"type": "string", "maxLength": 63},
                "size": {"type": "string", "enum": ["small", "medium", "large"]},
                "cpu_count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 64,
                    "default": 2,
                    "description": "Virtual processors. The cluster refuses more than the largest "
                    "host has, and a change later needs a restart of the machine.",
                },
                "admin_password": {"type": "string", "description": "For the first sign-in"},
                # Only the mark says that this number is a secret.
                "unlock_code": {"type": "integer", "writeOnly": True},
                "networks": {"type": "array", "items": {"type": "string"}},
                "roles": {"type": "array", "items": {"enum": ["web", "database", "backup"]}},
                "cloud_init_user_data_with_a_very_long_parameter_name_from_the_vendor": {
                    "type": "string"
                },
                "metadata": {"type": "object"},
            },
        },
    },
}


def _operation(row_id: uuid.UUID, op_id: str, **values: Any) -> EndpointDescriptor:
    method, path = op_id.split(":", 1)
    return EndpointDescriptor(
        id=row_id,
        tenant_id=None,
        product="gh",
        version="3",
        impl_id="gh-rest",
        op_id=op_id,
        source_kind="ingested",
        method=method,
        path=path,
        is_enabled=True,
        **values,
    )


def activity_records(tenant: uuid.UUID, now: datetime) -> Iterator[object]:
    """The operations, their target and the audit rows of *tenant*."""
    yield _operation(
        RUN_OP_ID,
        RUN_OP,
        summary="Deploy a virtual machine from a template of the organisation",
        description="Copies the template, sets the first password and starts the machine.",
        parameter_schema=RUN_SCHEMA,
        safety_level="caution",
    )
    yield _operation(
        DELETE_OP_ID,
        DELETE_OP,
        summary="Delete a template of the organisation",
        parameter_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["organisation", "template"],
            "properties": {"organisation": _ORG, "template": _TEMPLATE},
        },
        safety_level="destructive",
    )
    yield Target(
        tenant_id=tenant, name="cloud-main", product="gh", version="3", host="cloud.example.test"
    )
    for index in range(12):
        failed = index == 0
        yield AuditLog(
            id=FAILED_ROW_ID if failed else uuid.uuid4(),
            tenant_id=tenant,
            operator_sub="service-account-nightly-automation",
            method="DISPATCH",
            path=RUN_OP,
            status_code=500 if failed else 200,
            request_id=uuid.uuid4(),
            duration_ms=Decimal("1842.5"),
            occurred_at=now - timedelta(minutes=1, hours=5 * index, microseconds=844448),
            work_ref=f"gh:example/ops#{4100 + index}",
            event_class=AuditEventClass.OPERATION_EXECUTION,
            payload={
                "op_id": RUN_OP,
                "op_class": "write",
                "params": {
                    "organisation": "example-organisation",
                    "body": {"name": "web-01", "size": "small", "admin_password": "[REDACTED]"},
                },
                **(
                    {"error": "connector_error: the cluster has no host with 64 processors"}
                    if failed
                    else {}
                ),
            },
        )


async def record_failed_trace(tenant: uuid.UUID, now: datetime) -> None:
    """The trace of the failed run, with the notice that a secret may be left in it."""
    url = "https://cloud.example.test/orgs/example-organisation/virtual-machine-templates/x"
    made = await record_trace(
        audit_id=FAILED_ROW_ID,
        tenant_id=tenant,
        now=now,
        redaction_uncertain=True,  # shows the notice above the spans
        spans=[
            SpanInput(
                span_kind="vendor_call",
                name=RUN_OP,
                started_at=now + timedelta(microseconds=123456 * step),
                duration_ms=Decimal("912.25"),
                status="503" if step else "200",
                attributes={
                    "connector_id": CONNECTOR,
                    "op_id": RUN_OP,
                    "method": "POST",
                    "url": f"{url}/deployments?attempt={step}",
                    "response_body": {"message": "no host with 64 processors"},
                    "body_recorded": True,
                },
            )
            for step in range(3)
        ],
    )
    assert made is not None


def announcement_stream(tenant: uuid.UUID, now: datetime) -> str:
    """What the live feed receives: 24 announcements, with long names and long texts."""
    lines = ["retry: 600000\n\n"]
    for number in range(24):
        event = AgentAnnouncementEvent(
            tenant_id=tenant,
            principal_sub=f"service-account-nightly-automation-{number % 3}",
            activity=(
                "Deploying the virtual machines of the spring release from the hardened template. "
                "The database of the web shop is read-only until the last machine has started, "
                f"and the load balancer sends no new session to cluster {number}."
            ),
            targets=[f"cloud-with-a-long-name-{number}", "cluster-apps-01"][: 1 + number % 2],
            ttl_minutes=30,
            work_ref=f"gh:example/ops#{4200 + number}",
            phase=("start", "update", "completion")[number % 3],
            ts=now - timedelta(minutes=9 * number, microseconds=123456),
        )
        lines.append(f"event: broadcast\ndata: {event.model_dump_json()}\n\n")
    return "".join(lines)


def utc_now() -> datetime:
    """The time of the records."""
    return datetime.now(UTC)
