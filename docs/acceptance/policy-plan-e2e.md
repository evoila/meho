<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# The policy plan test on a test install

The tables of the policy plan are data in
`backend/tests/policy_plan/plan_tables.yaml`. This test makes its cases from
that data and runs them on a running test install. So the plan itself is
the test: when a cell of the plan changes, its case changes with it.

It has two scripts:

- `scripts/acceptance/policy_plan_cases.py` reads the data file and writes
  the cases (a JSON file). It uses no network.
- `scripts/acceptance/policy_plan_e2e.py` runs the cases against an install
  and writes the result.

## What it proves

On a real install, with real logins and real systems, that MEHO answers as
the plan says. One case for each cell of four tables:

| Table | One case for each | What MEHO must answer |
| --- | --- | --- |
| The default policy | risk level and kind of caller | runs or waits |
| The hard limit | kind of caller; an agent with an agent rule; a service login with a standing grant | a `destructive` call waits |
| Who approves | role, risk level, and how the approver is related to the request | may approve, or may not |
| The rule table | rule | an operation that fits the rule has at least the rule's level |

For each case it checks, on every way in that can show it:

- the answer: runs, waits or refused;
- who may approve it;
- the audit row: the rule that decided, and the kind of caller.

A line passes only when every check it expects was made. An answer that
does not show who may approve, or a request that does not show
`may_approve`, is a failed line.

The cases hold every expected answer. The runner holds none.

The ways in, for each kind of caller:

