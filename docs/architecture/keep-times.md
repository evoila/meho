# How long MEHO keeps stored data

This page lists, for each store, how long MEHO keeps what it writes there
and which setting changes it. The values are the defaults.

| Store | What it holds | Kept for | Setting | What happens after |
|---|---|---|---|---|
| `operation_run.result` | The answer of a background run | 30 days after the run ended (`ended_at`) | `OPERATION_RESULT_RETENTION_DAYS` | The answer is replaced with a stub (see below) |
| `approval_request.resume_result` | The copy of the answer of an approved operation | 30 days after the run of the approved operation started (`rerun_started_at`, else `resumed_at`) | `OPERATION_RESULT_RETENTION_DAYS` | The answer is replaced with a stub (see below) |
| `audit_log` rows | Who did what, when, and the result state | No clean-up | none | The row stays |
| `audit_log.raw_payload` | The raw connector answer before hiding | 90 days | `RAW_PAYLOAD_RETENTION_DAYS` | Set to empty; the rest of the row stays ([audit.md](audit.md)) |
| Stored large results (result handles) | The full rows behind a link to a stored result | 3600 seconds | none | The link stops working |
| Dispatch traces (flight recorder) | The steps of one call | 7 days | `FLIGHT_RECORDER_RETENTION_DAYS_DEFAULT` | Deleted |
| Topology history | Earlier versions of graph nodes and edges | 90 days | `TOPOLOGY_HISTORY_RETENTION_DAYS` | Deleted |
| Agent announcements | What agents posted on the broadcast feed | 90 days | `BROADCAST_ANNOUNCEMENT_RETENTION_DAYS` | Deleted |
| Sensor results | The result of each check run | 7 days | `CHECKS_EVIDENCE_RETENTION_DAYS` | Deleted |
| User memory | Notes in a user's memory scope | 7 days | `MEMORY_USER_DEFAULT_TTL_DAYS` | Deleted |
| Waiting approval requests | A request no one decided | 14 days | `APPROVAL_DEFAULT_TTL_SECONDS` | Marked `expired` |

## Stored run answers and approval copies

A daily clean-up
([`stored_answer_retention.py`](../../backend/src/meho_backplane/operations/stored_answer_retention.py))
replaces an answer older than `OPERATION_RESULT_RETENTION_DAYS` (default
30) with a small stub. `0` keeps answers for ever. In the Helm chart the
value `storedAnswers.retentionDays` sets it.

The stub keeps only what MEHO needs to show the state of the run:

- `status`, `op_id`, `duration_ms` and `audit_id`;
- `extras.execution_outcome` and `extras.error_code`;
- `extras.retry` (`false`) and `extras.remediation` when the outcome is
  `uncertain`. The advice is fixed MEHO text, not the stored one. When the
  product refused the login after MEHO sent the change (`error_code`
  `connector_auth_failed`), it is "The change may or may not
  have been made. A person must check the target first. Then make a new
  request." Else it is "MEHO does not know if the change happened. Do not
  run it again. Check the target first.";
- `extras.approval_request_id` when `status` is `awaiting_approval`;
- `result.exit_code` when `status` is `ok` and the answer has a number
  there (a script that ended with a code other than 0 failed).

It drops the rest of the data, the link to a stored result, the error text and every
other extra. It adds `extras.result_removed_at` (when) and
`extras.result_removed_note`, one fixed sentence:

> MEHO removed the stored answer of this operation after its keep time.
> Its status stays.

So after the clean-up:

- the API (`GET /api/v1/operations/runs/{handle}`,
  `GET /api/v1/approvals/{id}/result`), MCP `call_operation`, the command
  line and the console show that sentence instead of the data;
- an answer with an `uncertain` outcome still says `retry: false` and to
  check the target first, over the API, MCP and the command line;
- an approved request still shows `executed`, `failed` or `uncertain`;
- a restart does not mark the request "outcome unknown";
- the "outcome unknown" list holds the same requests;
- a runbook check step that waits for the request reads the stub and does
  not wait again;
- a failed request can still be run again;
- the approve-in-order view still names the request a step waits for.

The clean-up touches only rows in an end state: a run that still runs and
a request that still waits are never changed. It runs in batches of 500
rows, oldest first, and is safe to run twice. Each run writes one audit
row, `path='operations.stored_answer.prune'` (see
[audit.md](audit.md#known-internal-path-values)). It changes no other row
of `audit_log`.
