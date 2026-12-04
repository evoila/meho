# Checks operator email (`checks/notify.py`)

## Overview

When a check Dashboard's five-state rollup crosses an edge,
`meho_backplane.checks.notify` mails the Dashboard's configured
recipient(s) — **in both directions**. An operator paged for `critical`
gets the all-clear when the Dashboard recovers, which is what Prometheus
Alertmanager's `send_resolved` provides and what #2716 made a binding
decision for this layer.

Since #2764 `notify_email` may carry **more than one** comma-separated
address. The identical mail fans out to every recipient in one
`send_email` call; each entry is screened individually against the
`MAIL_RECIPIENT_ALLOWLIST` floor (`_allowed_recipients`), so one refused
recipient drops only itself and never silences delivery to the
allowlisted rest.

Since #5068 the notifier also sends a **new problem** mail: when one
member Sensor gets worse while the Dashboard's overall state stays the
same (a Dashboard already `critical` because of one Sensor used to hide
every later problem on it). See "The new problem mail" below.

**A new Dashboard's first state (#6008).** A Dashboard starts with no
recorded state. Members that have not reported yet count as `unknown`,
and `unknown` rolls up to `degraded`. So the first check run of a new
Dashboard can look `degraded` only because its other Sensors have not
run, or because their results are not confirmed yet (a Sensor with
`retry_times` keeps its old state until enough equal results came in).
While the state is `degraded` or `critical` and every failing member is
only waiting for its first confirmed result, MEHO records no state for
the Dashboard and sends nothing: no mail, no investigation, no broadcast
event. A member waits when it never ran, or when its results still wait
for confirmation. A member that ran and reports `unknown` (a timeout or
a run error, with no result waiting for confirmation) is a real failure,
not a wait. This holds
for every check run in the wait, not only the first one. The first `ok`
state is then recorded, also without a mail or event. The first real
failure after that is a normal change from `ok` and alerts. When a
member already really fails while the Dashboard has no state yet, the
alert goes out at once, as before.

