# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hold a fixed number of events in memory and send them as OTLP/HTTP JSON.

:meth:`OtlpExporter.offer` only adds to the line; it never waits and never
raises. One background task sends the line every few seconds.

* The collector is down or busy: the events stay in the line and are sent
  again later, with a longer wait after each failure. When the line is full,
  each new event is dropped and counted.
* The collector refuses a batch: that batch is dropped and counted. The OTLP
  standard does not allow sending it again.

The counts of dropped events are on ``/metrics`` and are also sent to the
collector. A log line about a failure names the kind of failure only, never
the answer of the collector, which can repeat what was sent.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from itertools import islice
from typing import Any, Final, Literal

import httpx
import structlog
from prometheus_client import Counter as PrometheusCounter

from meho_backplane.otel_export.schema import (
    METRIC_LABELS,
    AuditExportEvent,
    log_record,
    otlp_attributes,
    unix_nano,
)
from meho_backplane.version import deployed_version_label

__all__ = [
    "DROP_REASONS",
    "OTEL_EXPORT_DROPPED_TOTAL",
    "DropReason",
    "ExportState",
    "ExportStatus",
    "OtlpExporter",
]

_log = structlog.get_logger(__name__)

#: Why an event did not reach the collector: the line was full, the collector
#: refused it, MEHO could not build or queue it, or MEHO stopped before it was sent.
DropReason = Literal["queue_full", "refused", "invalid", "shutdown"]
DROP_REASONS: Final[tuple[DropReason, ...]] = ("queue_full", "refused", "invalid", "shutdown")

OTEL_EXPORT_DROPPED_TOTAL: PrometheusCounter = PrometheusCounter(
    "meho_otel_export_dropped_total",
    "Audit events that did not reach the OpenTelemetry collector, by reason.",
    ["reason"],
)

_QUEUE_LIMIT: Final[int] = 4096
_BATCH_LIMIT: Final[int] = 512
_SEND_EVERY_SECONDS: Final[float] = 5.0
_LONGEST_WAIT_SECONDS: Final[float] = 60.0
_METRICS_EVERY_SECONDS: Final[float] = 60.0
_REQUEST_LIMIT_SECONDS: Final[float] = 10.0
#: How long the last send may take when MEHO stops.
_LAST_SEND_SECONDS: Final[float] = 3.0
_ANSWER_LIMIT_BYTES: Final[int] = 64 * 1024

#: The field of a JSON answer that counts what the collector rejected.
_REJECTED_FIELD: Final[dict[str, str]] = {
    "logs": "rejectedLogRecords",
    "metrics": "rejectedDataPoints",
}

#: The answers after which the OTLP standard allows the same request again.
_TRY_AGAIN: Final[frozenset[int]] = frozenset({408, 429, 502, 503, 504})


#: ``off``: no collector is set. ``starting``: the collector gave no answer yet.
#: ``ok`` / ``failing``: how the last send of each signal went.
ExportState = Literal["off", "starting", "ok", "failing"]


@dataclass(frozen=True)
class ExportStatus:
    """What the export did so far, from memory: reading it sends nothing.

    ``problems`` names the kind of the last failure by signal (``logs``,
    ``metrics``), or ``sender`` when the background task ended. It never holds
    the address, the token or text of the collector. ``waiting`` and
    ``dropped`` count the events of all tenants.
    """

    state: ExportState
    problems: dict[str, str] = field(default_factory=dict)
    waiting: int = 0
    dropped: dict[str, int] = field(default_factory=lambda: dict.fromkeys(DROP_REASONS, 0))


class _Sent(Enum):
    ACCEPTED = "accepted"
    TRY_AGAIN = "try_again"
    REFUSED = "refused"


