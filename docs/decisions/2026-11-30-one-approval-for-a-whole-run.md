# One approval, given before the start, for a whole automation run (design)

**Status:** Proposed. The project owner decided the rules on 30 November 2026. This note becomes the design when its pull request is merged.
**Date:** 2026-11-30
**Task:** [#7489](https://github.com/evoila/meho/issues/7489).
**Builds on:** the run approval of the automation add-on ([run-approvals.md](../codebase/run-approvals.md), #4126), the rule for a multi-step operation ([policy model, decision 5](2026-11-29-policy-model.md#5-multi-step-operations-and-one-decision-for-every-call)) and the one touch for a shown list ([#6205](https://github.com/evoila/meho/issues/6205)).

Nothing in this note is built yet. Where it says "MEHO will", the code does not do it today.

## In short

- Before an automation run starts, MEHO shows every step of the run: the operation, the target and the exact values.
- A person approves this plan once, in the web console.
- Each change step of the plan then runs without a further click, but only when it is exactly the step that was shown.
- Everything else waits for its own approval, as today.
- The approval holds until the run ends, a step fails, or someone stops the run. There is no end time. After a stop of more than 24 hours, the next change step waits for its own approval.
- It is on for every tenant. A tenant can switch it off in its policy.

## Why

On 30 November 2026 one routine change, adding one worker machine to a cluster, took six approvals from one person: two for the deploy, two for size and disk, one for power on and one for a pool setting. Each click was a wait. All six steps were known before the first one ran.

## What exists today

- **The run approval of the automation add-on** (#4126, [run-approvals.md](../codebase/run-approvals.md)). The add-on asks for a list of operations (connector, operation, target). A person approves the list once, on REST or in the command line tool. A listed call then runs without a new approval until the run ends or an end time passes (24 hours by default). The list names operations, not values: any call of a listed operation on a listed target is covered. The automation add-on does not use this run approval at this time.
- **The approval of a multi-step operation.** A person approves one multi-step operation, and its steps go ahead under that approval, unless a step keeps its own approval (`step_keeps_own_approval` in `operations/run_step_rules.py`). The policy model of release 0.50 makes this the one rule: the approval covers exactly the steps the person was shown, nothing more.
- **One touch for a shown list** (#6205, not built yet). The approver sees an ordered list of waiting requests, and one passkey touch signs a hash of exactly that list. It covers requests that already wait. A run makes its requests one after the other, so it does not cover a run alone.
- So in the automation add-on, every change step of a run waits for its own approval.

## The design in one picture

```
add-on                      MEHO                          person (web console)
------                      ----                          --------------------
build the plan  ──────────► store plan, check values,
                            plan hash; status "waits"
                                                     ◄──── open the plan page
                                                           read every step
                                                     ────► approve (one click or one touch
                                                           for the plan hash)
poll: approved ◄──────────  status "approved"
run step 1 ───────────────► check value matches line 1
                            → runs, audit row names
                              the plan approval
run step 2 (other value) ─► no match → waits for its own approval (as today)
step 3 fails ─────────────► plan ends: "a step failed"
run step 4 ───────────────► plan has ended → waits for its own approval
```

## The rules, as decided

1. **The plan is shown first.** Before the start, the run shows each change step: the operation, the target and the exact values. Read steps are listed too, but need no approval.
2. **One approval covers exactly what was shown.** MEHO stores a check value for each shown step. A step runs without a further click only when it matches its check value.
3. **Everything else waits as today.** A step that is not in the plan, a step with other values, a step whose risk level is now higher than shown, every `destructive` step, every step after a failed step, and the next change step after a long stop (rule 5) each wait for their own approval.
4. **Who may approve.** The person must be allowed to approve the highest risk level in the plan. The rules for a target marked "high risk" apply to each step. An agent never gives this approval. A request that came with a token never counts as a person.
5. **No clock.** The approval is recorded on the steps, not on time. It holds until the run ends, a step fails, or someone stops the run. One exception: when the run stood still for more than 24 hours, the next change step waits for its own approval.
6. **The audit shows it plainly.** One approval record for the plan. Each step's audit row links to it and says that the step was approved before the start, as part of that plan.
7. **On for every tenant.** A tenant can switch it off in its policy.
8. **A `destructive` step always waits for its own approval**, also inside an approved run.
9. **The plan is shown and approved in the web console only.** Not in the command line tool.
10. **It is built on what MEHO has.** No second rule is invented.

## How it is built on what MEHO has

The plan approval is a second kind of the run approval of #4126. It is not a new mechanism next to it.

| Part | Comes from | What changes |
|---|---|---|
| Who asks, how the run is named, the call-time check | the run approval (#4126): the add-on's login (`sub`) plus the run reference (`work_ref`, header `Meho-Work-Ref`), `consult_and_record_run_approval` | A plan line holds exact values, not only an operation. It has no end time. |
| What a step may never skip | every kind of call that the run approval of #4126 never covers ([run-approvals.md](../codebase/run-approvals.md)), and the policy model of 29 November, decisions 1, 3 and 4 | A plan line waits for its own approval when a kind marked "no" in the table "What a plan covers and what always waits" (below) holds for it, also when a kind marked "yes" holds too. A plan covers every other line up to `dangerous`. This includes a call with a credential (it reads, uses, writes, stores or makes one), a change of rights (in MEHO or in a target), a call to an address that the caller gives, a delete that can be undone and a command that runs as root on a host (policy model of 29 November, decisions 1, 3 and 4). |
| "Covers exactly what was shown" | the multi-step rule of the policy model (decision 5) | The check value per line makes it exact. |
| The page, the summary, one touch for a hash | #6205 (lines, grouped summary, list hash, match code, touch bound to the hash) | The page shows plan lines instead of waiting requests. The touch signs the plan hash. |
| Who may approve | the one approve rule (policy model, decision 4), approver routing, the people behind a service login (`_check_people_behind`) | Checked for every line, at approve time. |

The existing kind (a list of operations, with an end time) stays as it is. Existing add-ons that use it see no change.

### What a plan covers and what always waits

These are all the kinds of call that the run approval of #4126 never covers, as the code has them in release 0.49. The column "A plan covers it" follows the policy model of 29 November. A line of a kind marked "yes" runs under the plan, up to `dangerous`. A line of a kind marked "no" gets `cover = own`, and its `own_reason` names the kind. A kind marked "goes away" is no rule of its own for a plan: the risk level decides.

| Kind in the code | What it is | Where the code sets it | A plan covers it |
|---|---|---|---|
| `credential` (op classes `credential_read`, `credential_use`) | a call that reads or uses a credential | `operations/service_grants.py:528`, `:347-365`; `policy/fixed_rules.py:196-197` | yes, up to `dangerous` (policy model, decisions 1 and 4) |
| `credential` (op classes `credential_write`, `credential_mint`, an operation marked credential capable, or params that make the call a credential call) | a call that writes, stores or makes a credential | `operations/service_grants.py:528`, `:436-437`; `operations/wait_when_set.py:68-72`; `policy/fixed_rules.py:196-197` | yes, up to `dangerous`; an overwrite of a password or a key that cannot be read back is `destructive`, so it waits (policy model, decision 1) |
| `rights_change_waits` | a change of rights | `policy/fixed_rules.py:168-170`, `:219-220` | yes, up to `dangerous`; for a change of rights inside MEHO, only an Admin may approve the plan (policy model, decisions 1, 3 and 4) |
| `target_rights_waits` | a change of rights in a target system | `policy/fixed_rules.py:194-195` | yes, up to `dangerous` (policy model, decisions 1 and 3) |
| `policy_change_waits` | a change of MEHO's policy (the code counts it as a change of rights) | `policy/fixed_rules.py:146-149`, `:170`, `:220` | yes, up to `dangerous`, as a change of rights inside MEHO: only an Admin may approve the plan (policy model, decisions 3 and 4) |
| `per_call_approval` | an operation that a connector marks for an approval at every call | `operations/service_grants.py:529`; `op_classes.py:215-217` | goes away as a rule of its own: the connector raises the operation's risk level instead, and the level decides (policy model, decision 1) |
| `caller_address` (`caller_address_waits`) | a call to an address that the caller gives | `operations/service_grants.py:530`; `policy/fixed_rules.py:198-199` | yes, up to `dangerous` (policy model, decisions 1 and 3) |
| `always_wait` (set by an admin) | an operation that an admin set to always wait, in the policy file of the install or of a tenant | `operations/service_grants.py:531`, `:487-501`; `operations/op_policy.py:709` | no: an admin may make the policy stricter (policy model, decisions 4 and 6) |
| `always_wait` (a param marked "wait when set") | a call that sets a param that a connector marks "wait when set" | `operations/service_grants.py:531`; `operations/wait_when_set.py:73-76` | goes away as a rule of its own: an operation whose effect depends on a param is split into two operations, each with its own level (policy model, decision 1) |
| `delete_shaped` (`delete_waits`) | a delete: the `destructive` level, the HTTP verb `DELETE`, the `destructive` tag, a delete name or pattern, or `hard_to_undo`; also a call whose inputs make it delete something (a connector's delete check reads the call's params, for example `argocd.app.sync` or `argocd.app.rollback` with `prune: true`) | `operations/service_grants.py:532`, `:662`, `:666-674`; `operations/wait_when_set.py:63-67`; `op_classes.py:375-406`; `connectors/argocd/op_classes.py:102-103`; `policy/fixed_rules.py:202-204` | yes, up to `dangerous`, for a delete that can be undone; a delete that cannot be undone is `destructive`, so it waits; a delete with no answer to "can it be undone" counts as one that cannot be undone, so it waits too (policy model, decisions 1 and 3, and the part "What goes away") |
| `destructive_waits` | a `destructive` operation, on the row or in the code | `policy/fixed_rules.py:200-201` | no: a `destructive` call always waits, also in the model's own cases, for example an overwrite of a password or a key that cannot be read back (policy model, decisions 1, 3 and 4) |
| `root_shell_waits` | a command that runs as root on a host (the root shell mark, `is_root_shell`) | `operations/run_approval_gate.py:85-88`; `policy/fixed_rules.py:224-232`; `operations/run_approvals.py:229` | yes, up to `dangerous`; a root command that cannot be undone is `destructive`, so it waits (policy model, decisions 1 and 4) |
| the cover check by params (`GRANT_COVER_REFUSAL`) | a Keycloak write in MEHO's own login realm, in `master` or in the target's admin realm | `operations/grant_cover_check.py:59-102`; `operations/_validate.py:691`; `connectors/keycloak/ops_write_login_realm_rule.py:228` | no: a standing grant or a run approval never covers it (policy model, decision 4) |

The paths are under `backend/src/meho_backplane/`. The call gate checks these kinds in `operations/_validate.py:691` and `:699`, and in `operations/run_approval_gate.py:80-88`. The request of a run approval has no call inputs, so it refuses only the kinds that the operation alone decides, in `operations/run_approvals.py:229-261`. A kind that a call's inputs decide (a credential call or a delete by the call's params, a param marked "wait when set", the cover check by params) is checked when the call runs, in `operations/wait_when_set.py:43-76` and `operations/grant_cover_check.py:59-102`. A build Task that adds a kind to the code adds a row here.

## What is stored

### The plan: a row of `run_approval` with `kind = 'plan'`

New columns on `run_approval` (one migration):

| Column | Meaning |
|---|---|
| `kind` | `'operations'` (today's kind, the default for every old row) or `'plan'` |
| `plan_hash` | SHA-256 over the ordered lines (position, check value, risk level, the line's text as shown) (open, see Open points) |
| `shown_text_hash` | SHA-256 of the summary text the page showed. Bound into the touch, as in #6205 |
| `last_activity_at` | the time of the last call of this run (any call with this run reference). Used only for the 24-hour stop of rule 5 |
| `end_reason` | why the plan ended: `run_ended`, `step_failed`, `stopped_by_person`, `switched_off` |

The migration makes `expires_at` and `entries` nullable. For a plan, both are NULL. Every place that reads them (the status, the list read, the call-time check) skips a plan row or handles NULL.

The table has no status column. MEHO works out the status from the time columns: `pending`, `approved`, `revoked`, `ended` or `expired`. A plan never gets `expired`. A plan that ended because a step failed has `ended_at` set, so its status is `ended`, with `end_reason = 'step_failed'`.

The rule "one open request per run" (the partial unique index `run_approval_open_run_idx`) holds for both kinds together. A run has either one list of operations or one plan, never both.

### The lines: a new table `run_plan_line`

One row per step of the plan, read steps too.

| Column | Meaning |
|---|---|
| `run_approval_id`, `position` | the plan and the step's place in it (unique together) |
| `tenant_id` | the plan's tenant |
| `step_ref` | the add-on's own name for the step (for example its node id). Shown on the page, not used for the match |
| `connector_id`, `op_id`, `target_id` | exact values, as for an entry today. No `*` and no target kind |
| `target_hash` | the target's connection settings when the plan was made (the same hash as `approval_request.target_hash`) |
| `params_hash` | the keyed hash of the exact values (`compute_params_hash`, the same hash as `approval_request.params_hash`) |
| `params_shown` | the values as the page shows them, with secrets hidden (the same hiding as on an approval card) |
| `from_earlier_step` | values that come from an earlier step's result (see below). Empty for most lines |
| `risk_level` | the level in force when the plan was made |
| `check_value` | SHA-256 over `connector_id`, `op_id`, `target_id`, `target_hash`, `params_hash` and `risk_level` |
| `cover` | `plan` (runs under the plan), `own` (waits for its own approval, with the reason) or `read` (a read step, no approval needed) |
| `own_reason` | for `cover = own`: one sentence, for example "a destructive step always waits for its own approval" |
| `used_at`, `used_audit_id` | set when a call used this line. A line is used at most once |

The values themselves are never stored in plain text when they hold a secret. The hash is enough for the check, and the shown text hides secrets.

### A value that comes from an earlier step

Some values are not known before the start. Example: the deploy step makes a machine, and the power-on step needs the machine's id.

- The plan line says so: `from_earlier_step = [{"param": "vm_id", "step": 1, "field": "id"}]`. The page shows it as "the id of the machine that step 1 made".
- MEHO fills the value from the result of the plan's step 1, as MEHO itself returned it to the run. It then works out the check value with that value (open, see Open points).
- The call matches only when its value is exactly that value.
- When step 1 has not run yet, or its result has no such field, the call waits for its own approval.

So the check stays exact: the person saw where the value comes from, and MEHO saw the value itself.

## What happens at call time

The policy gate already asks the run approval when a call of a service login would wait. For a plan the check is:

1. Find the open plan: same tenant, same login (`sub`), same run reference, status `approved`. None: no cover, the call waits as today.
2. The tenant switch (rule 7) is off: the plan ends with `switched_off`. The call waits.
3. The run stood still for more than 24 hours (`now - last_activity_at`): this call waits for its own approval. When a person approves it, the plan goes on for the next steps. Rule 5.
4. Work out the call's check value with the level in force now (including a raised level on a target marked "high risk", #7457).
5. Look for a line with the same check value, `cover = plan`, not used yet. The lookup locks the line (`SELECT ... FOR UPDATE`), so two workers can never use the same line.
6. A match: mark the line used, write the audit row (below), and let the call run.
7. No match: the call waits for its own approval, as any waiting call does. The reason says why in one sentence: "not in the approved plan", "other values than in the approved plan", "a higher risk level than shown in the plan", or, for a line of a kind marked "no" in the table "What a plan covers and what always waits", the line's `own_reason`, which names the kind (for example "a destructive step always waits for its own approval").

At the moment the call runs, MEHO checks the kinds marked "no" in the table "What a plan covers and what always waits" again, with the policy and the inputs as they are then. A line that was approved with `cover = plan` waits for its own approval when, at that moment, one of these holds:

- an admin set the operation to "always wait";
- the call's inputs make it a kind marked "no" (for example a Keycloak write in MEHO's own login realm, in `master` or in the target's admin realm);
- a value from an earlier step makes it such a kind.

The reason names the kind. What was stored when the plan was approved never wins over this check at the call.

`last_activity_at` is updated on every call of the run, also on read calls (open, see Open points).

When a call that ran under the plan ends with an error, or with an unknown outcome (`execution_outcome: "uncertain"`), MEHO ends the plan with `step_failed`. Every later step then waits for its own approval. The same holds when a step waited for its own approval and a person rejected it.

A preview (`decide_only`) reports whether a call would run under the plan and writes nothing.

## The audit rows

| When | Action | What the row holds |
|---|---|---|
| The add-on asks | `run_approval.requested` (new) | plan id, run reference, number of lines, highest level, `plan_hash` |
| A person approves | `approval.decision` (one row for the whole plan; today a run approval's approve has only the row of its REST call) | `decision=approved`, `run_approval_id`, `kind=plan`, `plan_hash`, the approver's `sub`, the highest level, and the touch proof when a touch was used |
| A step runs under the plan | `approval.decision` for the step, before the call | `decision=auto-approved`, `reviewed_by=run_approval:<id>`, `matched_by=plan_line`, `plan_position`, `check_value`, and the text "approved before the start, as part of plan <id>" |
| The step's own call | `DISPATCH` (as today) | `run_approval_id` and `plan_position` |
| The plan ends | `run_approval.ended` (new) | `end_reason`, the lines that were used and the lines that were not |

A step that waits for its own approval gets the normal rows of a waiting request. Its `approval.request` row names the plan and the reason it did not match.

## Who may approve, and where

- **Web console only.** The plan page lives in the console, next to the run approvals and the list page of #6205. The REST route that approves a plan answers 403 with "a plan is approved in the web console". `meho approvals runs approve` gives the same answer for a plan and prints the console link.
- **A person only.** A machine token gets 403 `human_principal_required`, as today. There is no MCP tool.
- **The highest level of the plan.** The approver must be allowed to approve each line with `cover = plan` (the one approve rule, approver routing, role rules such as "only an Admin approves a change of rights inside MEHO") (open, see Open points). A line the person may not approve: the approve is refused with 403 and one sentence that names the line and who may approve it.
- **The people behind the add-on's login** follow the rule of today (`_check_people_behind`).
- **One touch.** When signatures are on (#6204, #6205), one touch signs the `plan_hash` and the `shown_text_hash`. While signatures are off, the normal console session is enough, as for every approval in release 0.50.
- **Approve exactly what was shown.** The page sends the `plan_hash` it showed. When the stored plan differs, the approve is refused and the page loads the plan again.
- **Stop.** On the same page, a person with approvals access can stop the plan at any time (`end_reason = stopped_by_person`). The add-on can end it when the run ends (`run_ended`), with the existing end route.

## The tenant switch

- A new tenant policy value `policies.run_plan_approval`. Default: on, for every tenant.
- Off: the add-on's request for a plan is refused with 409 and "plan approvals are switched off for this tenant; each change step waits for its own approval". The add-on then runs as today.
- Switching it off while a plan is open ends that plan at the next call (`switched_off`).

## The cases that must refuse

Each case becomes a test in the build Tasks.

| # | Case | What MEHO does |
|---|---|---|
| 1 | A call that is not in the plan | waits for its own approval |
| 2 | The same operation and target, other values | waits |
| 3 | The target's connection settings changed since the plan was made | waits |
| 4 | The level in force is higher than the level shown | waits |
| 5 | A `destructive` line | shown as "waits for its own approval"; every call waits |
| 6 | A Keycloak write in MEHO's own login realm, in `master` or in the target's admin realm | shown as "waits for its own approval"; every call waits |
| 7 | A line used once, the same call again | the second call waits |
| 8 | A call after a failed step | waits; the plan has ended |
| 9 | A change step after a stop of more than 24 hours | waits for its own approval; the plan goes on after it |
| 10 | A call after a person stopped the plan | waits |
| 11 | The tenant switched the feature off | the request is refused; an open plan ends |
| 12 | Another tenant, another login or another run reference | the plan covers nothing |
| 13 | A value from an earlier step that is not known yet, or differs | waits |
| 14 | Approve with a machine token, from MCP, from the command line or on REST | refused |
| 15 | The approver may not approve one line's level | refused, the line is named |
| 16 | The plan changed after it was shown (plan hash differs) | the approve is refused |
| 17 | Two calls that match the same line at the same time | one runs, the other waits |
| 18 | A second plan or list for a run that has an open one | refused with 409 |
| 19 | A line whose operation an admin set to "always wait", in the policy of the install or of a tenant, also when the admin set it after the plan was approved | every call waits for its own approval |

## The Tasks to build it

Core first, then the automation add-on. Task 2 (the call-time check) is built on the policy core of release 0.50. The two rows marked "goes away" in the table "What a plan covers and what always waits" (the connector raises the operation's risk level; the operation is split into two operations) are true only then. Until then, a line of such a kind waits for its own approval.

1. **Core: store a plan and its lines.** Migration (`run_approval.kind`, the new columns, the table `run_plan_line`), the request route for the add-on's login, the check values and the plan hash, the line text with secrets hidden, the tenant switch `policies.run_plan_approval` (on by default), the refusals at request time (cases 11, 18). Tests for each.
2. **Core: the call-time check.** The plan branch of `consult_and_record_run_approval`: line lookup with a lock, used lines, the level in force, the 24-hour stop, the end on a failed step or a rejected step, the audit rows, the preview answer. A line of a kind marked "no" in the table "What a plan covers and what always waits" never runs under the plan. A line of a kind marked "yes" runs under the plan up to `dangerous`, when no kind marked "no" holds for it. At the call, MEHO checks these kinds again, with the policy and the inputs as they are then; what was stored at approval time never wins over this check. Cases 1 to 10, 12, 17 and 19.
3. **Core: values from an earlier step.** The `from_earlier_step` lines: MEHO reads the value from the plan step's result and works out the check value. Case 13.
4. **Core: the plan page in the web console.** Shows every line, the grouped summary and the lines that wait for their own approval; approve (one click, or one touch for the plan hash when signatures are on, built with #6205), stop; approver rights per line; REST and command line refuse to approve a plan. Cases 14 to 16. Waits for #6226 (the list page of #6205) for the shared parts.
5. **Automation add-on: ask for a plan before the start.** The add-on builds the plan from the run's steps (change steps with exact values, read steps, values from earlier steps), asks MEHO, shows the console link, waits for the approval, runs with the run reference, and ends the plan when the run ends. When the tenant switched the feature off, it runs as today. Needs Tasks 1, 2 and 4.

Each Task updates [run-approvals.md](../codebase/run-approvals.md) for the part it builds.

## Open points

- Approval chains (more than one person approves, one after another) come in release 0.51. Until then, a plan that no single person may approve is refused (case 15).
- How do we make sure that a standing grant never lets a call skip the check against the plan?
- How do we check that the approver has the rights for the highest risk level in the whole plan, also for the steps that wait for their own approval?
- How does the person see and approve a value that MEHO learns only during the run, for example the id of a new machine?
- How do we make sure that a step that fails after its own approval ends the plan too?
- How does a retry match its own step, by name and place in the plan, and not another step with the same call?
- How do we make sure that a read after a long stop does not clear the need for a new approval?
- How does a read of a secret by a service login reach the check against the plan?
- Which test lists both kinds of approval, a plan and an ordinary approval, together in one list?
- The policy model asks for a reason and a fresh sign-in when a risk level is lowered (decisions 6 and 7). How does a plan line that changes MEHO's policy meet this?

## Related work

- #4925 asks for the same thing for a runbook run. Its end time is replaced by rule 5 here. A runbook run can later ask for a plan with the same tables and the same check.
- #5937 is the user story for one approval of a change with many steps that already wait. #6205 answers it. This note answers the case where the steps do not exist yet.
- #7457, #7458 and #7460 bring the "high risk" mark on a target and the level in force that it raises. This design reads the level in force, so it follows them.