**A member added to a Dashboard that already has a state (#6711).** The
same wait holds when a Dashboard already has a state, for example `ok`,
and you add a Sensor to it. The new Sensor has not run, so it counts as
`unknown` and the Dashboard would fold to `degraded`. While every failing
member only waits for its first confirmed result (it never ran, or its
results wait for confirmation), MEHO claims no change. The stored state
stays, and nothing is sent: no mail, no investigation, no broadcast event.
The member memos stay as they are. Only a Sensor that never had a
confirmed state (`state_since` is empty) can wait. A Sensor that had one
and now reports `unknown` alerts at once, also while new results wait for
confirmation. A first result of `unknown` counts as a confirmed state too:
it changes no state, but result recording sets `state_since` to the
Sensor's `created_at`. With a `for_seconds` hold, such a Sensor alerts as
`degraded` once `created_at` plus `for_seconds` has passed.

The wait has a limit. It ends at the first of these two times:

- The Sensor is overdue: its `next_fire_at` plus the 60 seconds of grace
  the rollup uses (`_STALE_GRACE_SECONDS`). This catches a Sensor that
  never runs.
- A fixed time that a running Sensor cannot move: its first due time after
  `created_at`, plus one full confirmation window, plus the same 60
  seconds. The first due time counts at most one day after `created_at`,
  so a rare cron (for example once a year) does not move the end far out.
  The window has `retry_times` + 1 steps. Each step is
  `retry_backoff_seconds`, plus the 30-second run time limit, plus one
  runner tick (`SENSOR_RUNNER_TICK_INTERVAL_SECONDS`), so slow runs do not
  end the wait before a healthy result is confirmed. This catches a
  Sensor that runs but never gets a confirmed result, for example when
  its results flip between `degraded` and `critical`.

After that the Dashboard alerts as `degraded`. A new
member whose first confirmed result is `degraded` or `critical`, and
another member that really fails at the same time, alert at once. On a
new Dashboard (no state) the wait has no time limit, but there too only a
Sensor that never had a confirmed state can wait.

The notifier is the second, independent consumer of #2507's transition
claim. The first is the diagnose-only investigator
(`docs/codebase/checks-investigator.md`), which fires on a **worsening**
edge only. Both read the same compare-and-swap on
`check_dashboards.last_rollup_state`; neither knows about the other.

Delivery goes through the `mail.*` connector's shared
`transport.send_email()` (`docs/codebase/connectors-mail.md`), so the
deployment-level `MAIL_RECIPIENT_ALLOWLIST` floor applies here exactly as
it does to an agent-dispatched `mail.send`. An empty allowlist means the
notifier is inert — there is no path around the floor.

Since #2721 this module renders a **second notice kind**: the
investigator's finding, once the run is terminal and its
noise-suppression policy is persisted. Both kinds share one task set, one
never-raise posture, and one header-safety fold, so the delivery contract
is stated once. The distinction that matters is *who sends*: the finding
mail is sent by this deterministic wrapper, never by the agent — the
investigator has no mail tool and no agent toolset exposes one. An agent
that should send ad-hoc mail does so through `call_operation` on the
`mail.*` connector under normal policy, which is a different seam.

## Key types

- `notify_dashboard_transition(notice)` — the awaitable that applies the
  threshold rule, builds the message, and calls the transport. **Never
  raises** an ordinary exception; `asyncio.CancelledError` is a
  `BaseException`, so it still propagates and a tracked task can be
  cancelled at shutdown.
- `schedule_dashboard_notification(notice)` — spawns the above as a
  tracked fire-and-forget `asyncio.Task`. What `investigate.py` calls.
- `DashboardNotice` — the detached input: dashboard id, name, the
  `previous -> current` edge, the two config columns, and the non-green
  members. Built inside the claim transaction while the ORM row is live.
  Since #5068 it may carry a `member_change`; the notice is then a "new
  problem" notice and `previous`/`current` are both the Dashboard's
  unchanged state.
- `MemberChange` (#5068) — the one member that got worse: sensor id, name,
  and its `previous -> current` edge as the Dashboard counts it.
- `NotifyMember` — one non-green member as the mail renders it (name,
  effective state, last value, last evidence). A notifier-owned
  projection, not a reuse of the investigator's briefing snapshot: this
  module must not import `investigate`, which imports *it*.
- `_NOTIFY_RANK` — `ok`/`skip` = 0, `unknown`/`degraded` = 1,
  `critical` = 2.
- `notify_finding(notice)` / `schedule_finding_notification(notice)`
  (#2721) — the finding-mail twins of the two functions above, with the
  same never-raise and fire-and-forget contracts.
- `FindingNotice` — the detached finding: dashboard id + name, `run_id`,
  verdict, summary, evidence, recommended action, and the resolved
  recipient. A notifier-owned projection of `ChecksFinding` for the same
  reason `NotifyMember` is one — importing `investigate` would be a
  cycle.

## Configuration (per Dashboard)

Two columns on `check_dashboards`, added by migration `0068`
(`investigator_prompt`, migration `0069`, belongs to the briefing, not to
delivery — see `docs/codebase/checks-investigator.md`):

| Column | Type | Meaning |
|---|---|---|
| `notify_email` | `text` NULL | One or more comma-separated recipients (#2764), each `EmailStr`-validated on the way in and stored comma-joined. **NULL = notifications off**, the state every pre-#2719 row backfills to. |
| `notify_min_state` | `text` NOT NULL, default `'critical'`, CHECK `IN ('degraded','critical')` | The floor an edge must reach. |
| `no_answer_state` | `text` NOT NULL, default `'degraded'`, CHECK `IN ('degraded','critical')` | What a member check without an answer counts as (migration `0201`). See "A check without an answer" below. |

The `notify_email` column type is unchanged by #2764 — a lone address is
stored and read back verbatim, and pre-#2764 single-address rows keep
working — so no migration was needed. The wire schema
(`DashboardCreate.notify_email`) caps the list at `_MAX_NOTIFY_RECIPIENTS`
(16); a Dashboard needing more mailboxes wants a distribution-list alias.

`notify_min_state`'s vocabulary is deliberately narrower than
`CheckState`: `ok` as a floor would mail on every edge, and
`skip` / `unknown` are not severities a threshold is meaningful at. The
model, the wire `NotifyMinState` Literal, and the migration's frozen
tuple are pinned against each other by drift guards in
`tests/test_db_dashboard.py`.

Both are set at Dashboard create and can be changed later with an edit.
Surfaces: `POST /api/v1/checks/dashboards` (body fields; each
comma-separated `notify_email` entry is `EmailStr`-validated → 422 naming
a malformed one) and
`meho dashboard create --notify-email --notify-min-state` (the CLI
forwards the raw comma-separated string; the server splits and validates
each entry). To change them: `PATCH /api/v1/checks/dashboards/{id}`
(`checks/dashboard_edit.py`) or `meho dashboard edit --notify-email`,
`--notify-off` (sends an empty `notify_email`, which turns mail off) and
`--notify-min-state`. The edit checks the addresses the same way
(`normalise_notify_email` in `checks/dashboard_schemas.py`).

Each recipient must be a plain address: the part before the `@` may
hold only letters, digits and `.`, `_`, `+` and `-`
(`connectors/mail/allowlist.py`). MEHO refuses any other recipient
before it connects to the mail server.

## A check without an answer (`no_answer_state`)

A Dashboard has one setting for a member check that got no answer from
its system. The values are `degraded` (the default) and `critical`. The
rule is in `checks/rollup.py` (`evaluate_member`); both the read path
(`checks/dashboard_service.py`) and the alert path
(`checks/investigate.py`) pass the Dashboard's value to it.

With `critical`, a check counts as `critical` only in two cases:

- Its last confirmed result is `unknown` (`last_state = 'unknown'` and
  `state_since` is set). Its `for_seconds` hold time applies, as for
  every failing result.
- MEHO paused it after refused sign-ins
  (`status_reason = 'auth_failed:ConnectorAuthError'`). It counts as
  `critical` at once, with no hold time: MEHO does not run it again, so
  no later result could end a hold. It is not left out of the Dashboard.

In every other case a check counts as with the default:

- A late check (past `next_fire_at` plus 60 seconds) counts as
  `degraded`.
- A check that never ran, and a first reading that still waits for its
  confirmation (`state_since` not set), count as `degraded`.
- A check that a person paused is still left out (`skip`).
- The check's own `severity` still limits what it adds.

The stored state and the mails change only when a member check posts a
result. Every `critical` that the setting causes starts with such a
result (the `unknown` result, or the result that made MEHO pause the
check).

With a hold time (`for_seconds`), the page and the mail can come at
different times. The page works out the state each time someone reads
it, so it can show the new state as soon as the hold time ends. The mail
(when the edge reaches `notify_min_state` and `notify_email` is set)
goes out with the next result of a check of that Dashboard. For a
Dashboard of daily checks, that can be the next day. A hold time of 0
sends the mail with the result itself. This is the same for every
failing state, not only for this setting.

With `degraded` the Dashboard works as before: `unknown` counts as
`degraded`, and every paused check is left out.

So a daily Dashboard that asks only "does every system still answer" can
use `no_answer_state=critical` with `notify_min_state=critical`. When a
system stops answering, the Dashboard turns red and sends one mail. When
MEHO pauses the check after the third refused sign-in, the Dashboard stays
red and sends no recovery mail. After the check is resumed and a read is
good, the Dashboard turns green and the all-clear mail goes out.

What it cannot tell: MEHO stores every failed call of a check as
`unknown`, whatever the reason. So with `critical` the Dashboard also
turns red for a rate limit, a policy refusal, a call that waits for
approval, a connector error or a timeout. A satellite runner that is
away counts too: MEHO stores `unknown` on each active check of that
runner (reason `runner_stale`), so a Dashboard with `critical` turns red.
The setting says only "this check got no answer". It says nothing
about why. The result details of the check (`last_evidence`) keep the
reason.

Where to set it:

- Create: `POST /api/v1/checks/dashboards` (`no_answer_state`), or
  `meho dashboard create --no-answer-state critical`.
- Edit: `PATCH /api/v1/checks/dashboards/{id}`, or
  `meho dashboard edit <id> --no-answer-state critical`. The audit row
  records the old and the new value.
- Dashboard file: `dashboard.no_answer_state`. The export leaves the field
  out when it is `degraded`, so a file at the default still imports on an
  older MEHO. An import of a file without the field sets `degraded`.

A Dashboard and its member checks are judged per Dashboard. One check on
two Dashboards can be `critical` on one and `degraded` on the other. No
MCP tool sets or shows the setting.

## The sensor paused mail

When the runner pauses a Sensor because its target refused the login several
times in a row (`docs/codebase/sensor.md`, "Pause after refused logins"),
`checks/park_notify.py` mails a warning. Reason: `target_credential_stale`.

- It goes to the `notify_email` of every Dashboard that holds the Sensor,
  one mail per Dashboard. A Dashboard without `notify_email` gets none; when
  no Dashboard has one, MEHO logs `checks_park_mail_no_recipient`.
- `notify_min_state`, flap suppression and acknowledgements do not apply:
  the pause is not a state edge, and it happens once per pause.
- It uses this module's recipient check (`_allowed_recipients`) and task set,
  so the shutdown and the test drain cover it. Each attempt is recorded with
  `record_mail_result` (the `last_mail_*` columns and the audit row; the
  audit row's `sensor` field carries `status: paused` and the reason).
- It does not depend on `CHECKS_AGENT_EVENTS`. It never raises.

## The notify rule

```
notify  <=>  max(rank(previous), rank(current)) >= rank(notify_min_state)
```

Symmetric in the two states, which is what makes recovery notify. At the
default floor of `critical`:

| Edge | Mails? | Why |
|---|---|---|
| `ok -> critical` | yes | `critical` side clears the bar |
| `critical -> ok` | yes | all-clear; the `critical` side still clears the bar |
| `ok -> degraded` | no | neither side reaches `critical` |
| `degraded -> ok` | no | same |
| `ok -> unknown` | no | `unknown` ranks with `degraded` |
| `critical -> skip` | yes | the `critical` side, not the `skip` side |

At `notify_min_state='degraded'` every `no` row above flips to yes —
including `ok -> unknown`, since `unknown` shares rank 1 with
`degraded`. `skip` never clears the bar on its own at any floor.

## Control flow

1. **The claim** (`investigate._claim_dashboard_transition`). Unchanged
   mechanism: per-`(tenant, dashboard)` advisory lock, member fold under
   the lock, compare-and-swap of the memo. Since #2719 it returns a
   `_ClaimedTransition` for **both** directions instead of discarding the
   improving edge, carrying a prebuilt `DashboardNotice`. Since #5068 the
   same transaction also compare-and-swaps each member's counted state
   on the link row (`check_dashboard_sensors.last_member_state`) and
   returns one "new problem" `DashboardNotice` per member that got worse
   while the Dashboard's state stayed the same (`_claim_member_changes`).
   When the Dashboard's state did move, the members that got worse ride
   along on the Dashboard notice instead (`member_changes`), and a caller
   that lost the Dashboard edge leaves the member memos to the winner.
2. **Routing** (`investigate._process_transition`). The worsening filter
   that used to live inside the claim now sits at this single site,
   unchanged in meaning: `worsening and non_green` → investigator. Every
   claimed edge → `schedule_dashboard_notification`. Every "new problem"
   notice → `schedule_dashboard_notification` as well, and nothing else:
   a member change never reaches the investigator.
3. **Threshold + flap window + screen + send**
   (`notify_dashboard_transition`). Unset recipient short-circuits; a
   recovery crossing clears the Dashboard's flap windows; then the rank
   rule; then the #2732 suppression claim (see below); then per-entry
   allowlist screening (`_allowed_recipients`, #2764); then one
   `send_email` fan-out to the survivors. Screening sits **after** the
   suppression claim, so the claim stays per-edge (one window covers all
   recipients) and the attempt-based contract is unchanged. A Dashboard
   mail that won its claim also claims the member window of every
   non-green member its body lists (`_claim_member_windows`, #5068) —
   only the shown members, never one the `_MAX_MEMBER_LINES` cut dropped;
   a Dashboard mail that lost its claim mails its `member_changes` riders
   one by one as "new problem" notices instead (see below).
   Since #4128 a warning (a notice whose state is `unknown`,
   `degraded` or `critical`) is skipped before the flap window when every
   Sensor it is about has an active acknowledgement: the member of a
   "new problem" notice, or the non-green members of a Dashboard notice.
   A notice with no member is never skipped. The log is
   `checks_notify_skipped_acknowledged`. An all-clear is still sent. If
   the acknowledgement read fails, the mail is sent
   (`checks_notify_acknowledgement_read_failed`). The acknowledgement
   ends when the Sensor gets worse, in the same transaction as that
   result, before this check runs, so the worse state mails. When the
   acknowledgement's time is up and the Sensor still fails, no memo
   moves, so the runner tells the transition detector
   (`investigate_on_transition(acknowledgement_expired=True)`), which
   builds an "acknowledgement ended" change (`MemberChange` with
   `acknowledgement_ended`, both states the member's counted state) for
   each of the Sensor's Dashboards: its own notice when the Dashboard
   state did not move, a rider on the Dashboard mail when it did. The
   mail reads "acknowledgement ended, `<member>` still `<state>`" and
   runs the same gates as a "new problem" notice, with one difference:
   the flap window never holds it back. The warning that was
   acknowledged claimed the member's window before the acknowledgement,
   so a short acknowledgement would end inside it. The notice still
   claims that window when it is free, but it is sent whether or not
   the claim wins. The runner sends it once per ended acknowledgement.
   A member that is green as the Dashboard counts it, or that also got
   worse with that result, gets no such change.
4. **Outcome logging.** `checks_notify_sent` (info, with
   `recipient_count`) on delivery; `checks_notify_failed` (warning, with
   the transport's stable reason code) on a `sent=False` result or an
   unexpected exception; `checks_notify_recipient_refused` (warning, #2764)
   for each configured recipient the allowlist drops;
   `checks_notify_no_allowed_recipients` (warning, #2764) when every
   configured recipient is refused and there is nothing to send;
   `checks_notify_skipped_unconfigured` /
   `checks_notify_skipped_below_threshold` /
   `checks_notify_suppressed` (info) on the short-circuits;
   `checks_notify_suppression_failed` (warning, `phase` = `claim` or
   `clear`) when Valkey misbehaves and the fail-open path runs. All are
   at info or above because a claimed edge is a rare event and "no mail
   arrived" is a question the log has to be able to answer.

## The new problem mail (#5068)

**What goes wrong without it.** The edge rule only looks at the
Dashboard's overall state, which is the worst state of its members. A
Dashboard that is already `critical` because of one Sensor does not change
when a second Sensor turns `critical`, so no mail went out and the new
problem stayed unseen behind the old one.

**The rule.** MEHO also mails when one member gets worse while the
Dashboard's overall state stays the same:

- The member's state is the one the Dashboard counts: after the Sensor's
  `severity` cap and after its `for_seconds` hold (`rollup.evaluate_member`'s
  `effective_state`). A held member counts as `ok` until the hold ends; a
  `severity=degraded` member never counts as more than `degraded`.
  When the hold ends, the page shows the new state at once. The mail,
  if its gates pass, goes out with the next result of a check of that Dashboard (see
  "A check without an answer" above). A hold of 0 sends the mail with the
  result itself.
- "Worse" means `ok`/`skip` → `degraded`/`critical`, or `degraded` →
  `critical` (`investigate._is_worsening`, the same rank the investigator
  uses). A member recovering while the Dashboard stays red is memoised
  but not mailed.
- The Dashboard's `notify_min_state` floor applies to the member's **new**
  state: at the default `critical` floor, a member turning `ok → degraded`
  stays silent; at `degraded` it mails.
- When the member's change also moves the Dashboard's overall state, the
  Dashboard mail goes out and lists every non-green member. The members
  that got worse ride along on that notice (`member_changes`). They get
  their own "new problem" mail only when the Dashboard mail is suppressed
  by its flap window: for example A turns `critical` (mail) and drops to
  `degraded` (mail), then B turns `critical` for the first time inside the
  same window. The Dashboard edge `degraded -> critical` is suppressed by
  A's earlier mail, so B is mailed on its own, once, through B's own
  window. Without this, B's memo would advance and B would never mail.

**Where the memo lives, and why.** Each link row
(`check_dashboard_sensors`) carries `last_member_state`, added by
migration `0116`: `text` NULL, CHECK over the five-state vocabulary. It
sits on the link row and not on the `sensor` row because one Sensor can
be a member of several Dashboards, each with its own recipients and
floor, so each Dashboard needs its own memo. It is a durable column and
not a Valkey key because the mail must go out exactly once also when two
MEHO copies run: the claim already holds the per-`(tenant, dashboard)`
lock, and the member memo is moved with the same conditional `UPDATE`
(`_claim_member_state`, `IS NOT DISTINCT FROM` the value this caller
read). Only the caller whose `UPDATE` moved the row owns the notice.
Members whose state did not move issue no write, so a steady Dashboard
costs nothing extra per evaluation.

**NULL means "not counted yet".** Every link row from before `0116`
starts NULL, and the first claim after the upgrade records each member's
current state **without mailing**. An upgrade therefore never sends a
burst of "new problem" mails for problems that are already visible on the
Dashboard. A brand-new Dashboard never hits this case: its first
evaluation is always a Dashboard edge (`NULL → state`), which records
every member and sends the Dashboard mail, unless the first state is
only "waiting for members" (see above).

**Message shape.** Subject:
`[MEHO] <dashboard>: new problem <sensor> <previous> -> <current> (dashboard still <state>)`.
The Sensor name is folded like the Dashboard name (header safety). Body:
the Dashboard, `State: <state> (unchanged)`, `New problem: <sensor>
<previous> -> <current>`, then the usual non-green member blocks with the
new member **first** and marked `(new)`, so the member-line limit
(`_MAX_MEMBER_LINES`) can never drop it. When the mail is the fallback
for a suppressed Dashboard mail, the subject says `(dashboard <previous>
-> <current>)` and the body `State: <previous> -> <current>` instead.

**Cool-down.** The #2732 window applies per `(tenant, dashboard, sensor,
state)`: key `meho:checks:notify:<tenant>:<dashboard>:member:<sensor>:<state>`,
same `SET NX EX`, same `CHECKS_NOTIFY_SUPPRESSION_WINDOW_MINUTES`, same
fail-open posture. A member that recovers and fails again inside the
window is suppressed (`checks_notify_suppressed` with `member_name`).
A Dashboard mail that goes out claims the same key for every non-green
member its body shows (`_claim_member_windows`): the recipient was just
told about that member at that state, so neither a later fallback nor a
recover-and-fail-again mails it again inside the window. `_shown_members`
decides the list for both the body and the claims, so a member the
`_MAX_MEMBER_LINES` cut left out of the mail is not claimed: its next
problem inside the window still mails as a new problem. Member keys are
not cleared by a Dashboard recovery; they expire on their own. Escalation
is a different state and therefore a different key, so `degraded →
critical` on the same member mails at once.

**Logs.** The same events as the Dashboard mail (`checks_notify_sent`,
`checks_notify_skipped_below_threshold`, `checks_notify_suppressed`, …)
with `previous_state`/`current_state` being the member's edge, plus
`member_name` and `member_sensor_id`.

## Flap suppression (#2732)

A member Sensor whose evaluation stops updating derives `unknown`
(stale grace, `checks/rollup.py`) and returns to its real state when it
evaluates again, so a Dashboard sitting at `critical` re-crosses
`critical <-> unknown` — each crossing a genuine claimed edge. Since
#2732 delivery (not the claim) is bounded by a per-`(tenant, dashboard,
state)` window:

- **Mechanism.** The first crossing into a non-green state claims a
  Valkey key — `meho:checks:notify:<tenant>:<dashboard>:<state>`, one
  atomic `SET NX EX`, the #2718 advisory's idiom (`checks/advisory.py`)
  minus the caller segment. The key also carries **no recipient
  segment**: the claim is per edge, so one window covers every recipient
  of a multi-recipient Dashboard (#2764) — N recipients cannot burn N
  windows. Repeat crossings into the **same** state inside the window
  lose the claim and log `checks_notify_suppressed`. The Valkey TTL key
  *is* the state — nothing durable; a Valkey flush re-arms every window.
- **Knob.** `CHECKS_NOTIFY_SUPPRESSION_WINDOW_MINUTES`, default 30.
  `0` disables suppression entirely (one mail per claimed edge, the
  pre-#2732 behaviour) and short-circuits before any Valkey call.
  Deployment-level, like the SMTP block — not per Dashboard.
- **Escalation is never suppressed.** A different state is a different
  key: `degraded → critical` mails immediately after a recent
  `degraded` notice.
- **Recovery is never suppressed, and it resets the windows.** A
  crossing into a rank-0 state (`ok`/`skip`) is exempt from the claim,
  and it `DEL`s the Dashboard's three suppressible-state keys — even
  when the recovery edge itself is below the floor and sends nothing
  (`degraded → ok` at the default `critical` floor). The incident after
  an all-clear is a new incident; its first crossing always mails.
- **Fail-open.** Any Valkey error on claim or clear warn-logs
  `checks_notify_suppression_failed` and the notification is sent. A
  missed alert is worse than a duplicate.
- **Attempt-based.** The key is claimed *before* the send (atomic
  check-and-claim; claiming after would race a slow SMTP session
  against the next flap edge), so a send that fails inside a window is
  not retried by the next same-state crossing — the #2719
  one-attempt-per-claimed-transition contract, per window. The failure
  is warn-logged either way.
- **Delivery only.** The memo compare-and-swap and the investigator's
  fire gate see every edge, suppressed or not. Checks publish no
  Broadcast event (see `checks-broadcast.md`). Finding mail is not flap-suppressed — its
  volume control is the investigator's fire gate.

## Three anti-flap layers (#2799 composition)

The delivery window above is one of three independent layers; they
compose, none rediscovers another:

1. **Confirmation retries (#2799, upstream of everything).** Per-sensor
   `retry_times` × `retry_backoff_seconds`: `record_sensor_result`
   commits a *sensor* state change only after consecutive confirming
   re-checks (soft/hard states, `docs/codebase/sensor.md`). An
   unconfirmed transition never reaches the projection, so the rollup
   CAS, this notifier, the investigator, and the advisory are all
   gated for free — fewer, better edges arrive here.
   This is what suppresses the observed one-flaky-reading incident: the
   two nuisance mails were first crossings into *distinct* states,
   which the #2732 window deliberately never suppresses.
2. **`for_seconds` hold (#2506, fold-side).** Duration-based, at the
   dashboard rollup read path: a confirmed-but-young failing state
   contributes `ok` until it has held. Since #2799, `state_since` marks
   the *confirmed* instant, so the hold measures confirmed time on top
   of confirmation.
3. **Delivery window (#2732, this file).** Bounds repeat *same-state*
   mails per `(tenant, dashboard, state)`; claim-side consumers see
   every edge. Unchanged by #2799 — it just sees fewer edges.

## Message shape

Subject: `[MEHO] <name>: <previous> -> <current>`, with an
`all clear - ` prefix when no member is non-green.

Body: the Dashboard name, the edge, then one block per non-green member
(name, effective state, last value, last evidence). Capped at
`_MAX_MEMBER_LINES` (20) members with an "N further member(s) not shown"
footer, and each untrusted field clipped at `_MAX_FIELD_CHARS` (200).

**Header safety.** A Dashboard name is operator-authored free text with
no newline constraint at the database, and the transport's in-process
entry point raises `ValueError` on a subject carrying a line break (only
the dispatched `mail.send` path gets the single-line parameter screen).
The subject therefore folds every control character out of the name, so
a crafted name cannot inject an SMTP header. The body is a MIME payload,
not headers, so its fragments need bounding rather than folding.

### The finding mail (#2721)

Subject: `[MEHO] investigation <verdict>: <name>` — verdict first,
because that is the triage bit a filter rule routes on.

Body: the Dashboard, the verdict, the `run_id`, then `## Summary`,
`## Evidence`, and `## Recommended action`. Deliberately the same section
order as the memory entry `_render_finding_body` writes for the same
finding, so the mail and the memory entry read as one shape, and the
`run_id` is carried so the recipient can pull the full durable run.

The recommended action rides along **only for an `actionable` verdict** —
the same gate the memory entry applies — and carries the diagnose-only
disclaimer with it. Bounds differ from the transition mail because the
inputs differ: `ChecksFinding.summary` is model output with no schema
length, so summary and action are truncated at `_MAX_FINDING_CHARS`
(4000, large enough that the diagnosis survives) and evidence is capped
at `_MAX_EVIDENCE_LINES` (20) lines each clipped at `_MAX_FIELD_CHARS`.

Gating: the finding mail fires on `notify_email` alone. There is
deliberately **no** `notify_min_state` check — that floor is defined over
a transition *edge* (`max(rank(previous), rank(current))`) and a finding
is not an edge. The volume control is the investigator's own fire gate,
already far narrower than any state floor: a finding exists only when the
edge worsened into a non-green state with an actively-failing member, the
correlated cause was novel, no run for it was in flight, and the budget
gate admitted it.

#2721's review flagged the operator surprise in this and #2732 re-put
the question; the decision is to **keep the no-floor shape**, and this
paragraph is its record. The surprise, stated plainly: an operator on
the default `critical` floor can receive finding mail about a
`degraded` Dashboard whose transition mail was silent. That is
intended — the floor tunes *paging* volume on a per-edge signal that
can fire often, while a finding is a rare, budget-gated diagnosis that
exists precisely because something worsened; a recipient who configured
`notify_email` and an investigator wants the diagnosis. Gating it on
the floor would silently discard completed investigations, and there is
no separate per-Dashboard knob because no consumer has asked for one.
For the same fire-gate reason, findings are exempt from the #2732 flap
window (`test_finding_mail_has_no_state_floor_and_no_flap_window` pins
both exemptions).

## Failure posture

Fire-and-forget in two senses:

- **Off the caller's path.** The send runs as a tracked background task,
  because the transport bounds one SMTP session at 30 seconds. For a
  transition that keeps it off the check runner's persist path (which
  awaits `investigate_on_transition` inline in `_persist_outcome`); for a
  finding it keeps it out of the investigator's *serial* cause-group loop,
  where an inline session would delay the next group's diagnosis, not just
  its mail. Strong references live in `_NOTIFICATIONS` (one set, both
  kinds) so a task cannot be garbage-collected mid-flight;
  `_await_pending_notifications()` is the deterministic test drain for
  both.
- **Never raises.** A refusal, an unconfigured SMTP block, a delivery
  failure, or an unexpected exception is logged and swallowed.
  `asyncio.CancelledError` is the deliberate exemption — it propagates,
  so lifespan shutdown tears a tracked task down cleanly. A broken
  MTA cannot convert a committed transition claim into a persist-path
  failure — contract parity with `investigate_on_transition` — and a
  broken MTA cannot cost the tenant the noise-suppression policy write
  the finding mail is ordered after.

## When alert mails fail: where to look

A failed alert mail is not only a log line. Check these, in order:

1. **`meho dashboard show <dashboard>`**. The `last_mail:` line gives the
   time of the last mail attempt, and either `sent` or
   `not sent (<reason>)`. The console page of the Dashboard shows the same
   line (`Last alert mail`). No line means the Dashboard never tried to
   send a mail.
2. **The audit log** keeps one row for every attempt, sent or failed, so
   you can look back over a night. For example:

   ```bash
   meho audit query --op-id checks.alert_mail --since 12h
   meho audit query --op-id checks.alert_mail --result-status error
   ```

   Each row has the time, and in its payload: `dashboard_id`,
   `dashboard_name`, the Dashboard's `previous_state` and `current_state`,
   `sent` and `result` (`sent`, or the reason below), `to` (the
   recipients the mail went to, as plain addresses, the same way a
   `mail.send` record shows them), `refused` (the recipients the allowlist
   dropped) and `subject`. A "new problem" or "acknowledgement ended" mail
   also has `sensor`: the Sensor's id, name and its own old and new state.
   The mail body is never stored. The row's principal is
   `system:checks-notify`. A sent mail has status `200` (result `ok`), a
   failed one `502` (result `error`).
3. **The metric `checks_alert_mail_total{result=...}`** on `/metrics`. It
   counts every attempt: `result="sent"`, or the reason of the failure.
   Alert on a rising count of any other result.
4. **The log line `checks_notify_failed`**, which carries the same reason
   and the Dashboard id.

The Dashboard keeps the last attempt only: a later success replaces a
failure there. The audit log keeps every attempt. Both are written in one
transaction. When that write fails, MEHO logs
`checks_mail_result_record_failed`; the metric still counts the attempt.
The code is `checks/mail_result.py`; the columns are
`check_dashboards.last_mail_at`, `last_mail_sent` and `last_mail_reason`.

Reasons you can see:

| Reason | What it means |
|---|---|
| `smtp_connect_error` | MEHO could not reach the mail server (refused, name not found, or timeout). A blocked mail port gives this. |
| `smtp_auth_error` | The mail server refused the login. |
| `smtp_auth_requires_tls` | A user name is set but the connection is not encrypted. |
| `smtp_tls_error` | The mail server certificate was not accepted. |
| `smtp_recipients_refused` | The mail server refused every recipient. |
| `smtp_error` | Any other mail server error. |
| `smtp_unconfigured` | The SMTP host or the sender address is not set. |
| `not_in_recipient_allowlist` | The transport refused a recipient. |
| `no_allowed_recipients` | Every recipient of the Dashboard is outside the allowlist, so nothing was sent. |
| `unexpected_error` | An unexpected error in MEHO. See the log for the trace. |

Only the Dashboard mail (including the "new problem" mail) is recorded.
Mails that are skipped on purpose (no recipient, below the threshold, held
back by the flap window, acknowledged) are not attempts and leave no row.
The finding mail is not recorded yet; its failure is still only a log line
(`checks_finding_email_failed`).

Delivery and the claim are independent: the memo advances whether or not
the mail lands. That is deliberate — re-deriving "did anyone get told"
from the memo would mean re-mailing every unchanged evaluation.

## Dependencies

- `meho_backplane.connectors.mail.transport.send_email` — the only
  delivery path.
- `meho_backplane.checks.investigate` — imports this module (never the
  reverse) and owns the claim.
- `check_dashboards.notify_email` / `notify_min_state` — migration
  `0068`. The finding mail reuses `notify_email` as its recipient(s) (no
  separate column) and fans out to the same allowlist-screened list the
  transition mail does (#2764).

## Known issues / boundaries

- **Suppression bounds repeats, not distinct states.** A Dashboard
  cycling through *N* distinct non-green states mails once per state
  per window — the window is per-`(dashboard, state)`, not
  per-dashboard. Digests, batching, and grouping several Dashboards
  into one mail remain out of scope (#2716).
- **A member recovering on a red Dashboard sends no mail (#5068).** The
  memo moves to `ok` silently; the recipient learns of it from the next
  Dashboard mail or the console. A mail for that case, and the
  investigator looking at a new member problem on an already-red
  Dashboard, are separate decisions.
- **One mail per worsened member.** Two members whose holds end in the
  same evaluation produce two "new problem" mails, not one grouped mail
  (the #2716 digest boundary).
- **The window is attempt-based and ephemeral.** A send that fails
  inside a window is not retried by the next same-state crossing, and a
  Valkey flush (or failover to an empty replica) re-arms every window —
  worst case one extra mail per state, never a dropped one.
- **Multiple recipients, but no routing.** Since #2764 `notify_email`
  carries one or more comma-separated recipients and the identical mail
  fans out to all of them (capped at `_MAX_NOTIFY_RECIPIENTS`). What is
  still out of scope: routing rules, per-recipient `notify_min_state`,
  per-Sensor recipients, templating, and digests/batching — the flat
  closed list is deliberate (#2716 boundary). More when a consumer asks.
- **Deployment-level SMTP.** One mail server and one deployment
  allowlist cover all check mails. The per-tenant recipient allowlist
  (`connectors/mail/tenant_policy.py`) applies only to a dispatched
  `mail.send`; check mails do not use it. A tenant admin can
  therefore name a recipient the allowlist refuses. Since #2764 that
  refusal is per-entry: the offending recipient is dropped and
  warn-logged (`checks_notify_recipient_refused`) while the allowlisted
  recipients still receive the mail, and a Dashboard whose every
  recipient is refused logs `checks_notify_no_allowed_recipients`.
- **Delivery record for the Dashboard mail only.** Each Dashboard mail
  attempt leaves an audit row (see "When alert mails fail: where to
  look"). The finding mail leaves only the log line
  (`checks_finding_email_sent` / `checks_finding_email_failed`); the
  `agent_run` row is the durable record of the finding itself. The
  Dashboard's `check_dashboards.last_rollup_state` memo holds only the
  current state, not the edge history.
- **Two mails per incident when both are configured.** A Dashboard with a
  `notify_email` and an enabled investigator mails the transition
  immediately and the finding minutes later, when the run terminates.
  That is the intended shape — the page and the diagnosis are different
  messages with different latencies — but there is no threading or
  correlation header tying them together today.

## References

- `backend/src/meho_backplane/checks/notify.py` —
  `_claim_suppression` / `_clear_suppression` / `_suppression_key` are
  the #2732 flap-window seam
- `backend/src/meho_backplane/checks/investigate.py` —
  `_process_transition`, `_claim_dashboard_transition`,
  `_ClaimedTransition`, `_dashboard_notice`, `_finding_notice`;
  `_claim_member_changes` / `_claim_member_state` / `_DashboardClaims`
  are the #5068 member-memo seam
- `backend/alembic/versions/0116_add_check_dashboard_sensor_member_state.py`
  — the `last_member_state` column (#5068)
- `backend/src/meho_backplane/checks/advisory.py` — the `SET NX EX`
  claim precedent the flap window follows
- `backend/alembic/versions/0068_add_check_dashboard_notify.py`
- `backend/tests/test_checks_notify.py`,
  `backend/tests/test_checks_investigate.py` (the finding mail through
  the investigation seam),
  `backend/tests/migrations/test_migration_0068_add_check_dashboard_notify.py`,
  `backend/tests/migrations/test_migration_0116_add_check_dashboard_sensor_member_state.py`
- `docs/codebase/connectors-mail.md`,
  `docs/codebase/checks-investigator.md`,
  `docs/codebase/checks-advisory.md`
- Alertmanager `send_resolved` (the empirical anchor for notifying on
  recovery):
  <https://prometheus.io/docs/alerting/latest/configuration/#email_config>
