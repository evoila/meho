# MEHO sends a scrubbed copy of its audit events to an OpenTelemetry collector

**Status:** Proposed. It is accepted when its pull request is merged.
**Date:** 2026-12-23
**How it works:** [otel-export.md](../codebase/otel-export.md)

## In short

- PostgreSQL stays the one record. MEHO writes the audit row first, in the same step as today, and never reports success without it.
- After the row is saved, MEHO puts a small copy of it in a line in memory and sends the line to a collector (OTLP over HTTP, JSON).
- `OTEL_EXPORTER_OTLP_ENDPOINT` turns it on. Empty means off. There is no other switch.
- **The copy can be lost.** The line has a fixed size and lives in memory. A long outage of the collector, or a restart of the pod, drops events. The audit rows are not touched.
- Only a fixed list of fields leaves MEHO. The person and every id are on the log event, never on a metric.

## Why

Many teams watch all their systems in one place, and that place reads OTLP. Today they must read the MEHO database or call the audit API to see what agents did. A copy of each event lets them build alerts next to their other systems.

The audit table must keep its promise: no action without a row, and nobody changes a row later. A collector gives no such promise. So the export must not become a part of the audit write.

## Decision

1. **The database comes first.** An event is made from a row that MEHO inserted, and it is sent only after the outer transaction is saved. A row that is rolled back never leaves. A problem in the export is logged and counted. It cannot fail or slow the request.
2. **The address is the switch.** A set address that MEHO cannot use stops the start with a plain message. MEHO does not start and stay silent. The message never repeats the address, because it can hold a password by mistake. An address with a user name, a password, a query or a fragment is refused.
3. **The line is in memory and has a limit.** It holds 4096 events. When it is full, the new event is dropped. MEHO counts each lost event by reason: `queue_full`, `refused`, `invalid`, `shutdown`.
4. **A list of allowed fields, not a list of hidden ones.** The export copies named fields. A new column or payload key stays inside until somebody adds it to the list.
5. **Metric labels come from fixed lists only:** event class, operation class, outcome and policy decision. No person, tenant, target, operation id or hash.
6. **No new dependency.** The sender is about 200 lines on `httpx`, which MEHO already has.

## What leaves

| On each log event | On the metrics | Never |
|---|---|---|
| audit id, time, event class, operation class, outcome, status code, policy decision, id of the person or agent, tenant id, target id, request id, session id, parent audit id, operation id, duration, test mode, number of hidden values | how many events (by event class, operation class, outcome, policy decision), how many hidden values, how many dropped events (by reason) | parameters and their hash, answers, error text, headers, request paths, names of people and targets, ticket ids, what a redaction rule matched |

The hash of the parameters stays inside too. The holder of the key can use it to test guesses, and a reader who needs it finds the row by its audit id.

The operation id is sent only when it comes from MEHO's own operation table. An id as a caller typed it can hold anything. So the event of a call refused before the policy check has no operation id.

## What this means for you

- **Do not use the collector as proof.** For an audit, read MEHO. For a complete copy, compare the audit ids with the audit API.
- **A restart loses what waits.** On a normal stop MEHO tries to send the line for up to 3 seconds. On a crash or a kill, everything in the line is lost without a count.
- **An event can arrive twice.** When the answer of the collector gets lost, MEHO sends the batch again. `meho.audit_id` is the same in both.
- **Watch the losses.** `meho_otel_export_dropped_total` is on `/metrics`, also while the collector is down.

## What we did not choose

- **A line on disk or in the database.** It would survive a restart. It also needs a table or a volume, a clean-up job, and rules for several pods. If a team needs every event at the collector, that is its own decision and its own piece of work.
- **Send inside the request.** A slow collector would slow every operation.
- **The OpenTelemetry SDK.** It adds several packages for two small requests. It also reads many more variables, such as headers and certificates, and MEHO would have to check each of them for secrets.
- **An on/off variable next to the address.** Two settings can disagree. One cannot.
- **Traces.** They answer another question (where did the time go) and need work in every connector call. They are not part of this decision.

## Limits of this first step

- The only login to the collector is a bearer token (`OTEL_EXPORT_BEARER_TOKEN`, added on 2026-12-24), and only to an `https://` address. `OTEL_EXPORTER_OTLP_HEADERS` is not read: it can hold any header, and MEHO would have to check each one for secrets.
- Only the running server exports. A one-time job, such as a database migration, does not.
- MEHO does not read the `Retry-After` header. It waits 5 seconds after the first failure and up to 60 seconds after more.
