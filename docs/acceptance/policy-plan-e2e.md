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

The cases hold every expected answer. The runner holds none.

The ways in, for each kind of caller:

| Kind of caller | Ways in |
| --- | --- |
| a person | a click in the web console; `meho policy explain` |
| a personal agent (a person's token) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |
| a service agent (an agent or service login) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |

Only the web console makes a person. A person's token used by REST, MCP
or the command line is a personal agent.

The "who approves" cases read a request of the run as the login of each
role (`GET /api/v1/approvals/{id}`, the field `may_approve`). A role
without access to approvals (HTTP 403) may not approve.

The cell tests in CI test the same cells with made-up operations inside
the test process. This test runs them on a whole running install.

## Rules

- It starts only on a test install: `/api/v1/health` says `yolo_mode: on`,
  or `sandbox_mode: on` while that field exists. Else it stops with exit
  code 2 before any other call.
- It never approves a request.
- It sends a call that can run (REST, MCP `call_operation`, the console)
  only when the stand-in file marks the operation with `may_run: true`, or
  when MEHO's preview of the same call (for the console: `explain` for a
  person in the web console) says that it waits or is refused. Else that
  line is "not covered".
- At the end it rejects every request of the run that still waits. The
  reason names the run. A request it cannot reject is a `[left]` line,
  and the exit code is 1.
- It never prints or writes a token or a password. It hides every one it
  read in every line.
- A case that the install cannot run is "not covered", never passed.

## Write the stand-in file

The stand-in file is YAML. It says which real operation of the install
stands for each risk level and each rule, and which logins make the
calls. It holds no secret: each login names the environment variable that
holds its token. An example with made-up names:
`scripts/acceptance/policy-plan-e2e.example.yaml`.

| Key | What it holds |
| --- | --- |
| `install` | The address of the test install. |
| `cli` | The `meho` command line, signed in (`meho login`) to this install as an Admin. Without it, the `explain` lines are not covered. |
| `logins` | Each login: `kind` (`person`, `agent` or `service`), `role` (`Reader`, `Operator`, `Admin` or `Platform Admin`), `token_env`. A person can have a `console` block with `username_env` and `password_env`. |
| `admin` | The login that reads the health answer, the audit rows and the requests, and rejects the requests at the end. An Admin or a Platform Admin. |
| `callers` | The login of each kind of caller: `person` (a person with a `console` block), `personal_agent` (a person), `service_agent`. For the hard limit also `personal_agent_with_agent_rule`, `service_agent_with_agent_rule` and `service_agent_with_standing_grant`. |
| `roles` | The login of each role, for the "who approves" cases. |
| `levels` | One operation of each risk level: `connector`, `op_id`, `target`, `params`, `may_run`. |
| `rules` | One operation for each rule of the rule table. The runner only asks its level. |

Set up the agent rule and the standing grant before the run: an agent
rule that lets the login of `..._with_agent_rule` run up to `dangerous`,
and a standing grant of the login of `service_agent_with_standing_grant`
for the `destructive` operation. Keep the agent rule away from the logins
of `personal_agent` and `service_agent`: their cases test the default
policy.

The runner checks the level of each operation of `levels` first. An
operation with another level on this install makes its cases "not
covered".

## Run it

The scripts need Python 3.12 or newer and PyYAML. The console click also
needs Playwright with Chromium (`pip install playwright` and
`playwright install chromium`). From the root of the repo:

```bash
python3 scripts/acceptance/policy_plan_cases.py --out cases.json
export PPE_ADMIN_TOKEN=...      # and every other variable the stand-in file names
python3 scripts/acceptance/policy_plan_e2e.py \
  --cases cases.json --stand-in stand-in.yaml --out results.jsonl
```

Exit codes:

- `0`: no case failed, and no request of the run still waits.
- `1`: a case failed, or a request of the run still waits.
- `2`: wrong use, a variable is not set, or the install is not a test
  install.

## Read the result

The summary, for example:

```text
policy plan test, run policy-plan-e2e-1a2b3c4d, install https://meho.example.test
cells: 114; covered: 66 (passed: 64, failed: 2); not covered: 48
lines: pass 107, fail 2, not covered 48
requests of this run rejected at the end: 34; still waiting: 0
[FAIL] default_policy:caution:service_agent (rest): expected wait, got run; audit row 3f0c...
```

- A cell is covered when at least one of its lines ran.
- `[FAIL]` names the cell, the way in, what differs, and the audit row.
- `[left]` names a request of the run that still waits.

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
behind it, and a request of a call that runs at once (no request waits).
A person's own request needs that person's `console` block.

The expected rule ids of the audit row are the ids that
`backend/src/meho_backplane/policy/model.py` writes, for example
`model:destructive_waits`. While parts of MEHO still decide by the older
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
