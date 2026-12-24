# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The list of what may leave MEHO over OTLP, and its OTLP JSON form.

:func:`event_from_row` copies named fields of an audit row and nothing else.
A new column or a new payload key therefore stays inside until somebody adds
it here. These never leave: the request parameters and their hash, the
answer of the target, error text, the request path, headers, names of people
and targets, and what a redaction rule matched (only how many values the
rules hid).

Labels of a metric are a smaller set, :data:`METRIC_LABELS`. Each one has a
fixed list of values, so the number of series stays small whatever callers
send. The person, the tenant and every id are on the log event only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from meho_backplane.db.models import AuditEventClass
from meho_backplane.op_classes import DECLARABLE_OP_CLASSES
from meho_backplane.request_usage.schema import Outcome, outcome_for_status

__all__ = [
    "METRIC_LABELS",
    "AuditExportEvent",
    "event_from_row",
    "log_record",
    "otlp_attributes",
    "unix_nano",
]

#: The only labels a metric about audit rows has.
METRIC_LABELS: Final[tuple[str, ...]] = ("event_class", "op_class", "outcome", "policy_decision")

#: The operation classes sent as they are. Any other text becomes ``other``.
_OP_CLASSES: Final[frozenset[str]] = DECLARABLE_OP_CLASSES | {
    "approval",
    "audit_query",
    "checks",
    "read",
    "tool_call",
}

_OP_ID_FORM: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.:/{}~@$()=,*+\-]{1,512}")


class AuditExportEvent(BaseModel):
    """One audit row as the collector sees it. An unknown field is refused."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    audit_id: UUID
    occurred_at: AwareDatetime
    event_class: AuditEventClass
    op_class: str
    outcome: Outcome
    status_code: int
    policy_decision: Literal["auto-execute", "needs-approval", "deny", "none"]
    principal_sub: str = Field(min_length=1, max_length=512)
    test_mode: bool
    tenant_id: UUID | None = None
    target_id: UUID | None = None
    request_id: UUID | None = None
    session_id: UUID | None = None
    parent_audit_id: UUID | None = None
    op_id: str | None = None
    duration_ms: float | None = None
    redaction_hits: int | None = None

    def metric_labels(self) -> dict[str, str]:
        """The labels of this event, all from fixed lists."""
        return {name: str(getattr(self, name)) for name in METRIC_LABELS}


def _refused_before_policy(row: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether the call was refused before the policy check.

    Such a row has a ``source_kind`` also when no operation was found
    (``operations/_pre_policy_audit.py``). Both marks are read: a short row
    keeps the rule and loses the marks in ``error``.
    """
    rule = row.get("policy_rule")
    if isinstance(rule, str) and rule.startswith("pre_policy:"):
        return True
    error = payload.get("error")
    return isinstance(error, Mapping) and (
        bool(error.get("pre_policy_refusal")) or "requested_op_id" in error
    )


def _registered_op_id(row: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """The operation id, only when MEHO's own operation table gave it.

    The dispatcher writes ``source_kind`` from the stored operation. A row
    without it can hold an id, or a path, just as a caller typed it. So can
    the row of a call refused before the policy check
    (:func:`_refused_before_policy`).
    """
    op_id = row.get("path")
    if row.get("method") != "DISPATCH" or "source_kind" not in payload:
        return None
    if _refused_before_policy(row, payload):
        return None
    return op_id if isinstance(op_id, str) and _OP_ID_FORM.fullmatch(op_id) else None


def _redaction_hits(manifest: object) -> int | None:
    """How many values the redaction rules hid; ``None`` when that is not known."""
    if not isinstance(manifest, list):
        return None
    total = 0
    for entry in manifest:
        count = entry.get("count") if isinstance(entry, dict) else None
        # ``bool`` is an ``int`` too, and is not a count.
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            return None
        total += count
    return total


def event_from_row(row: Mapping[str, Any]) -> AuditExportEvent:
    """Copy the allowed fields of *row* (column name to value) into an event.

    Raises ``ValueError`` when the row does not fit. Do not log that error:
    its text repeats the refused value.
    """
    raw_payload = row.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    op_class = payload.get("op_class")
    duration = row.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, Decimal | float | int):
        duration = None  # ``bool`` is an ``int`` too, and is not a duration.
    return AuditExportEvent(
        audit_id=row["id"],
        occurred_at=row["occurred_at"],
        event_class=AuditEventClass(row["event_class"]),
        op_class=op_class if isinstance(op_class, str) and op_class in _OP_CLASSES else "other",
        outcome=outcome_for_status(row["status_code"]),
        status_code=row["status_code"],
        policy_decision=row.get("policy_decision") or "none",
        principal_sub=row["operator_sub"],
        test_mode=bool(row.get("sandbox_mode")),
        tenant_id=row.get("tenant_id"),
        target_id=row.get("target_id"),
        request_id=row.get("request_id"),
        session_id=row.get("agent_session_id"),
        parent_audit_id=row.get("parent_audit_id"),
        op_id=_registered_op_id(row, payload),
        duration_ms=None if duration is None else float(duration),
        redaction_hits=_redaction_hits(row.get("redaction_manifest")),
    )


def otlp_attributes(values: Mapping[str, object]) -> list[dict[str, Any]]:
    """*values* as OTLP JSON attributes. A ``None`` is left out."""
    attributes: list[dict[str, Any]] = []
    for key, value in values.items():
        typed: dict[str, Any]
        if value is None:
            continue
        if isinstance(value, bool):
            typed = {"boolValue": value}
        elif isinstance(value, int):
            # OTLP JSON writes a 64-bit number as text.
            typed = {"intValue": str(value)}
        elif isinstance(value, float):
            typed = {"doubleValue": value}
        else:
            typed = {"stringValue": str(value)}
        attributes.append({"key": key, "value": typed})
    return attributes


def unix_nano(moment: datetime) -> str:
    """*moment* in nanoseconds since 1970, as OTLP JSON writes it."""
    return str(int(moment.timestamp() * 1_000_000) * 1000)


def log_record(event: AuditExportEvent) -> dict[str, Any]:
    """*event* as one OTLP JSON log record."""
    fields = event.model_dump(exclude={"occurred_at"})
    return {
        "timeUnixNano": unix_nano(event.occurred_at),
        "observedTimeUnixNano": unix_nano(event.occurred_at),
        "severityNumber": 9,  # INFO
        "severityText": "INFO",
        "body": {"stringValue": "meho audit event"},
        "attributes": otlp_attributes({f"meho.{name}": value for name, value in fields.items()}),
    }
