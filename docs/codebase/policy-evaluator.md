# The policy evaluator and shadow mode

## Overview

The policy evaluator is one function that says, for every call: **run**,
**wait** for a person, or **deny**, and which rule decided. It also says,
for every approval request, whether a person **may approve** it.

Today these decisions are spread over many places (the policy gate in
`operations/_validate.py`, the agent grants in `auth/permissions.py`, the
approval checks in `operations/approval_queue.py`). The evaluator puts
them in one place, with a fixed schema and no rule language. Later work
uses it for approver routing, for the rule on audit rows and for
`meho policy explain`.

Before the evaluator decides anything, it must prove that it gives
today's answers. That is **shadow mode**:

- Switch: `POLICY_ENGINE_SHADOW` (Helm `config.policy.engineShadow`).
  **Off by default.** `/ready` shows it under
  `features.policy.engine_shadow`.
- With the switch **off**, the evaluator does not run.
- With the switch **on**, the evaluator works out its own answer after
  today's checks. Each compare adds one to
  `policy_shadow_compared_total`. When the two answers differ, MEHO writes
  one `policy_shadow_mismatch` log line with both answers and adds one to
  `policy_shadow_mismatch_total`. **Today's checks still decide.** A
  failure inside the shadow is logged as `policy_shadow_failed`, adds one
  to `policy_shadow_failed_total` and never reaches the caller. Each
  metric has the label `kind` (`call` or `approval`).
- MEHO also keeps the counts and every difference in the database, so
  they stay after the log rotates or MEHO restarts. See "How to read a
  shadow run".
- The switch becomes the default only after the parity test and a
  sandbox run show no difference.

## Since release 0.50

The policy gate no longer runs the evaluator. It decides every call with
`decide_call` (`operations/decide_call.py`, see [policy.md](policy.md),
"The decision of a call"), with no switch. What that means for this page:

- `meho policy explain` asks the gate itself, so it says "refused" where
  the real call is refused: a person below the operation's role floor
  (rule `model:role_floor`), and an agent login, a hosted agent run or a
  service login that the operation's own check refuses (rule
  `gate:requester_check`, for example `policy.apply`, `policy.classify`,
  `policy.op_edit`, `policy.op_remove_override` and `tools.sign_out`).
  The role floor applies to people, as in earlier releases.
- Only two fixed rules remain: "a destructive operation always waits" and
  "an agent never approves" (see "The fixed rules").
- Every audit row of a call names the rule of the policy model that
  decided (`model:<rule>`) and the kind of caller, with no switch.
- MEHO makes no sandbox delete grant any more.

The rest of this page describes the evaluator itself. Where it speaks of
"today's checks", the gate's answer now comes from `decide_call`.

## Key types (`backend/src/meho_backplane/policy/evaluate.py`)

All are frozen dataclasses.

