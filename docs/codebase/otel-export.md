# Export to an OpenTelemetry collector

Code: `backend/src/meho_backplane/otel_export/`. Tests:
`backend/tests/test_otel_export.py` and, for each audit writer with a real
local collector, `backend/tests/test_otel_export_writers.py`. Why it is
built this way: [decision record](../decisions/2026-12-23-otlp-export.md).

MEHO sends a scrubbed copy of each saved audit row to a collector, as OTLP
logs, and a few counts, as OTLP metrics. PostgreSQL stays the record. The
copy can be lost; the audit row cannot.

## Turn it on

Set `otelExport.endpoint` in the chart (`OTEL_EXPORTER_OTLP_ENDPOINT`) to the
base address of the collector. MEHO adds `/v1/logs` and `/v1/metrics`. The
network rule, the token and the recipes for Splunk, Sentinel and ClickHouse
are in
[deploying.md](../deploying.md#audit-export-collector-network-and-siem).

`otelExport.bearerToken` (`OTEL_EXPORT_BEARER_TOKEN`) is an optional token,
sent as `Authorization: Bearer`. It comes from a Secret only. `endpoint.py`
refuses it with an `http://` address, and the error never repeats it.

Empty means off: no task runs and nothing is sent. A value MEHO cannot use
stops the start. The collector must accept OTLP over HTTP with JSON (port
4318 by default); gRPC (port 4317) does not work. MEHO reads no other
`OTEL_EXPORTER_*` variable.

## How a row travels

1. A writer adds an `AuditLog` row. After the insert, a SQLAlchemy hook in
   `audit_feed.py` copies the allowed fields (`schema.py`).
2. When the outer transaction is saved, a second hook gives the copy to the
   exporter, once for each audit id. A rolled-back row or savepoint is
   forgotten, also a released savepoint when the outer transaction is rolled
   back later.
3. `OtlpExporter.offer` counts the event and adds it to a line of at most
   4096 events. It never waits.
4. A background task sends the line every 5 seconds, 512 events at a time,
   and the counts every 60 seconds.

The two hooks are the only source of events, so a new audit writer needs no
code for the export. When the database refuses the full row of an operation
and MEHO saves the short row, the event is made from the short row. An
approval notice (web push, chat, add-on event) never makes an event: it can
get lost, and it is not the record.

The export wraps the whole lifespan in `main.py`, so it also covers the
audit rows of the start and of the drain.

## What the answer of the collector does

| Answer | MEHO |
|---|---|
| 200, content type `application/json`, with an OTLP body (`{}` or `partialSuccess`) | Done. Events in `rejectedLogRecords` count as `refused`. Points in `rejectedDataPoints` are only logged: the next counts are totals again. |
| Any other 2xx, for example 204, an empty body, a web page, or a rejected number that is not a count | Drops the batch: `refused`. MEHO cannot tell that the events were stored. |
| 408, 429, 502, 503, 504, no connection, no answer in 10 seconds | Keeps the batch and tries again, after 5 to 60 seconds. |
| Any other answer, also a redirect | Drops the batch: `refused`. |

One log line tells the first failure (`otel_export_failed`) and one the
recovery (`otel_export_recovered`). They name the kind of failure, never the
text of the collector.

## See the state

`export_status()` reads the state from memory and sends nothing. It is an own
block, `otel_export`, on `/ready` (behind the metrics token, like `features`)
and in the health answer and `meho_status`.

- **It is never a readiness check.** The collector holds a copy only, so a
  collector that is down must not stop MEHO. Do not add it with
  `register_probe`: one failed check makes `/ready` answer 503.
- The state is that of the last send of each signal. `problems` holds a class
  name of an error or a short word from `exporter.py`.
- `waiting` and `dropped` cover all tenants. The health answer and
  `meho_status` leave them out, because every tenant can read those.

## Counts

| Metric at the collector | Labels |
|---|---|
| `meho.audit.events` | `event_class`, `op_class`, `outcome`, `policy_decision` |
| `meho.audit.redaction_hits` | none |
| `meho.otel_export.dropped` | `reason` |

`/metrics` has the losses too, as `meho_otel_export_dropped_total`, by
`reason`: `queue_full`, `refused`, `invalid` (a saved row did not fit the
schema, or MEHO could not add it to the line) and `shutdown` (not sent when MEHO stopped).

## Add a field

Add it to `AuditExportEvent` and to `event_from_row`, and to the test that
pins the whole event. Ask first: can a caller or a target put text in it? If
yes, it does not leave. A new metric label needs a fixed list of values.