class OtlpExporter:
    """Send audit events and their counts to the collector at *endpoint*."""

    def __init__(
        self,
        endpoint: str,
        *,
        bearer_token: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        queue_limit: int = _QUEUE_LIMIT,
    ) -> None:
        self._endpoint = endpoint
        # No redirect is followed, so the token goes to this address only.
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=_REQUEST_LIMIT_SECONDS,
            follow_redirects=False,
            headers={"Authorization": f"Bearer {bearer_token}"} if bearer_token else None,
        )
        self._queue: deque[AuditExportEvent] = deque()
        self._queue_limit = queue_limit
        self._events: Counter[tuple[str, ...]] = Counter()
        self._redaction_hits = 0
        self._dropped: Counter[str] = Counter(dict.fromkeys(DROP_REASONS, 0))
        #: Tries in a row that the collector could not take; sets the wait.
        self._failures = 0
        #: The kind of the last failure, by signal. A signal leaves when a send works.
        self._problems: dict[str, str] = {}
        #: Whether the collector took anything since the start.
        self._accepted = False
        self._metrics_due = 0.0
        self._started = unix_nano(datetime.now(UTC))
        # A new id at each start: the counts start at zero again, and two
        # copies of MEHO must not write to the same series.
        self._resource = {
            "attributes": otlp_attributes(
                {
                    "service.name": "meho-backplane",
                    "service.version": deployed_version_label(),
                    "service.instance.id": uuid.uuid4(),
                }
            )
        }
        self._task: asyncio.Task[None] | None = None

    def offer(self, event: AuditExportEvent) -> None:
        """Count *event* and put it in the line, or drop it when the line is full."""
        labels = event.metric_labels()
        self._events[tuple(labels[name] for name in METRIC_LABELS)] += 1
        self._redaction_hits += event.redaction_hits or 0
        if len(self._queue) >= self._queue_limit:
            self.drop("queue_full")
            return
        self._queue.append(event)

    def drop(self, reason: DropReason, count: int = 1) -> None:
        """Count *count* events that will not be sent."""
        self._dropped[reason] += count
        OTEL_EXPORT_DROPPED_TOTAL.labels(reason=reason).inc(count)

    def status(self) -> ExportStatus:
        """What the export did so far. Reads memory only."""
        problems = dict(self._problems)
        if self._task is not None and self._task.done():
            problems["sender"] = "stopped"
        state: ExportState = "ok" if self._accepted else "starting"
        return ExportStatus(
            state="failing" if problems else state,
            problems=problems,
            waiting=len(self._queue),
            dropped=dict(self._dropped),
        )

    def start(self) -> None:
        """Start the background task that sends the line."""
        self._task = asyncio.create_task(self._run(), name="otel-export")

    async def stop(self) -> None:
        """Send what still waits, for a few seconds at most, then close."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})
        try:
            async with asyncio.timeout(_LAST_SEND_SECONDS):
                self._metrics_due = 0.0
                await self.send_waiting()
        except TimeoutError:
            pass  # What still waits is counted as lost below.
        if self._queue:
            _log.warning("otel_export_events_lost_at_stop", count=len(self._queue))
            self.drop("shutdown", len(self._queue))
            self._queue.clear()
        await self._client.aclose()

    async def _run(self) -> None:
        while True:
            wait = min(_SEND_EVERY_SECONDS * 2 ** min(self._failures, 8), _LONGEST_WAIT_SECONDS)
            await asyncio.sleep(wait)
            await self.send_waiting()

    async def send_waiting(self) -> None:
        """Send the waiting events, then the counts when they are due."""
        while self._queue:
            # An event leaves the line only after the collector answered.
            batch = list(islice(self._queue, _BATCH_LIMIT))
            sent, rejected = await self._post("logs", self._logs_body(batch))
            if sent is _Sent.TRY_AGAIN:
                return
            for _ in batch:
                self._queue.popleft()
            lost = len(batch) if sent is _Sent.REFUSED else min(rejected, len(batch))
            if lost:
                self.drop("refused", lost)
        if time.monotonic() >= self._metrics_due:
            # The counts are totals since the start, so a lost one does no harm.
            sent, _ = await self._post("metrics", self._metrics_body())
            if sent is not _Sent.TRY_AGAIN:
                self._metrics_due = time.monotonic() + _METRICS_EVERY_SECONDS

    async def _post(self, signal: Literal["logs", "metrics"], body: Any) -> tuple[_Sent, int]:
        """Send *body*; return what the collector did and how many records it rejected."""
        try:
            async with (
                asyncio.timeout(_REQUEST_LIMIT_SECONDS),
                self._client.stream(
                    "POST",
                    f"{self._endpoint}/v1/{signal}",
                    content=json.dumps(body, separators=(",", ":")).encode(),
                    headers={"Content-Type": "application/json"},
                ) as response,
            ):
                status = response.status_code
                rejected = await _rejected_count(response, _REJECTED_FIELD[signal])
        except (httpx.TransportError, OSError) as exc:
            # ``TimeoutError`` is an ``OSError``. Only the class: the text can hold the address.
            return self._note(signal, _Sent.TRY_AGAIN, type(exc).__name__), 0
        except Exception as exc:
            return self._note(signal, _Sent.REFUSED, type(exc).__name__), 0
        if rejected is not None:
            problem = "rejected_in_part" if rejected else None
            return self._note(signal, _Sent.ACCEPTED, problem), rejected
        sent = _Sent.TRY_AGAIN if status in _TRY_AGAIN else _Sent.REFUSED
        problem = "not_an_otlp_answer" if status // 100 == 2 else f"http_{status}"
        return self._note(signal, sent, problem), 0

    def _note(self, signal: str, sent: _Sent, problem: str | None) -> _Sent:
        """Log the first failure of *signal* and its recovery, not each try."""
        self._failures = self._failures + 1 if sent is _Sent.TRY_AGAIN else 0
        if problem is None:
            self._accepted = True
            if self._problems.pop(signal, None) is not None:
                _log.info("otel_export_recovered", signal=signal)
            return sent
        if signal not in self._problems:
            _log.warning("otel_export_failed", signal=signal, result=sent.value, problem=problem)
        self._problems[signal] = problem
        return sent

    def _logs_body(self, events: list[AuditExportEvent]) -> dict[str, Any]:
        records = [log_record(event) for event in events]
        scope = {"scope": {"name": "meho.audit"}, "logRecords": records}
        return {"resourceLogs": [{"resource": self._resource, "scopeLogs": [scope]}]}

    def _metrics_body(self) -> dict[str, Any]:
        now = unix_nano(datetime.now(UTC))

        def total(name: str, points: list[tuple[dict[str, str], int]]) -> dict[str, Any]:
            data = [
                {
                    "attributes": otlp_attributes(labels),
                    "startTimeUnixNano": self._started,
                    "timeUnixNano": now,
                    "asInt": str(value),
                }
                for labels, value in points
            ]
            # Temporality 2: each value is the total since the start.
            return {
                "name": name,
                "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": data},
            }

        events = [
            (dict(zip(METRIC_LABELS, values, strict=True)), count)
            for values, count in self._events.items()
        ]
        metrics = [
            total("meho.audit.redaction_hits", [({}, self._redaction_hits)]),
            total(
                "meho.otel_export.dropped", [({"reason": r}, n) for r, n in self._dropped.items()]
            ),
        ]
        if events:
            metrics.append(total("meho.audit.events", events))
        scope = {"scope": {"name": "meho.audit"}, "metrics": metrics}
        return {"resourceMetrics": [{"resource": self._resource, "scopeMetrics": [scope]}]}


async def _rejected_count(response: httpx.Response, field: str) -> int | None:
    """How many records the answer rejected; ``None`` when it is not an OTLP success.

    The OTLP standard has one form of success: ``200`` with a JSON object, sent
    as JSON because MEHO sends JSON. Anything else, also an empty body or a
    ``204``, can come from a server that is not a collector and stored nothing.
    """
    content_type = response.headers.get("content-type", "").partition(";")[0]
    if response.status_code != 200 or content_type.strip().lower() != "application/json":
        return None
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > _ANSWER_LIMIT_BYTES:
            return None
    try:
        return _rejected_in(json.loads(body), field)
    except (ValueError, RecursionError):
        return None


def _rejected_in(answer: object, field: str) -> int | None:
    """The rejected records in a decoded answer; ``None`` when a part has a wrong type.

    A part that is missing or ``null`` means that nothing was rejected.
    """
    if not isinstance(answer, dict):
        return None
    partial = answer.get("partialSuccess")
    if partial is None:
        return 0
    if not isinstance(partial, dict):
        return None
    rejected = partial.get(field)
    if rejected is None:
        return 0
    if isinstance(rejected, str):
        # OTLP JSON writes a 64-bit number as text.
        return int(rejected) if rejected.isascii() and rejected.isdigit() else None
    if isinstance(rejected, bool) or not isinstance(rejected, int) or rejected < 0:
        return None
    return rejected