| Kind of caller | Ways in |
| --- | --- |
| a person | `meho policy explain` (the console way is Task #7715) |
| a personal agent (a person's token) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |
| a service agent (an agent or service login) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |

Only the web console makes a person. A person's token used by REST, MCP
or the command line is a personal agent.

The runner uses REST and MCP. The console way is Task #7715. So every
console line, and every "who approves" case whose request a person makes
in the console (own request, another person's request), is "not
covered", with the note "the console way is Task #7715".

The "who approves" cases read a request of the run as the login of each
role (`GET /api/v1/approvals/{id}`, the field `may_approve`). A role
without access to approvals (HTTP 403) may not approve.

The cell tests in CI test the same cells with made-up operations inside
the test process. This test runs them on a whole running install.

## Rules

- It starts only on a test install: `/api/v1/health` says `yolo_mode: on`,
  or `sandbox_mode: on` while that field exists. Else it stops with exit
  code 2 before any other call.
- The install address must be `https://`. Plain `http://` is only for
  `localhost` and the loopback address.
- No call follows a redirect. A redirect is the answer, so a token never
  goes to another address.
- The run has one tenant ID, fixed at the start. It comes from `tenant`
  in the stand-in file, or from the admin login's health answer. Every
  login must be able to work in it; if one cannot, the run stops with
  exit code 2 before any call. REST and MCP calls send the ID, and
  `meho policy explain` gets it in `MEHO_TENANT`.
- It never approves a request.
- It sends a call that can run (REST or MCP `call_operation`)
  only when the stand-in file marks the operation with `may_run: true`.
  One check decides this for every way in. Else that line is "not
  covered". So the person who writes the stand-in file picks, for each
  level, an operation that does no harm on the install, and marks it
  `may_run: true`. The cells of a level without one are not covered.
- It keeps the work reference of each call before it sends it. At the
  end it looks up each call with no clear answer, then rejects every
  request of the run. The reason names the run. A request it cannot
  reject, or a lookup that fails, is a `[left]` line, and the exit code
  is 1. A reject that answers HTTP 409 is a `[left]` line too: someone
  may have approved the request.
- Each lookup and each reject at the end stands alone: a fault, also a
  broken answer, is a `[left]` line for that request, and the cleanup
  goes on. A waiting request that the lookup finds but cannot reject
  (it shows no id) is a `[left]` line with its work reference.
- It never prints or writes a token. Every token it read at the start
  is on its list of secrets. Everything it prints or writes goes through
  one writer. Each value from an answer of MEHO (a text, a list, an
  error) is hidden before a text is made from it. Then the writer checks
  the text for each secret, as it is, as JSON writes it and as Python
  writes it. If one is still there, it writes nothing and ends with exit
  code 1.
- A case that the install cannot run is "not covered", never passed.
- One test says whether an answer is good, and every place that reads a
  preview or a call answer asks it first. A preview is good only with
  HTTP 200 and the status `ok`; a call only with HTTP 200 and the status
  `ok`, `awaiting_approval` or `denied`. Any other answer (unavailable,
  error, rate limited, an HTTP error) is a failed line, and no call
  follows a preview that is not good. Only a level that differs on this
  install, or a known role limit (HTTP 403 `insufficient_role`, for
  example a Reader who may not make the request of an approval case),
  makes a case "not covered".
- A console line is always "not covered" with the note "the console way
  is Task #7715". This is decided first, before any login, operation or
  setup result.
- Each line is saved as soon as its way in finishes. If the run stops
  early, it still writes the lines that ran, with only the kind of fault.

## Write the stand-in file

The stand-in file is YAML. It says which real operation of the install
stands for each risk level and each rule, and which logins make the
calls. It holds no secret: each login names the environment variable that
holds its token. An example with made-up names:
`scripts/acceptance/policy-plan-e2e.example.yaml`.

| Key | What it holds |
| --- | --- |
| `install` | The address of the test install: `https://`, or `http://` for `localhost` and the loopback address. |
| `tenant` | The tenant to test in, by name or ID. Without it, the tenant of the admin login. |
| `cli` | The `meho` command line, signed in (`meho login`) to this install as an Admin. Without it, the `explain` lines are not covered. |
| `logins` | Each login: `kind` (`person`, `agent` or `service`), `role` (`Reader`, `Operator`, `Admin` or `Platform Admin`), `token_env`. |
| `admin` | The login that reads the health answer, the audit rows and the requests, and rejects the requests at the end. An Admin or a Platform Admin. |
| `callers` | The login of each kind of caller: `person` (a person, for its `explain` lines), `personal_agent` (a person), `service_agent`. For the hard limit also `personal_agent_with_agent_rule`, `service_agent_with_agent_rule` and `service_agent_with_standing_grant`. A login with the agent rule must differ from the login of `personal_agent` and of `service_agent`; with the same login, those cases are not covered. |
| `roles` | The login of each role, for the "who approves" cases. |
| `levels` | One operation of each risk level: `connector`, `op_id`, `target`, `params`, `may_run`. Only an operation with `may_run: true` gets a real call. |
| `rules` | One operation for each rule of the rule table. The runner only asks its level. |

Set up the agent rule and the standing grant before the run: an agent
rule that lets the login of `..._with_agent_rule` run up to `dangerous`,
and a standing grant of the login of `service_agent_with_standing_grant`
for the `destructive` operation. Keep the agent rule away from the logins
of `personal_agent` and `service_agent`: their cases test the default
policy. An agent rule matches by role, kind of caller and connector, so
give the logins with the rule a role that the plain logins do not have.
MEHO lets an agent login act at most as an Operator, so give the rule's
service-agent role to a service login. At the start the runner previews
one waiting operation as both logins of each pair. Both previews must be
good; then the plain login must wait and the login with the rule must
run. If not, the agent rule cases are "not covered", and the note says
why; a preview that is not good fails them. Before the standing-grant
case, the runner reads the grants of that login. Without an active grant
for the `destructive` operation, the case is "not covered".

The runner checks the level of each operation of `levels` first. An
operation with another level on this install makes its cases "not
covered". A preview that fails makes its cases fail.

## Run it

The scripts need Python 3.12 or newer and PyYAML. From the root of the
repo:

```bash
python3 scripts/acceptance/policy_plan_cases.py --out cases.json
export PPE_ADMIN_TOKEN=...      # and every other variable the stand-in file names
python3 scripts/acceptance/policy_plan_e2e.py \
  --cases cases.json --stand-in stand-in.yaml --out results.jsonl
```

Exit codes:

- `0`: no case failed, and no request of the run may still wait.
- `1`: a case failed, a request of the run may still wait, no cell was
  covered, or the run stopped early.
- `2`: wrong use, a variable is not set, the install is not a test
  install, or a login cannot work in the run's tenant.

## Read the result

The summary, for example:

```text
policy plan test, run policy-plan-e2e-1a2b3c4d, install https://meho.example.test
cells: 114; covered: 66 (passed: 64, failed: 2); not covered: 48
lines: pass 107, fail 2, not covered 48
requests of this run rejected at the end: 34; may still wait: 0
[FAIL] default_policy:caution:service_agent (rest): expected wait, got run; audit row 3f0c...
```

- A cell is covered when at least one of its lines ran.
- `[FAIL]` names the cell, the way in, what differs, and the audit row.
- `[left]` names a request of the run that may still wait, or a call
  whose request could not be looked up.

The result file (`--out`) has one JSON line per case and way in:

| Field | What it holds |
| --- | --- |
| `cell` | The case, for example `approve:Operator:dangerous:any_agent`. |
| `way` | `console`, `rest`, `mcp_call`, `mcp_preview`, `explain`, `approval_read` or `rest_preview`. |
| `expected` | What the plan says. |
| `got` | What the install answered. |
| `result` | `pass`, `fail` or `not covered`. |
| `audit_id` | The audit row of the call, when the way in writes one. |
| `note` | Why it failed, or why it is not covered. |

Some cells are never covered by this runner: a request with nobody known
behind it, a request of a call that runs at once (no request waits), and
the console way, which is Task #7715.

The expected rule ids of the audit row are the ids that
`backend/src/meho_backplane/policy/model.py` writes, for example
`model:destructive_waits`. A cell whose answer has no known rule id is
still a case: only its rule check is not covered, and its note says so.
While parts of MEHO still decide by the older
rules, some lines fail. The result then shows which cells differ from the
plan.

## Tests

`scripts/tests/test_policy_plan_e2e.py` runs the generator on the real data
file, and the runner against a made-up install on 127.0.0.1
(`scripts/tests/policy_plan_e2e_fixture.py`). The CI job `policy-plan-e2e`
in `.github/workflows/linux-server-test.yml` runs them:

```bash
python -m unittest discover -s scripts/tests -p 'test_policy_plan_e2e.py' -v
```
