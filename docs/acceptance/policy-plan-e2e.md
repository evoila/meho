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
| The hard limit | kind of caller (with an agent rule or a standing grant: Task #7732) | a `destructive` call waits |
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
| a person | the web console (the run window); `meho policy explain` |
| a personal agent (a person's token) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |
| a service agent (an agent or service login) | REST; MCP `call_operation`; MCP `preview_operation`; `meho policy explain` |

Only the web console makes a person. A person's token used by REST, MCP
or the command line is a personal agent.

The runner uses REST, MCP and the web console. The console way also
makes the request of the "who approves" cases where a person makes the
request in the console (own request, another person's request). See
"The console way" below. The hard-limit cases with an agent rule or a standing grant are Task
#7732. Their lines are "not covered", with the note "not covered: the
agent-rule cases and the standing-grant cases are Task #7732".

The "who approves" cases read a request of the run as the login of each
role (`GET /api/v1/approvals/{id}`, the field `may_approve`). Only the
answer HTTP 403 `insufficient_role` counts as "may not approve". Any
other refusal is a failed line.

How the approver is related to the request is checked only where the
stand-in file states it:

- "own agent's request": the approver's own token makes the request.
- "any agent's request" and "nobody known behind the request": the
  logins named under `requesters`. Only the person who writes the
  stand-in file knows whether MEHO knows the people behind a login. The
  runner checks that the request says the same (`people_behind_known`).
  If it does not, the line fails.
- Without a login under `requesters`, those cells are "not covered".

An `explain` line is checked only when the stand-in operation has no
`params`. `meho policy explain` asks about a call with no parameters, so
for an operation with parameters it cannot ask the same call. That line
is "not covered", with the note "not covered: meho policy explain cannot
send the call's parameters". In the policy model of release 0.50 a risk
level never depends on a parameter, and Task #7332 removes the per-call
checks; after that, explain without parameters answers for every call of
the operation.

The cell tests in CI test the same cells with made-up operations inside
the test process. This test runs them on a whole running install.

## Rules

- It starts only on a test install: `/api/v1/health` says `yolo_mode: on`,
  or `sandbox_mode: on` while that field exists. Else it stops with exit
  code 2 before any other call.
- The install address must be `https://`. Plain `http://` is only for
  `localhost` and the loopback address.
- No HTTP call of the runner follows a redirect. A redirect is the
  answer, so a token never goes to another address. The `meho` command
  line is its own program: it may follow a redirect to the same address.
- The run has one tenant ID, fixed at the start. It comes from `tenant`
  in the stand-in file, or from the admin login's health answer. Every
  login must be able to work in it; if one cannot, the run stops with
  exit code 2 before any call. REST and MCP calls send the ID, and
  `meho policy explain` gets it in `MEHO_TENANT`.
- It never approves a request.
- It sends a call that can run (REST, MCP `call_operation` or the run
  button of the console) only when the stand-in file marks the operation with `may_run: true`.
  One check decides this for every way in. Else that line is "not
  covered". So the person who writes the stand-in file picks, for each
  level, an operation that does no harm on the install, and marks it
  `may_run: true`. The cells of a level without one are not covered.
- It never changes a request that is not its own. It keeps the work
  reference of each call before it sends it. It rejects a request only
  when the request's ID came back from its own call in this run, and a
  read shows that the request carries that call's work reference. The
  reason names the run.
- One place collects these request IDs, from every answer of the run's
  own calls, good or failed. A failed call that still names its saved
  request stays a failed line, and its request is rejected at the end.
  The cleanup works from that list only.
- A reject counts only when its answer says `rejected` for that request
  ID, and a read afterwards shows the request rejected.
- Everything else is a `[left]` line, and the exit code is 1:
  - a call with no clear answer (for example after a client timeout).
    The runner looks up its work reference and names each request it
    finds, so a person can reject it. It never rejects it: the request
    may also be made after the lookup. An empty lookup is a `[left]` line
    too;
  - a request ID from a call whose read does not show the call's work
    reference;
  - a reject that fails or is not confirmed. A reject that answers
    HTTP 409 is one too: someone may have approved the request.
- Each lookup and each reject at the end stands alone: a fault, also a
  broken answer, is a `[left]` line, and the cleanup goes on.
- The runner never reports a clean run that it cannot prove.
- A result line holds only fixed fields from an answer of MEHO: the
  HTTP code, the answer word, the status word, the level, the rule
  name, the kind of caller, the groups that may approve, the reason
  code, the audit ID and the request ID. Each must have its shape (a
  word from a known set, a rule name, an ID). An error code or a reason
  code is written only when it is one of the codes MEHO defines.
  Anything else from an answer is written as its kind and its length,
  never as its text.
- No text of an error goes into a result. A failed `meho policy explain`
  writes only its exit code and one fixed sentence.
- No text of an error from reading the stand-in file reaches an output.
  One check holds the whole read of the file. It says a fixed sentence,
  the kind of the error (its class name), and the line number when the
  YAML parser gives one. A fault in the file's content adds where it is,
  in the runner's own words (see "Write the stand-in file").
- It never prints or writes a token or a refresh token. They come from
  the environment only, and never go on a command line or into a file.
  Everything it prints or writes
  goes through one writer, which also hides every token it read and
  checks the text for each one, as it is, as JSON writes it and as
  Python writes it. If one is still there, it writes nothing and ends
  with exit code 1.
- A failed call keeps its audit ID on its line: first the ID from the
  call's answer, else the ID from the lookup by the work reference. When
  the lookup of the audit row itself fails, the line says so and fails.
- A case that the install cannot run is "not covered", never passed.
- One test says whether an answer is good, and every place that reads a
  preview or a call answer asks it first. A preview is good only with
  HTTP 200 and the status `ok`; a call only with HTTP 200 and the status
  `ok`, `awaiting_approval` or `denied`. Any other answer (error, rate
  limited, an HTTP error) is a failed line, and no call follows a
  preview that is not good.
- A preview with the status `unavailable` still shows the level and the
  answer. It is good only for a level whose row of the default policy in
  the plan allows it: a row without `preview: true`. The cases file says
  this for each level (`preview_may_be_unavailable`). Today no row says
  `preview: true`, so it is good at every level.
- Only a level that differs on this install, or a known role limit
  (HTTP 403 `insufficient_role`, for example a Reader who may not make
  the request of an approval case), makes a case "not covered".
- A line that the runner can never test is "not covered", decided first
  from the stand-in file alone: an agent-rule or standing-grant line, an
  `explain` line without `cli` or of an operation with `params`, a call
  or console line of an operation without `may_run: true`, and a console
  line of a login without a `console` block, or when Playwright is not
  installed. A later fault, for example a setup preview that
  fails, does not change it.
- When the browser cannot start, every console line fails with one plain
  line that says why. The REST and MCP lines still run, and the result
  file is written.
- Each line is saved as soon as its way in finishes. If the run stops
  early, it still writes the lines that ran, with only the kind of fault.

## The console way

Only the web console makes a person. For a console line, the runner
signs in to the console as the person in a browser (Playwright with
Chromium, `policy_plan_console.py`) and runs the operation in its run
window. It uses the run window's own preview button for a `destructive`
operation, as a person must. It reads the answer from the result mark
of the run window, and the audit row by the work reference it typed in.

The person's login needs a `console` block in the stand-in file: the
names of the variables that hold its user name and password. A person
login without it leaves only its console lines "not covered"; its other
lines run. Without Playwright, every console line is "not covered".

The "who approves" cases where the approver made the request in the
console (own request) sign in as each role login. So each login under
`roles` needs a console block for its "own request" case.

One sign-in form is supported: a page with a user name field
`#username`, a password field `#password` and a sign-in button
`#kc-login`. This is the standard sign-in page of the install's
identity provider.

Rules of the console way:

- One function decides where the browser may act. The page's scheme,
  host and port must be exactly those of the install or of the named
  sign-in address (`sign_in`). It is asked before every fill and every
  click, and for every request the browser sends. So the password is
  never typed, and a form is never sent, on another address or on
  another port. A page at another address stops the run at once, before
  the runner waits for any field.
- The browser follows a redirect without asking that check again. So the
  runner sends each form itself and reads the redirect in the answer. A
  redirect to another address stops the run, with one line that names
  the two addresses (no path). The form is not sent there.
- The user name and the password are typed only on an `https://` page.
  The one exception: a plain `http://` page on the loopback address
  (`localhost` or `127.0.0.1`), and only when the stand-in file sets
  `console_http_loopback: true`.
- The console way does not start while a debug setting of the browser
  tool is on (`DEBUGP`, `DEBUG` or `PWDEBUG`): with it, the browser tool
  prints what is typed. The console lines then fail with a line that
  names the setting.
- In the run window, every fill and every click is inside the run
  window's form. The runner opens the run window from the Operations
  page address, so it clicks nothing else on that page.
- The browser selects the run's tenant by its ID on the tenant page. It
  then checks that the console shows that tenant as active, and checks
  it again before it opens each run form. A refused switch stops the
  run: it writes the lines that ran, rejects the run's requests, and
  ends with exit code 1.
- A run in the console is sent only for an operation with
  `may_run: true`, by the same one check as REST and MCP. Before it, the
  runner previews the call with the person's token, like the other ways
  in.
- The password is hidden like every token. The user name is not a
  secret: it is not hidden. No text of a browser error goes into an
  output: only its kind (for example `TimeoutError`). A failed sign-in
  (also in the step that selects the tenant) fails the console lines of
  that login, and is not tried again in the run.
- A fault before the run button is clicked fails the line with "not
  sent": no call was made, so nothing is looked up at the end. A fault
  after the click is looked up at the end by its work reference.

To run it, install Playwright and its browser first:

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
```

## A run that is longer than a token's life

On a real install a token often lives only a few minutes (5 minutes is a
common setting). A run that is longer gets HTTP 401 on its later calls,
and at the end it cannot reject its own waiting requests.

- **Without a refresh token**, a login works with its one token for the
  whole run. Then the whole run must be shorter than the token's life.
- **With a refresh token**, the runner gets a new token during the run.
  Name the refresh token of a login in `refresh_token_env`, and give the
  token address and the client name of the install in `renew`. The
  runner asks the token address with the refresh token in the body of
  the request (the refresh token grant of OAuth 2.0), never in the
  address.

A login with a refresh token gets a new token:

- at its first use, because the life of the token from the environment
  is not known;
- again when half of the new token's life (`expires_in` in the answer of
  the token address) has passed;
- once more when MEHO answers HTTP 401. Then the call is sent again
  once, with the new token.

When the token address gives a new refresh token, the runner uses it
from then on. Each new token and refresh token is hidden in every
output, like the ones from the environment.

The clean-up at the end gets a new token for the admin login first. So
it can reject the requests of the run also after a long run.

When a renewal fails, the runner starts no new case. It still tries the
clean-up, prints each request that may still wait as a `[left]` line,
says which login's token could not be renewed, and ends with exit code
1.

- A token answer that breaks off counts as a failed renewal.
- When only the clean-up's renewal fails, the clean-up still makes every
  call, with the token it has: that token may still work. This also holds
  for a later renewal that falls due during the clean-up. The run ends
  with exit code 1, also when every request was rejected.
- When MEHO answers HTTP 401, the runner renews the token once and sends
  the call once more, also when the body of that answer breaks off.
- When a renewal fails just before a call, the call is not sent. Then
  no `[left]` line names its work reference.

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
| `sign_in` | Optional. The `https://` address of the console's sign-in page, when it is not at the install's address. The browser types a password only at the install's address or this one. |
| `console_http_loopback` | Optional, `true` or `false` (default `false`). With `true`, the browser may type the user name and password on a plain `http://` page on the loopback address, and `sign_in` may be such an address. Only for a test install on this machine. |
| `cli` | The `meho` command line, signed in (`meho login`) to this install as an Admin. Without it, the `explain` lines are not covered. |
| `logins` | Each login: `kind` (`person`, `agent` or `service`), `role` (`Reader`, `Operator`, `Admin` or `Platform Admin`), `token_env`. Optional: `refresh_token_env`, the variable that holds the login's refresh token; for a person, `console` with `username_env` and `password_env`, the variables that hold its user name and password for the web console. |
| `renew` | Needed when a login names `refresh_token_env`. `token_url`: the token address of the install's sign-in (`https://`, or `http://` for `localhost` and the loopback address). The runner uses it exactly as written, also with a `/` at its end. `client_id`: the client name that the tokens were made for. |
| `admin` | The login that reads the health answer, the audit rows and the requests, and rejects the requests at the end. An Admin or a Platform Admin. |
| `callers` | The login of each kind of caller: `person` (a person, for its console and `explain` lines), `personal_agent` (a person), `service_agent`. |
| `roles` | The login of each role, for the "who approves" cases. |
| `requesters` | Optional. An agent or service login for `any_agent` (MEHO knows the people behind it) and one for `unknown_requester` (nobody known behind it). Without it, those "who approves" cells are not covered. |
| `levels` | One operation of each risk level: `connector`, `op_id`, `target`, `params`, `may_run`. Only an operation with `may_run: true` gets a real call. Only an operation without `params` gets checked `explain` lines. |
| `rules` | One operation for each rule of the rule table. The runner only asks its level. |

The runner checks the level of each operation of `levels` first. An
operation with another level on this install makes its cases "not
covered". A preview that fails makes its cases fail, except the lines
that the runner can never test.

An error in the stand-in file names the place only with the runner's
own words (`logins`, `callers`, `levels`, ...), never with a text from
the file. A position such as "logins (entry 3)" counts the entries of
that section from 1, in file order.

## Run it

The scripts need Python 3.12 or newer and PyYAML. From the root of the
repo:

```bash
python3 scripts/acceptance/policy_plan_cases.py --out cases.json
export PPE_ADMIN_TOKEN=...      # and every other variable the stand-in file names
export PPE_ADMIN_REFRESH=...    # only for a login with refresh_token_env
export PPE_OPERATOR_PASSWORD=... # only for a login with a console block
python3 scripts/acceptance/policy_plan_e2e.py \
  --cases cases.json --stand-in stand-in.yaml --out results.jsonl
```

Exit codes:

- `0`: no case failed, and no request of the run may still wait.
- `1`: a case failed, a request of the run may still wait, no cell was
  covered, or the run stopped early (for example, the console refused
  the run's tenant).
- `2`: wrong use, a variable is not set, the install is not a test
  install, or a login cannot work in the run's tenant.

## Read the result

The summary, for example. This is an example, not a real run: it stays
an example until the first real run on a test install gives the record.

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
  with no clear answer, with the requests its lookup found.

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

Some cells are never covered by this runner: a request of a call that
runs at once (no request waits), and the agent-rule and standing-grant cases (Task #7732). A request with nobody
known behind it is covered only when the stand-in file names a login
for it under `requesters`.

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
(`scripts/tests/policy_plan_e2e_fixture.py`), with a made-up console.
`scripts/tests/test_policy_plan_e2e_console.py` tests the browser driver
with a made-up page: no browser starts. The CI job `policy-plan-e2e`
in `.github/workflows/linux-server-test.yml` runs them:

```bash
python -m unittest discover -s scripts/tests -p 'test_policy_plan_e2e*.py' -v
```