| Type | Holds |
|---|---|
| `Asker` | Who asks: kind (`person`, `agent`, `service`, `runner`), sub, tenant, roles (the tenant role plus the flags `approver`, `sa_operator`, `platform_admin`), via (`web` or `token`), the acting agent of a hosted run. |
| `Asked` | What is asked: connector id, op id, group key, category, risk level, "always wait" (the effective approval flag), labels, mutating, op class marks, caller address, target. |
| `Lookups` | What the caller found in the database for this call: the matching agent grant (also of the hosted agent), a standing grant, a run approval, the read-scope refusal, sandbox mode, `AGENT_GRANT_REQUIRED`. The evaluator never reads the database itself. |
| `RuleRef` | The rule that decided: source (see [Rule sources](#rule-sources)), rule id, policy version (empty in part 1), text. |
| `Decision` | Verdict (`run`, `wait`, `deny`), the rule, the groups that may approve (only for `wait`), `waits_because` (`token_call` for a person's `caution` call that waits only because it came with a token), every step in order (`steps`, each a `Step` with its rule and verdict), and the same steps as text lines (`trace`). |

### Rule sources

A rule is named `<source>:<rule id>` (`RuleStamp.label` in
`policy/stamp.py`), for example `default:rights_change.admin_in_web_console`.
An Admin's change of the policy in the web console would be
`default:policy_change.admin_in_web_console`.

| Source | The rule comes from |
|---|---|
| `floor` | A fixed rule in the code (`policy/floors.py`). |
| `tenant_rule` | A customer's rule. None in part 1. |
| `default` | The shipped default for the kind of caller. |
| `agent_grant` | An agent grant. |
| `standing_grant` | A standing grant of a service login. |
| `run_approval` | A person's approval of the operation list of a run. |
| `read_scope` | The read limit of a service login. |
| `role_floor` | The lowest role an operation needs. |
| `gate` | Today's gate decided: the evaluator gave another answer, or the shadow failed. Only for the audit row. |
| `approval` | A person approved this call. Only for the audit row. |
| `override` | An admin's edit of the operation (its risk level or approval). Only for the audit row. |

The evaluator itself gives no rule with the sources `gate`, `approval`
and `override` yet.

### The code's own values and the plain mark (`operations/op_policy.py`)

`apply_effective_policy` and `apply_step_policy` set the effective risk
level and approval flag on the row (after admin edits, classification and
floors). Before that they keep the code's own values in
`row.code_safety_level` and `row.code_requires_approval`, and the stored
parameter schema in `row.code_parameter_schema` (not columns). The shown
schema then leaves out a field that a switch hides.

`has_plain_mark(descriptor)` is true when the code (or the import) turns
approval on and the operation has no other reason to wait: no credential
call, no caller address, no change of rights, no "approve each call" and
no delete sign. It reads the code's own values, so an admin's edit never
looks like the code's mark. The caller-address check reads the stored
schema, as the approval floor does, so a field that a switch hides still
counts. A delete sign is the code's `destructive` level, the HTTP verb
`DELETE`, the `destructive` tag or a delete name. It reads the delete
names from the one setting `SERVICE_GRANT_DELETE_SHAPED_PATTERNS`, as
every other reader of that setting does. With `CUSTOM_POLICY` on, the
setting holds the built-in names and the install's own names. With the
switch off, an install's own list takes the place of the built-in names.
`has_plain_mark` is read only where `CUSTOM_POLICY` is on. It reads no
database. Nothing decides on it yet.

The op class marks of `Asked` come from the code: `root_shell`,
`credential_read`, `per_call_approval`, `delete_shaped`,
`classified_always_wait` and `sandbox_delete_grant`. The last one is set
in sandbox mode for an op marked with `declare_sandbox_delete_grant`
(today only `k8s.delete`): a delete grant may still run its call, for a
service login.

## Control flow

The order is fixed.

1. **Floors** (`policy/floors.py`). Rules in the code, never in a file. A
   floor sets the least strict answer; no later step loosens it.
   - A login with the Reader role (any kind of login, also a hosted agent
     run that a Reader started) whose call asks for a change (the mark
     `asks_for_change`) is denied first, with `insufficient_role` and the
     plain sentence (`reader_change_floor`). The policy gate checks the same
     rule first.
   - A person below the operation's role floor is denied.
   - A `destructive` call waits for a person. Only a sandbox delete grant
     can run it, for a service login, in sandbox mode.
   - A call made with a token (a person's token, an agent, a runner) runs
     at once only when it is `safe`.
   - No standing grant and no run approval clears a call that shows a
     secret, connects to an address the caller gives, is marked for
     per-call approval, or that a classification makes always wait.
2. **Customer rules.** None in part 1.
3. **Shipped defaults**, today's table:
   - a person in the web interface runs `safe` and `caution`;
   - a person with a token, and a runner, run `safe`;
   - a service login: `dangerous` waits, a `caution` write waits, an
     operation that runs a command as root waits, the rest runs;
   - an agent: `safe` runs, `caution` / `dangerous` / `destructive` wait,
     an unknown level is denied;
   - a `read_only` login's agent never runs a call at once;
   - "always wait" makes every caller wait.
4. **Per-principal steps**, in today's order:
   - an agent grant replaces the agent default (the floors and ceilings
     still apply); with `AGENT_GRANT_REQUIRED=on` an agent without a
     grant is denied;
   - a hosted agent run gets the stricter of the caller and the agent,
     with today's shortcut: when the agent waits and the caller is not an
     agent, the agent's answer stands;
   - a service login's read scope can deny a call that would run;
   - a standing grant, then a run approval, can clear a service login's
     wait, never a floor.

A floor names itself when it gives the same verdict as a later step, so
the rule of a floor-held answer is always the floor. Among the floors, the
later one names a tie. With `CUSTOM_POLICY` on, the token floor comes
before the fixed rules, so a fixed rule names a wait that both make.

### The fixed rules

`policy/fixed_rules.py` holds the fixed rules: rules in the code that no
policy, no tenant admin and no platform admin can lower. Since release
0.50 there are two (`FIXED_RULES`, shown on the Policy page):
`destructive_waits` ("A destructive operation always waits for a person's
approval: no agent rule, no standing grant and no run approval covers
it." It then names the one exception, an Admin's own change of rights in
the web console.) and `agent_never_approves`. The gate decides by the level in force
and reads no other fixed rule. The other ids in the table below still name
why a step of a multi-step operation waits, and why an edit may not turn
approval off (`rule_sentence` gives their sentence). The table shows the
sentences as they were before release 0.50:

| Id | The rule |
|---|---|
| `credential_waits` | A call that reads, writes or makes a credential waits for a person. |
| `rights_change_waits` | A change of rights waits for a person, except an Admin's own change in the web console after a fresh sign-in (a tenant Admin outside MEHO's own login realm, or a platform admin) that is not destructive and writes no credential. |
| `policy_change_waits` | A change of the policy (`policy.apply`, `policy.classify`, and with `CUSTOM_POLICY` on the risk level / approval edit `policy.op_edit` and its removal `policy.op_remove_override`) waits for a person, except an Admin's own change in the web console after a fresh sign-in. |
| `agent_never_approves` | An agent, a service login and a runner never approve. |
| `destructive_waits` | A `destructive` operation always waits for approval. |
| `delete_waits` | A delete waits for approval, except an Admin's own change of rights in the web console that is not destructive, after a fresh sign-in (a tenant Admin outside MEHO's own login realm, or a platform admin); in sandbox mode a delete grant may cover a delete. |
| `caller_address_waits` | A call to an address that the caller gives always waits for approval. |
| `root_shell_waits` | A command that runs as root on a host always waits for approval. No run approval covers it; a standing grant made for the operation may. |
| `target_rights_waits` | With the switch `CUSTOM_POLICY` on, a change of rights in a target system, or a change or removal of a target inside MEHO (`targets.update`, `targets.remove`) (the field `changes_rights`), waits for approval, and no standing grant and no run approval covers it; in sandbox mode a delete grant may cover the removal of a target. |

`fixed_rule_for(descriptor, caller)` names the rule that holds for one
call, or `None`. It wraps today's checks (`is_rights_change_op`, the
credential, caller address and delete checks of `never_covered_reason`,
the `destructive` level). The `destructive` level counts on the row and in
the code (`code_safety_level`), and so does the delete sign
(`_delete_shaped_reason_by_descriptor`): a call stays a delete when an
admin's edit lowers its level. With the switch `CUSTOM_POLICY` on, it also
names `target_rights_waits` for an operation with `changes_rights`. Every
kind of caller gets the same rule, except a person's own click in the web
console on a change of rights or of the policy: there the console check
decides (`rights_change_console.py`).

The answer does not make a call wait by itself. Since release 0.50 the
call gate does not ask it: a standing grant and a run approval cover a
call by its level only (see [policy.md](policy.md), "The decision of a
call").
The floors `destructive_waits` and `credential_waits` take their ids from
the module. Per-call approval, "always wait" and the role floor are not
fixed rules; they stay as they are.

Two rules are never the answer of `fixed_rule_for`:
`agent_never_approves` is a rule of the approve path, and
`root_shell_waits` lets a standing grant made for the operation cover a
call. `root_shell_rule(op_id)` names the root shell rule; the run approval
check asks it (`run_approval_gate._never_covered`).

**With the switch `CUSTOM_POLICY` on, two more things hold:**

- The edit checks (`_new_approval_field`, `_refuse_unless_may_end_approval`
  in `operations/op_policy.py`) ask `fixed_rule_of_operation(descriptor)`:
  the rule for some caller, with the root shell mark. When a rule holds,
  "approval off" is refused, and the error names the rule id
  (`approval_off_fixed_rule`, or the old code for `destructive_waits`,
  `caller_address_waits` and the changes of rights). With the switch off,
  "approval off" is refused only where it was before: a `destructive`
  operation, an address the caller gives, and a change of rights.
- An operation with `changes_rights` waits for approval (`_with_floors`).

Steps that stay in the dispatcher and are not in the evaluator: the
children of an approved run, the wait of a secret reveal, the announce
gate, the role floor check when an approved call resumes, and the
satellite ladder.

### The approval side (`policy/approve.py`)

`may_approve(asker, ask) -> (bool, RuleRef)` answers with today's rules,
in the order of `approve_right`: only a person approves (floor); a
`read_only` person needs the approver flag; only a pending request; a
change of rights only an admin, with a click in the web interface (floor);
the checks of who a login or
group change is for; own changes (MEHO-Admins, a web
click on a token-only `caution` wait, the break-glass switch for a lower
risk level); another person's `dangerous` or `destructive` change only a
MEHO-Admin; then the role floor.

It does not check the sign-in age, the deadline, the params or the
preview binding. The approve still checks those at the click.

### Where the shadow runs (`policy/shadow.py`)

- Not in `policy_gate` any more: since release 0.50 the gate decides with
  `decide_call` and runs no shadow.
- `approve_right` (`operations/approval_rights.py`): every "may I approve
  this?" answer that the CLI and the web interface show.
- The approve itself (`_load_pending_for_approval` in
  `operations/approval_queue.py`), on both the allow and the refuse path.

The shadow only reads, apart from its own result (see "How to read a
shadow run"). It looks up a standing grant and a run approval with
`record=False`, so it never uses a grant and never writes an audit row. For a real `destructive` call without a preview hash it does not look
up a delete grant, because today's gate never uses one there. Run
approvals (the approval of a whole run's operation list) are not
compared.

### The rule on the audit row and the approval request (#6044)

Since release 0.50 the gate keeps the rule of `decide_call`
(`model:<rule>`, `decided: true`), and the dispatcher writes it on every
audit row with no switch (`row_rule` in `policy/stamp.py`). The text below
on `CUSTOM_POLICY` off and on describes the rows of the evaluator before
release 0.50.

With `POLICY_ENGINE_SHADOW` or `CUSTOM_POLICY` on, the gate also keeps the
rule the evaluator matched, with the evaluator's verdict
(`policy/stamp.py`: `RuleStamp`, `keep_rule`, `take_rule`). The
dispatcher takes it right after its gate and binds it to
`policy_rule_var` (`operations/_audit.py`). Each `dispatch` clears the
rule when it starts and puts the caller's rule back when it returns. So
a step of a multi-step operation that is refused before its own gate
(for example a target of the wrong kind) names no rule. The step gate of
a multi-step operation binds the step's rule only for its own rows, so
the parent's row keeps the parent's rule. Each gate first drops a rule an
earlier gate kept (a preview, for example), so a row never gets the rule
of another call.

**`CUSTOM_POLICY` off** (rows as before):

- `audit_log.policy_rule` holds `<source>:<rule id> (shadow)`, and
  `audit_log.policy_version` the policy file version (empty today).
- A new `approval_request` gets `policy_rule` as
  `{"source", "rule_id", "text", "decided": false}` and
  `policy_version`. The approvals console shows it in the request
  details.
- `(shadow)` and `decided: false` mean: the evaluator matched this rule,
  but today's checks decided. The mismatch line says when the answers
  differ. With `POLICY_ENGINE_SHADOW` off, or when the shadow fails,
  nothing is kept and the columns stay empty.

**`CUSTOM_POLICY` on** (`row_rule` and `deciding_rule` in
`policy/stamp.py`). When the dispatcher has its final verdict, it
compares it with the evaluator's verdict:

- The same answer: the row names the evaluator's rule as the rule that
  decided (`decided: true`, no `(shadow)` mark).
- Another answer: the row names `gate:<verdict>` (`run`, `wait` or
  `deny`). The payload key `policy_rule_shadow` of the audit row holds
  the evaluator's rule with `(shadow)`. The approval request stores the
  `gate` rule. The mismatch line is logged as before.
- The shadow failed: `gate:<verdict>`, never an empty rule.
- The gate let the call run, then a check after the gate refused it
  (the announce rule, a connector that takes no generic operations, a
  blocked login of a step, a refused step of a multi-step operation):
  the `denied` row names `gate:deny`, and `policy_rule_shadow` holds the
  evaluator's rule (`refused_rule` in `policy/stamp.py`, applied by the
  audit writer). The row of a refused call never names a rule that
  allows.
- A verdict of the gate that is none of `run`, `wait` and `deny` counts
  as `deny`: the call is refused and writes its row.
- An Admin's change of rights in the web console keeps
  `default:rights_change.admin_in_web_console`, as before.

The final verdict counts, also when the dispatcher changed the gate's
answer after the gate (a step of an approved run, the wait of a secret
reveal, the step check of an agent). These paths name their own rule
later; until then they show `gate:<verdict>`.

Rows that do not name the deciding rule yet, also with the switch on:

- a call refused before the evaluator runs (a revoked agent, the
  requester check, the MCP profile): `gate:deny`, because the shadow kept
  no rule;
- a call that runs after a person approved it (the resume of the
  approval queue): no rule;
- the rows of a step of a multi-step operation (`enforce_subop_policy` in
  `operations/composite.py`): the step's evaluator rule with `(shadow)`.
  The parent's own row names its deciding rule. Checked by
  `test_composite_step_row_names_the_step_rule_and_the_parent_keeps_its_own`.

### The rule ids on the audit row

The one list of the rule ids. A label is `<source>:<rule id>`
(`RuleStamp.label`). The rule id is a fixed id, or a fixed id plus the id
of a stored object. It never holds a secret, a token or a parameter value.
New rules add their rows at the end of their group.

**Fixed rules** (`policy/fixed_rules.py`). No policy and no admin can lower
them.

| Label | The rule |
|---|---|
| `floor:credential_waits` | A call that reads, writes or makes a credential waits for a person. |
| `floor:rights_change_waits` | A change of rights waits for a person. |
| `floor:policy_change_waits` | A change of the policy waits for a person. |
| `floor:agent_never_approves` | An agent, a service login and a runner never approve. |
| `floor:destructive_waits` | A `destructive` operation always waits for approval. |
| `floor:delete_waits` | A delete waits for approval. |
| `floor:caller_address_waits` | A call to an address that the caller gives always waits for approval. |
| `floor:<id>` (#6958, second part) | A root command on a host always waits. |
| `floor:<id>` (#6958, second part) | A change of rights in a target system waits. |

Today the evaluator names `credential_waits` and `destructive_waits` on a
call row. The other fixed rules reach the row with the second part of
#6961.

**Other floors.** Rules in the code that are not fixed rules.

| Label | The rule |
|---|---|
| `floor:token_runs_only_safe` | A call made with a token runs only `safe` operations at once. A personal agent rule (#6969) can lift it. |
| `role_floor:role_floor` | A person below the operation's role floor is denied. |
| `role_floor:reader_asks_for_change` | A Reader who asks for a change is denied. |

With `CUSTOM_POLICY` on, the token floor comes before the fixed rules in
`call_floors`. So when both make a call wait (for example an agent's
credential read, which is always at least `caution`), the fixed rule names
the wait. With the switch off the order is as before, and the token floor
names it. The verdict is the same.

**Defaults** (`default`). The shipped default for the kind of caller.

| Label | The rule |
|---|---|
| `default:person.safe` | A person's `safe` call runs. |
| `default:person.web.caution` | A person's `caution` call in the web console runs. |
| `default:person.<web or token>.<risk>` | A person's call at a higher risk level waits. A runner gets the `token` form. |
| `default:agent.<risk>` | An agent: `safe` runs, a higher risk level waits, an unknown one is denied. |
| `default:service.<risk>`, `default:service.dangerous`, `default:service.caution_write`, `default:service.root_shell` | A service login: `dangerous`, a `caution` write and a root command wait; the rest runs. |
| `default:read_only_ceiling` | The agent of a Reader never runs a call at once. |
| `default:always_wait` | The operation always waits. |
| `default:rights_change.console`, `default:rights_change.console_refused` | The evaluator's answer for an Admin's change of rights in the web console. |
| `default:rights_change.admin_in_web_console` | An Admin's change of rights in the web console ran at once (the dispatcher writes it). |
| `default:policy_change.admin_in_web_console` | An Admin's change of the policy in the web console ran at once. |

**Grants and limits.**

| Label | The rule |
|---|---|
| `agent_grant:agent_grant` | An agent grant decided. |
| `agent_grant:agent_no_grant` | No grant covers the agent's call, and `AGENT_GRANT_REQUIRED` is on. |
| `standing_grant:standing_grant` | A standing grant cleared a service login's wait. |
| `standing_grant:sandbox_delete_grant` | A sandbox delete grant cleared a delete (before release 0.50; MEHO makes no such grant any more). |
| `run_approval:run_approval` | A run approval cleared a service login's wait. |
| `read_scope:read_scope` | The read limit of a service login denied the call. |

**Customer rules and the row's own sources.**

| Label | The rule |
|---|---|
| `tenant_rule:<name>` | A tenant admin's agent rule (#6969). |
| `gate:<verdict>` | The gate decided, with `run`, `wait` or `deny`: the evaluator gave another answer, or the shadow failed. |
| `model:<rule>` | The policy model decided (`decide_call`, since release 0.50). The rules and their sentences are `RULE_TEXTS` in `operations/decide_call.py`. |
| `approval:<request id>` | A person approved this call (second part of #6961). |
| `override:<override id>` | An admin's edit of the operation decided (second part of #6961). |

**Who may approve.** `may_approve` (`policy/approve.py`) answers with a
rule too. The rule `own_personal_agent` (#6971): a person approves the
request of their own personal agent. It names who may approve a request,
not the rule of a call row.

## `meho policy explain` (#6045)

`POST /api/v1/policy/explain` and `meho policy explain` say why one call
runs, waits or is denied, and who may approve it. Nothing runs and nothing
is written: no audit row for the call, no approval request, no grant use,
no call to an outside system. The REST request itself is logged as
`policy.explain` (a read).

Code: `policy/explain.py` (the work), `policy/explain_asker.py` (who
asks), `policy/explain_models.py` (the answer),
`policy/explain_own_approval.py` (may you approve your own request),
`policy/who_approves.py` (who may approve; shared with the preview),
`api/v1/policy.py` (the route), `cli/internal/cmd/policy/explain.go`.

**Who asks.**

- `me`: the caller. Needs the `operator` role, like the preview and the
  call. `via` can ask for a person in the web interface or with a token;
  without it, as the caller calls.
- `groups` (+ `principal`: `person`, `agent` or `service`): a login made
  up from login group kinds, in the caller's tenant, with a `sub` that no
  grant names. So it has no agent grant, no standing grant, no run
  approval and no read scope. An agent gets at most the `operator` role,
  as a real agent token. Groups that give only `read_only` are refused:
  such a login cannot call operations. Needs a tenant admin or a platform
  admin. `via` is `token` unless asked. The made-up `sub` is
  `WHAT_IF_SUB` (`policy-explain-what-if`): the agent grant service and
  the standing grant service refuse a grant that names it. The question
  also unbinds the hosted agent of the caller's run (`ACTOR_SUB_KEY`), so
  it never reads the grants of the real caller or of a hosted agent that
  acts for the caller.
- `request_id`: the rule stored on an approval request (`policy_rule`,
  `policy_version`) and the groups that may approve it, as the approve
  check sees them: the stored approver groups only while
  `POLICY_APPROVER_ROUTING` is on, else today's rule. Needs the right to
  read approvals.

**Who sees the policy.** Only a tenant admin or a platform admin gets the
whole answer. Everyone else gets it through `without_policy`: the answer,
today's reason, the risk level, the approval flag and the approver
groups. Left out: the matching classification entries, the category and
labels, the place of each evaluator rule, and the approver rule.

**No parameters.** Explain asks about a call with no parameters
(`params={}`). For an operation whose answer depends on its parameters,
the answer is the one of a call without parameters.

**What it answers.** The same steps as the preview, in the same order:
target by name, descriptor and catalog choice (`_resolve_descriptor`),
then `governance_and_gate`, which calls `policy_gate(decide_only=True)` and
the step checks of a multi-step operation. It also gives the gate's own
answer, from before the step check of a multi-step operation. Then, only with
`POLICY_ENGINE_SHADOW` on, `evaluate_call(decide_only=True)`. The gate's
shadow keeps a rule; explain drops it (`forget_rule`).

**Checks after the gate** (`policy/explain_checks.py`,
`refusal_after_gate`). The policy gate is not the last check of a call.
Which checks after the gate a call is asked comes from one function,
`checks_after_gate` (`operations/_after_gate.py`). The dispatcher reads
it before it asks the announce rule and before it asks the ingested check
of a call that waits. Explain reads it too and asks each check with the
same code the call uses. Both ask for the gate's own answer, from before
the step check of a multi-step operation: the call checks the steps only
when the operation runs. So a multi-step write that the gate lets run but
whose step would wait is asked the announce rule.

| Check | Code | Asked when the gate says |
|---|---|---|
| The announce rule of the tenant (`announce_required`): an agent or a service login, not a person | `announce_gate_blocks` (`broadcast/announce_gate.py`) | `run` only. A call that waits is not asked again after the approval. |
| An ingested operation on a target whose connector does not take ingested operations (`ingested_ops_not_accepted`) | `_ingested_ops_refusal` (`operations/dispatcher.py`) | `run` (in the connector lookup) or `wait` |

When one refuses, `answer` is `deny`, and `today` holds `deny` with the
call's reason (`announce_required: ...` or
`ingested_ops_not_accepted: ...`). The evaluator does not know these
checks, so its `same_as_today` is then `false`. A call the gate denies is
not asked again.

**What explain does not check.** `not_checked` is a list of fixed names
(`not_checked()` in `policy/explain_checks.py`). It names each check after
the gate that explain does not ask and that can still refuse the call. A
`run` or `wait` answer with an empty list would mean nothing after the
gate can refuse the call.

| Name | The call's refusal | Listed when the answer is |
|---|---|---|
| `connector_resolution` | `no_connector`, `ambiguous_connector`, `target_required` | `run`, `wait` (asked when the call runs, also after the approval) |
| `operation_param_check` | `refused_before_approval` (`operations/_park_check.py`) | `wait`, when the operation has such a check |
| `destructive_preview_binding` | `preview_binding_required` | `run` (a delete grant in sandbox mode) or `wait`, for a `destructive` operation |
| `permission_preflight` | `write_capability_denied` (asks the vendor) | `wait`, when the operation has a preflight |
| `idempotency_key` | `idempotency_key_conflict` | `wait` |

`deny` gets an empty list. Not listed: a MEHO fault, such as a missing
approval encryption key, and the checks done again after an approval with
the same rules (the steps of a multi-step operation, the role of the
person who runs it). The answer for a stored approval request has no
list. The CLI prints the list last (`Not checked: a, b`).

`tests/test_policy_explain_parity.py` runs a matrix of callers and
operations through explain and through the real call (with the step that
would send the call replaced). It fails on any difference that
`not_checked` does not name.

**May you approve your own request** (`own_approval`, only with
`CUSTOM_POLICY` on, and only when the answer is `wait`). Code:
`policy/explain_own_approval.py`. It says whether the person who asked
may approve the request that the call makes, once for each way to
approve:

| Field | Meaning |
|---|---|
| `web`, `web_reason` | yes, no or `null` for a click in the web console, and why |
| `token`, `token_reason` | yes, no or `null` for an approve on the command line or REST, and why |

How it gets the answer: it builds the request in memory, with the fields
the park would store (who asked, the risk level, "waits only because it
came with a token" from `waits_only_for_token_call`, the change-of-rights
mark, and the approver groups of the routing). Nothing is stored. Then it
asks `approve_right_any_status` (`operations/approval_rights.py`) about
that request: the same check the approve sign and the approve itself
run. A machine login never approves, a change of rights only an admin in
the web console, the own approval rule (`_check_self_approval`: a
MEHO-Admin, a click on a `caution` change that waited only for its
token, or `APPROVAL_ALLOW_SELF_APPROVAL` for a `safe` or `caution`
change), and the routing.

The rule of the part, in the order of the approve step:

- First, who may decide at all: `decide_refusal` in
  `operations/approval_rights.py`, the check the approve step and the
  approve sign run first. An agent login or a service login never
  approves. For them `web` and `token` are `false` for every operation,
  also the ones of the three functions below, and both reasons are the
  text of the approve sign: "Only a person can approve. AI tools and
  other machine logins never approve."
- For a person, where the approve step reads a fact that only the call
  has, `web` and `token` are `null`, and `web_reason` and `token_reason` are both "This
  depends on the values of the call. Explain asks without them." Such
  facts are the values of the call, and the facts of the approval card
  that MEHO reads from the values or from the target (the login, the
  group, the login-realm fact, the platform admin mark and its reason).
  These are the operations registered with one of three functions:
  `register_rights_change_check` (a change of rights only for some
  values), `register_grant_op` (the approval card holds facts that MEHO
  reads from the values or from the target), and
  `register_requester_check` (the check of who may ask reads the
  values). One function decides it: `approve_reads_call_facts` in
  `operations/grant_approval.py`.
- For every other operation of a person, `web` and `token` are `true` or `false`,
  exactly as the approve step decides for that caller, and a refusal has
  the approve step's reason.

The part answers for the person and the request. The approve still
checks at the click what can change until then: the sign-in, the
deadline and the preview binding.

Who sees what: every caller of their own explain answer sees the part, as
on the approve sign of their own request. A reason can name the
MEHO-Admins group, the groups that may approve and the setting
`APPROVAL_ALLOW_SELF_APPROVAL`. Only a tenant admin or a platform admin
also sees the place of a routing entry (such as `install:routing[0]`)
when the routing refuses. For anyone else `without_place` gives the
same sentence without the place; the routing refusal code makes that
text. A part that has no such text (one not built with `of`, for example
read from JSON) gets a neutral reason with no place, never the text with
the place. The answer for a what-if login with groups asks for that made-up
login.

With `CUSTOM_POLICY` off, or when the answer is not `wait`, the key is
left out of the answer. The CLI prints the part after the approver
groups ("May you approve your own request:"); for a `null` value it
prints "depends on the values of the call" and the reason.

Tests: `tests/test_policy_explain_own_approval.py` asks explain through
the route, then makes the real call and the real approve by the same
login, with a click and with a token, for each kind of caller, each risk
level and both settings of `APPROVAL_ALLOW_SELF_APPROVAL`. It fails when
the part and the approve differ. `..._values.py` and `..._card.py` cover
the operations where the part is `null`, `..._routing.py` the routing,
and `test_policy_explain_switch_off.py` compares the whole answer with
the switch off with answers recorded from main.

- `answer`: today's answer (`run`, `wait`, `deny`). While the evaluator is
  off or in shadow mode, today's checks decide (`decided_by: today`).
- `today`: the gate's verdict and reason. When a check after the gate
  refuses the call, `today` holds `deny` with that check's reason.
- `evaluator` (null while the switch is off): its verdict, the rule that
  decided, the floor that decided (when the rule is a `floor` or
  `role_floor`), every step in order (`Decision.steps`), and
  `same_as_today`. Only the `always_wait` step carries `path`: the most
  specific classification entry that makes the operation always wait.
  The other classification entries that match are listed under
  `classification`.
- `classification`: the risk level and the approval flag the call is
  checked with, the category and labels, and every classification entry
  that matches, least specific first, each with its place
  (`install:classifications[0]`, `tenant:classifications[2]`,
  `tenant:override`).
- `approvers` (only when the answer is `wait`): the groups that may
  approve another person's call, and the rule. The groups are MEHO group
  kinds (`MEHO-<kind>`, from `policy/who_approves.py`), not the names of
  the login groups of the install. Each login group of the install is
  bound to one of these kinds. A change of rights: only
  `MEHO-Admins` (`rights_change`). With `POLICY_APPROVER_ROUTING` on: the
  routing entries that fit, the install's first
  (`install:routing[0], tenant:routing[1]`), and `floor`, the install's
  entry: a tenant's routing can only narrow it
  ([policy.md](policy.md), "The install's routing is a floor"). For a
  stored request, the install's routing as it is now, as at the approve
  click; `category_not_stored` with no group when the click refuses the
  request because its category is not known. Else today's rule
  (`default`). For a caller who is not a tenant admin or a
  platform admin, `rule` and `floor` are null.

**A file that is not imported (`file`).** Needs a tenant admin (or a
platform admin for `scope: install`) and `POLICY_CLASSIFICATION` (with it
off, 409: a file changes no answer). The file is checked like
`meho policy validate` (`build_plan`); a file with mistakes is 422 with
the list. Its classification and routing take the place of the stored
policy of its scope; its entries are named `file:classifications[N]` and
`file:routing[N]`. The operation's values are worked out again in the
dispatch order (`policy_in_force`: the code's value, the overrides, the
classification, the floors), so today's gate and the evaluator both see
the file. The steps of a multi-step operation are still checked with the
stored policy.

**A stored policy that is not valid.** A stored classification or a
stored routing that is not valid gives 409 with one sentence that names
it (`InvalidStoredPolicyError`; for the routing `invalid_routing` in
`policy/who_approves.py`). A preview in that state still answers: with
`POLICY_ENGINE_SHADOW` on, its `approvers` is `null` when the routing is
not valid.

## How to read a shadow run

The shadow run is on when `POLICY_ENGINE_SHADOW` is on. With
`CUSTOM_POLICY` on, the compare runs too, also when `POLICY_ENGINE_SHADOW`
is off.

Ask MEHO for the result of a time range:

```
GET /api/v1/audit/policy-shadow?since=7d
```

`since` and `until` take `24h`, `7d` or an ISO-8601 time (`since`
defaults to `24h`, `until` to now). The answer counts whole hours: `since`
moves back and `until` moves forward to the start of an hour, and the
answer says which range it counted.

```json
{
  "since": "...", "until": "...",
  "calls":     {"compared": 18342, "differed": 2, "failed": 0},
  "approvals": {"compared": 311,   "differed": 0, "failed": 0},
  "differences": [
    {"occurred_at": "...", "kind": "call", "caller_kind": "service",
     "connector_id": "...", "op_id": "...",
     "today_answer": "wait", "shadow_answer": "run",
     "shadow_rule": "standing_grant:standing_grant"}
  ],
  "next_cursor": "..."
}
```

Read it in this order:

1. **`compared` first.** It is the number of answers the evaluator
   compared. `differed: 0` means "no difference" only when `compared` is
   above 0. With `compared: 0`, nothing was compared: the switch was off,
   or nobody called.
2. **`failed`.** Compares that broke before an answer. Each one is also a
   `policy_shadow_failed` log line with the error. A run with failures is
   not a clean run.
3. **`differed` and `differences`.** One row per difference, newest first,
   up to `limit` rows (default 100, at most 1000). `today_answer` is the
   answer in force, `shadow_answer` the evaluator's: `run`, `wait` or
   `deny` for a call, `may_approve` or `may_not_approve` for an approval.
   `shadow_rule` is the evaluator's rule as `<source>:<rule id>`. To see
   the steps of the evaluator, find the `policy_shadow_mismatch` line of
   the same time and operation (next section).
4. **`next_cursor`.** When it is not `null`, there are more differences.
   Send the same request again with `cursor=<next_cursor>` to read the
   next page. Keep doing so until `next_cursor` is `null`; then you have
   read every difference of the range. The counts are always for the
   whole range, on every page. To read more than one page, send `since`
   and `until` as two fixed ISO-8601 times, for example the `since` and
   `until` of the first answer, not a relative range such as `7d`.

During a live run, the counts and the list are read one after the
other. So for a moment they can differ by a compare that was written
between the two reads.

What is stored:

- `policy_shadow_counts`: per tenant, hour, kind and login, the three
  counts.
- `policy_shadow_differences`: per difference the time, the kind, the
  operation (connector and op id), the login and its kind, both answers,
  the evaluator's rule and the tenant. **No parameter value and no
  secret.**
- MEHO writes both in one transaction of its own, after the compare. When
  the write fails, or takes longer than half a second
  (`WRITE_LIMIT_SECONDS` in `policy/shadow_results.py`), MEHO stops it.
  The call goes on with today's answer, only the shadow result is lost,
  and `policy_shadow_store_failed_total{kind}` rises by one. On SQLite a
  call can wait for the database's own lock wait (5 s) when another write
  holds the database; the call's answer does not change. An approval
  answer is written in the background, because the "may I approve?"
  answer cannot wait. When the answer is part of an approve or a reject,
  the write starts only when the database session of that approve or
  reject is closed, so it never waits for the approve's own lock.
- With the switch off, nothing is stored and nothing is counted.
- Rows older than 30 days are removed. The clean-up loop of the
  flight-recorder traces does it once per hour
  (`delete_older_than` in `policy/shadow_results.py`).

Who may read: the same people as for the audit log. The `operator` role
or higher, only the own tenant. A machine login (an agent, a service
login) reads only the counts and differences of its own calls.

A compare is one answer of the gate: a call, a preview and the step gate
of a multi-step operation each count. The approval side counts every "may
I approve this?" answer, also the ones that only show a button.

## How to read a mismatch line

```
policy_shadow_mismatch kind=call op_id=<op-id> principal_kind=<kind>
  today_verdict=needs-approval today_reason=<today's reason>
  shadow_verdict=run shadow_rule_source=standing_grant shadow_rule_id=standing_grant
  shadow_trace=[...]
```

- `today_verdict` is what MEHO did. `shadow_verdict` is what the evaluator
  would have done.
- `shadow_rule_*` names the rule that decided in the evaluator.
  `shadow_trace` lists every step in order, as `<source> <rule id>:
  <verdict>`.
- Compare the trace with `today_reason`. The difference is either a bug in
  the evaluator (fix the evaluator) or a rule of today's code that the
  evaluator does not know yet (add it to the evaluator, never change
  today's code in the same change).

For an approval line, `today_may_approve` and `shadow_may_approve` are
the two answers.

## The parity test

`backend/tests/test_policy_evaluate_parity.py` runs every case through
today's code and through the evaluator. It fails on any difference. It
runs in the normal unit test job, in about 90 seconds.

- **Calls** (41,472 cases, one test per `AGENT_GRANT_REQUIRED` setting):
  7 caller kinds (a person in the web interface, a person with a token,
  an agent, a `read_only` agent, a service login, a runner, a hosted
  agent run) x 6 logins (the five login groups, and a platform admin in
  another tenant) x 4 risk levels x 32 combinations of five marks
  (requires approval, write, shows a secret, connects to an address the
  caller gives, needs the `tenant_admin` role) x the grants of the
  caller kind. Today's side is `policy_gate`; the evaluator's side is
  `evaluate_call`, with the same lookups. Both must give the same
  verdict, the same reason class, the same approver groups and the same
  `waits_because`.
  - Grants of the agent rows (agent, `read_only` agent, hosted run): none,
    an agent grant that runs, one that denies, one that needs approval,
    and a wide grant that denies next to a narrower one that runs. These
    rows run with `AGENT_GRANT_REQUIRED` set to `off`, `observe` and `on`.
  - Grants of a service login: none, a standing grant, and a run approval
    of the operations that do not show a secret.
  - Grants of a person and a runner: none, and a standing grant.
- **Grants that never clear**: a table that calls `evaluate` directly
  with a standing grant and a run approval in `Lookups`, for an operation
  that shows a secret, connects to an address the caller gives, needs
  approval for every call, or always waits. The call must still wait.
  The lookups of a real call drop such a grant first, so only this table
  sees a change of `grant_may_clear`, `run_approval_may_clear` or
  `NO_GRANT_MARKS`.
- **Approvals** (9,600 cases): 5 approver kinds x 6 logins x own change
  or not x 5 risk levels (also none) x token wait x role floor x pending
  or decided x change of rights x the break-glass switch. Today's side is
  `approve_right`; the evaluator's side is `may_approve`. Both must
  allow or refuse, for the same reason.
- **Routes and tools**: every REST route with a `require_role` check and
  every MCP tool, for each of the six logins. The evaluator has no route
  table, so the test checks that the evaluator reads the login the same
  way: its role floor for an operation that needs the route's role gives
  the same answer as the door.

The "small team" file is checked in `test_policy_small_team_parity.py`:
its export on a fresh install equals the file, and importing it changes
no answer of any registered operation. That test compares today's answers
before and after the import; it does not compare them with the evaluator.

### How to read a failing case

The test prints up to 20 differing cases, each like this:

```
caller=service login=Operators grant=standing agent_grant_required=off level=dangerous marks=[write]
  today={'verdict': 'run', 'class': 'standing_grant', ...} reason='auto-granted by ...'
  evaluator={'verdict': 'wait', 'class': 'wait', ...} trace=['default service.dangerous: wait', ...]
```

- The first line is the case: who asks, the login, the grant, the
  `AGENT_GRANT_REQUIRED` setting, the risk level and the marks of the
  operation.
- `today` is what MEHO does now, with today's reason text. `evaluator`
  is the evaluator's answer, with every step it took (`trace`).
- The reason class says what let a call run (`default`,
  `standing_grant`, `run_approval`, `agent_grant`) or what refused it
  (`role_floor`, `read_scope`, `agent_no_grant`, `agent_rule`). Every
  call that waits has the class `wait`.
- `approvers` are the login groups that may approve another person's
  call. On today's side they come from `approve_right`, one person of
  each group.
- Find the step in the trace where the two answers part. Then fix the
  evaluator, or add today's rule to it. Never change today's code in the
  same change: report a difference in today's code on its own issue.

An approval case prints the approver, the request and both answers:
today's `may_approve_reason` and rule, and the evaluator's rule.

### What the table does not cover

These are the places where the two answers can differ today. Each has
its own issue; when it is fixed, its line goes away.

- Sandbox mode with a preview hash (#6594). A service login's
  `destructive` call in sandbox mode with a preview hash can differ:
  today's gate checks the hash and what else the call affects before a
  delete grant counts, and the evaluator's lookup finds the grant without
  these checks. The sandbox cases without a hash are in
  `test_policy_shadow.py`.
- A change of rights on the call side (#6595). `Decision.approvers` does
  does not know it yet (only an admin approves it), so the call table
  uses no such operation. The approval table covers it.
- Approver routing (#6596). The evaluator does not know approver routing
  (`POLICY_APPROVER_ROUTING`): `Decision.approvers` and `may_approve`
  always use today's group rule. The test runs with routing off.

Also not in this file:

- Read scopes. The evaluator's read scope step is in
  `test_policy_evaluate.py`.

## Cost

The evaluator itself is a few dictionary and set checks. The added time
comes from the lookups it does next to today's: one or two reads for an
agent, up to three for a service login, none for a person. The load check
`tests/test_policy_shadow_load.py` (opt-in:
`MEHO_RUN_LOAD_TESTS=1 uv run pytest -m load tests/test_policy_shadow_load.py -s`)
prints the time per call with 20,000 registered operations, with the
switch off and on. With the switch on, each compare also writes its
count (and a difference row) in one small transaction.

## Dependencies

- `auth/permissions.py`: `matched_grant` (the matching agent grant,
  before ceilings).
- `operations/service_grants.py`: `consult_and_record_grant(record=False)`.
- `operations/run_approval_gate.py`: `consult_and_record_run_approval(record=False)`.
- `operations/service_read_scopes.py`: `read_scope_denial`.
- `operations/role_floors.py`, `op_classes.py`, `operations/caller_address.py`.

## Tests

- `backend/tests/test_policy_evaluate.py`: the order, every default, the
  floors, the per-principal steps and `may_approve`, without a database.
- `backend/tests/test_policy_shadow.py`: switch off, a forced difference,
  a failure, no grant use, and a table of caller kind x risk level x
  approval flag x delete sign x grant x gate in and out of sandbox mode
  with no difference; the kept rule (#6044).
- `backend/tests/test_policy_shadow_results.py`: the stored result: a
  difference with its fields and the counts, an agreement, a failed
  compare, a failed write, the switch off, no parameter value in a row,
  an approval difference, and the read path with its rights.
- The shared test setup (`backend/tests/conftest.py`) drops the write of a
  "may approve?" compare result that would start in the background. A test
  client used without `with client:` closes its event loop right after the
  request, and a write cut off there can keep the test waiting until its
  time limit. A write that waits for a session's close still runs. A test
  that checks the stored results asks for the fixture `real_compare_write`
  (`test_policy_shadow_results.py` does, for every test).
- `backend/tests/test_operations_dispatcher.py`,
  `backend/tests/test_approval_queue.py`, `backend/tests/test_ui_approvals.py`
  and `backend/tests/migrations/test_migration_0168_add_policy_rule_columns.py`:
  the rule on audit rows, approval requests and the console, and the
  migration on PostgreSQL with the append-only trigger (#6044).
- `backend/tests/test_policy_evaluate_parity.py`: the parity test (see
  "The parity test").
- `backend/tests/test_policy_shadow_load.py`: the load check.
- `backend/tests/test_policy_explain.py`: `meho policy explain`: one
  answer per verdict, the floor, the switch off, a file that is not
  imported, a stored request, who may ask, and no audit row or request.
  `backend/tests/test_policy_explain_access.py`: who sees the policy, the
  made-up login and its grants, the approver groups of a stored request in
  both routing states, and a stored routing that is not valid.
  `backend/tests/test_operations_request_preview.py`: the preview's
  `policy_rule` and `approvers`. `cli/internal/cmd/policy/explain_test.go`.
  `backend/tests/test_policy_explain_own_approval*.py`: `own_approval` and
  the real approve agree. `backend/tests/test_policy_explain_switch_off.py`:
  with `CUSTOM_POLICY` off the answer is the one of main.

## References

- Settings: `Settings.policy_engine_shadow` (`settings.py`).
- Related: [policy-classification.md](policy-classification.md),
  [agent-permission-model.md](agent-permission-model.md),
  [approvals.md](approvals.md).
