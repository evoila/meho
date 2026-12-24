# The checks investigator: from a Dashboard change to a finding

## Overview

When a check Dashboard changes to a worse state,
`meho_backplane.checks.investigate` splits the change into cause groups through
the topology graph, checks tenant memory for known noise, and publishes one
`check.dashboard.changed` event per cause group. It starts no agent itself.

An **event trigger** starts the agent. The checks investigator is one example:
a normal agent with a normal trigger, in `examples/checks-investigator/`. When
its run ends with a finding, MEHO stores the finding in memory and mails it.
The agent only finds the cause; it **never executes a change op**.

A setup without such a trigger starts no agent. An agent named
`checks-investigator` has no special meaning.

## Key types

- `investigate_on_transition(*, sensor_id, tenant_id, now=None)` — the public
  hook the check-runner (#2505) calls immediately after every
  `record_sensor_result`. Never raises. Does the in-band memo work and
  publishes the events of a worse state in a fire-and-forget task.
- `run_investigation(*, tenant_id, dashboard, members)` — groups the failing
  Sensors by cause and publishes one event per group.
- `ChecksFinding` (`checks/findings.py`) — the structured answer of the agent
  (`verdict`, `re_escalate`, `summary`, `evidence`, `recommended_action`).

## Control flow

1. **Transition detection** (in-band, `investigate_on_transition` →
   `_claim_dashboard_transition`). For each Dashboard containing the
   just-evaluated Sensor, the claim runs one atomic, per-`(tenant, dashboard)`
   transaction: take a transaction-scoped Postgres advisory lock
   (`pg_advisory_xact_lock`, auto-released at commit; a no-op on the SQLite test
   path), read the members **under the lock**, fold them through #2506's pure
   rollup against `now`, and **compare-and-swap** the persisted
   `check_dashboards.last_rollup_state` memo (NULL treated as `ok`) in a single
   conditional `UPDATE` guarded on the memo still equalling the observed value.
   #2506 shipped that memo column **unwritten** and reserved for this hook —
   this is its only writer. Only a *worsening* transition (`ok`/`skip` →
   `degraded`/`critical`, or `degraded` → `critical`) with at least one
   actively-failing member schedules the cause-group step, **and only for the caller
   whose swap won** (`rowcount == 1`); improving/unchanged/`unknown`/`skip`
   states just maintain the memo. The compare-and-swap is the atomic claim that
   coalesces two Sensor outcomes landing together on one Dashboard into exactly
   one set of events over the settled member set (#2575) — replica-safe because
   the claim is DB-enforced, not a per-process guard. Every evaluation is
   processed (not only state changes) because a `for:` hold expiring flips a
   Dashboard non-green with no sensor-state change; the memo-equality check is
   the cheap exit.

   Since #2719 the claim is returned for **both** edge directions and the
   worsening filter sits one level up, at the single routing site in
   `_process_transition` — unchanged in meaning for the investigator. The
   improving edge is returned because the email notifier
   (`docs/codebase/checks-notifications.md`) consumes it, not discarded
   because the investigator does not. The two consumers are independent:
   the notifier applies its own per-Dashboard `notify_min_state` floor and
   never reaches this module's correlation, suppression, or agent path.

   Since #5068 the same claim transaction also compare-and-swaps each
   member's counted state on the link row
   (`check_dashboard_sensors.last_member_state`, `_claim_member_changes`)
   and returns a "new problem" notice for a member that got worse while
   the Dashboard's overall state stayed the same. Those notices go to the
   notifier only (`docs/codebase/checks-notifications.md`); the
   investigator's gate is unchanged and does not look at a new member
   problem on an already-red Dashboard.

   **What counts as an edge, since #2799:** on a sensor with
   `retry_times > 0`, an unconfirmed (pending soft-state) evaluation
   never changes the sensor's `last_state`, so the fold this hook
   recomputes cannot see it — the memo CAS is a cheap no-op and no edge
   is claimed. Only a *confirmed* sensor transition (or a `for:` hold
   expiring / stale derivation, which are fold-side) can move the
   rollup, so events are published on confirmed edges only. The hook
   still runs on every persist; confirmation just changes which
   persists can produce an edge (`docs/codebase/sensor.md` §Result
   recording).
2. **Correlation** (`_correlate`). Each non-green member maps to its topology
   anchor via its registered target's name (`kind="target"`), and
   `topology.query.find_dependencies` returns the forward closure. Members
   whose closures intersect are unioned into one cause group. The group key is
   the deepest shared closure node (maximal minimum depth, ties broken by
   `(kind, name)`), slugified, plus a short hash of the node's kind and
   name — the deterministic key that is both the
   event's `cause_group.key` and the memory-slug suffix. A member whose anchor
   is unresolvable — no `name` in the target dict, or an untracked / ambiguous
   node (`NodeNotFoundError` / `AmbiguousNodeError`, the expected state for
   every non-k8s target today, since only the Kubernetes connector overrides
   `discover_topology`) — forms a singleton keyed on its own Sensor slug
   plus the first 8 hex characters of the Sensor id. So
   correlation degrades gracefully to one event per Sensor when topology
   has no data.
3. **Known noise** (`_is_suppressed`). Read the `checks-noise-<group-key>`
   tenant memory entry. The group is known noise only when the entry's
   metadata `re_escalate` is falsey. Decided on metadata only, with no LLM
   call. When the read fails, the step logs `checks_investigation_failed` and
   publishes nothing for that group.
4. **Publish** (`_publish_group` → `checks/events.py`). One
   `check.dashboard.changed` event per group, also for known noise
   (`known_noise: true`).

From here the change is an ordinary event. `events/matcher.py` starts the
agent of each matching trigger, checks the budget and the kill switch, and
lets only one run per trigger and cause work at a time. See
`docs/codebase/events.md`.

## The Dashboard's own text for the agent (#2721)

`check_dashboards.investigator_prompt` (migration `0069`, `text` NULL, capped
at 4096 characters by `DashboardCreate`) is an admin's text about what a
Dashboard means and where to look first. The event of a cause group carries it
as `investigator_prompt`. For a trigger with no `inputs`,
`events/normalizers/checks_events.py` `operator_section` puts it after the
event facts:

```
<<UNTRUSTED_AGENT_TEXT
…Dashboard, change, cause group, Sensors…
END_UNTRUSTED_AGENT_TEXT>>

## Operator instructions for this dashboard
<<<OPERATOR-PROMPT
…the admin's text…
OPERATOR-PROMPT>>>
```

- **Added, never a replacement.** The event facts always come first.
- **Marked.** The block says who wrote the text before it quotes it (OWASP
  LLM01, "separate and clearly denote untrusted content"). A marker inside the
  text is replaced, so the text cannot end its own block.
- **Only from a Dashboard event.** The same field in a webhook event or any
  other event stays inside the untrusted envelope.
- A `NULL` or blank text adds no block.

A trigger with its own `inputs` sends those inputs instead of the event facts,
and then this text is not sent either.

## Target-returned sensor evidence

A Sensor's `last_value`, `last_evidence` and sample rows come from the
monitored target, so a target could write instructions into them. No event
carries them. The event has the connector and the operation of each Sensor
(`connector_id`, `op_id`), so the agent can read the current state itself. The
event facts reach the agent inside the `wrap_untrusted_text` envelope
(`untrusted-text-envelope.md`), because Sensor and target names are data too.

## From the event to the stored finding (#6183)

A person makes an ordinary event trigger (kind `event`) for any agent, with a
filter on the `check.dashboard.changed` event. See
`examples/checks-investigator/` for the agent and the trigger. The agent's
grant is the starting grant set `read-everything`, picked when its login is
registered. The event drain starts the agent. The agent needs no memory or
mail rights, because MEHO stores and mails the finding:

- `events/drain.py` `_dispatch_event`: after the triggers fire, when the event
  is `agent_run.completed`, the drain calls
  `checks/findings.py` `record_finding_for_event`.
- That function acts only for a run that a Dashboard event trigger really
  started. It reads the stored run, not the event payload, and checks:
  - the run **succeeded**, is in the tenant, and a trigger started it. A direct
    run, or a run that another agent started, never counts, even with the
    same run key;
  - the run key `event:<trigger id>:c:<key>` names an event trigger of the same
    tenant and agent, and no cron or one-off trigger of the tenant carries that
    run key;
  - a `check.dashboard.changed` event with a cause group gives exactly this run
    key for that trigger (made the way the event matcher makes it) and passes
    the trigger's filter. The Dashboard and the group key come from this event.
    So a long key that the run key holds only as a hash still works. The
    step searches only the tenant's Dashboard events with the run key's
    coalesce key (for a hashed key: every event with a key over 200
    characters), so other events never hide the cause.

  The Dashboard must be in the run's tenant. The run's answer is parsed with
  `parse_finding`. Any other answer shape writes nothing.
- A finding is written to the memory entry `checks-noise-<group key>` and mailed to the Dashboard's `notify_email`.
- The drain marks the `agent_run.completed` event processed only after this
  step, so a restart can deliver it again. The memory entry keeps the run id.
  When it holds the finding of this run, or of a run that ended at the same
  time or later, the step stores and mails nothing. So a second delivery never
  sends a second mail and never replaces a newer finding.
- It never raises into the drain loop.

**Known noise.** The next event for that group has `known_noise: true` when the
finding says `re_escalate: false`. The example trigger filters on
`known_noise: false`, so it does not start.

## Move from the old start by agent name

Up to `v0.52.0` MEHO also started one enabled agent by its name
(`checks-investigator`, or the name in the setting
`CHECKS_INVESTIGATOR_AGENT`). That start is gone, together with the setting and
`CHECKS_INVESTIGATION_POLL_TIMEOUT_SECONDS`. To keep the agent working, create
the event trigger from `examples/checks-investigator/` for it before the
update. MEHO writes a warning at start when one of the two variables is still
set.

## The agent's login and grant

Create its agent principal with the starting grant set `read-everything`
(`meho agent-principal register checks-investigator --grants read-everything`,
see `agent-permission-grants.md`, "Starting grant sets"). The agent only reads.
The set gives `auto-execute` on every operation and target. The policy decides
which calls wait: with the default policy, anything above `safe` that the agent
tries waits for a person, and a `destructive` call always waits. An agent
with no grant runs nothing, so it needs this set. The definition then needs no
`starting_grants`: its agent already has a grant.

## Diagnose-only contract (the CRUX)

This wiring never executes a change op:

- `investigate.py` imports **no** operations dispatcher and calls no execution
  seam (a unit test asserts `operations.dispatcher` is absent from the module
  source).
- **The wrapper sends the finding email, not the agent (#2721).** The
  investigator is given no mail tool and no agent toolset exposes one (a unit
  test asserts `mail` is absent from every `agent/toolset*.py`). Mail is a
  side effect of a *deterministic* code path reading a *persisted* finding —
  not something the model can choose to do, address, or word. An agent that
  should send ad-hoc mail does so in its own run through `call_operation` on
  the `mail.*` connector under normal policy; that is a different seam,
  outside this module, and is exactly why #2717 made the transport a
  connector operation rather than a private helper.
- `recommended_action` is persisted as memory text only.
- With the default policy, any write op the **agent** attempts is not
  executed by this wiring: the policy gate parks it as a durable
  `ApprovalRequest` (`operations/approval_queue.py`, #817), because the
  default policy makes every agent call above `safe` wait for a person
  (`policy/model.py`). An admin's policy can let agents run `caution` and
  `dangerous` calls at once; a `destructive` call always waits.
  Approval + execution is a separate, operator-driven step (R2
  territory), not this hook.

The topology reads and memory read/write run under a synthetic per-tenant
`Operator` confined to the Sensor's own tenant — no cross-tenant reach, the
#2505 runner precedent. Its role is `TENANT_ADMIN` because the closed-loop
noise-suppression policy is a **tenant-shared** memory write (the memory RBAC
matrix restricts `TENANT`-scope writes to `tenant_admin`); that operator never
dispatches an op, and the agent run authenticates independently as its own
principal, so no execution path inherits the role.

## Dependencies

- `meho_backplane.checks.rollup` (#2506) — the pure five-state fold reused for
  transition detection; `meho_backplane.checks.dashboard_repository` —
  `members_by_dashboard`.
- `meho_backplane.checks.events` — writes the events to the outbox.
- `meho_backplane.events.matcher` / `events.drain` — start the agent of a
  matching trigger and hand the ended run to `checks/findings.py`.
- `meho_backplane.topology.query.find_dependencies` — forward blast-radius
  closure (PG-only recursive CTE; correlation degrades to singletons where
  topology has no data).
- `meho_backplane.memory.service.MemoryService` — the known-noise entry (read
  before the publish, written with the finding).
- `meho_backplane.checks.notify` — the finding mail (#2721). The import is
  strictly one-directional (`investigate` → `notify`); the notifier projects
  both notice kinds into its own dataclasses rather than importing
  `ChecksFinding`, which would be a cycle.
- Migrations: `0069` adds `investigator_prompt` (#2721). The
  `last_rollup_state` memo column is #2506's DDL and `notify_email` /
  `notify_min_state` are `0068`'s (#2719); this hook is the memo's only
  writer and reads the other three.

## Known issues / boundaries

- **No sensor→graph-node link for non-k8s targets.** Only the Kubernetes
  connector discovers topology, so most Sensors fall to the singleton
  (per-Sensor) path today; correlation grows automatically as more connectors
  discover topology. Anchor resolution is exact-name only (no alias
  resolution) — an alias-referencing target does not correlate.
- **Concurrency.** Two members of one Dashboard evaluated near-simultaneously
  give one set of events over the settled member set: each transition is
  claimed under a transaction-scoped per-`(tenant, dashboard)` advisory lock,
  and the memo transition is an atomic compare-and-swap whose `rowcount` is
  the claim token, so exactly one caller publishes even across replicas
  (#2575). A member that has not yet committed when the winning claim reads
  the membership is not in that set; it gives its own event on its next
  worsening edge.
- **Several causes at once.** Each cause group is its own event and can start
  its own run. The budget check reads only recorded spend, so runs that work
  at the same time can together pass a token or cost cap. The request count
  includes runs in progress.
- **Remote Sensors.** Investigation of remote / isolated-network Sensors
  (#2415 gateway workload) is out of scope here (soft link).

## References

- Initiative #2416 (binding design), Task #2507, parent goal #221. Builds on
  Sensor #2503, assertion evaluator #2504, runner #2505, dashboard/rollup
  #2506. Serial-fan-out-vs-budget-gating decision: #2576 (follow-up from the
  #2507 review). Operator prompt + emailed finding: Initiative #2716, Task
  #2721 (on #2717's transport and #2719's `notify_email`).
- OWASP LLM Top 10, LLM01 Prompt Injection —
  <https://genai.owasp.org/llmrisk/llm01-prompt-injection/> ("separate and
  clearly denote untrusted content to limit its influence on user prompts").
- Grants: the starting grant set `read-everything` (`agents/grant_sets.py`).
- Code: `checks/investigate.py`, `checks/events.py`, `checks/findings.py`,
  `events/matcher.py`, `events/drain.py`,
  `events/normalizers/checks_events.py`.
