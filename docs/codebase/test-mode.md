# Test mode (`YOLO_MODE`)

Test mode is the one switch for a test install. It is off by default and
holds for the whole install. With it on, one robot login approves waiting
requests in the web console, by the robot's own rules. MEHO gets no new
way to approve: no MCP tool, no REST route and no CLI command reads test
mode.

Never turn test mode on for an install that reaches real systems.

## Overview

- `YOLO_MODE=true` turns test mode on. It is an install variable, read at
  start. Nothing is stored: a change needs a restart.
- `YOLO_MODE_ROBOT_SUB` names the robot login: the `sub` of a person-like
  Keycloak user that a robot uses in the web console. With `YOLO_MODE` on
  and `YOLO_MODE_ROBOT_SUB` empty, MEHO refuses to start with a plain
  message.
- With test mode on, the robot login approves in the web console without
  the approval sign-in. Every other login keeps every sign-in rule.
- The robot login keeps its role. A robot login with the Reader role is
  refused like any Reader. The approve rules (who may approve which risk
  level, the self-approval rule) hold as for a person.
- The fresh sign-in for the dangerous settings still holds for the robot
  login: turning approval off, an admin's own change of rights, a change
  of the policy. The robot can sign in again by itself for those.
- A delegated decision (an approve or reject whose reason ends with an
  `Instructed-by:` block) is allowed only while test mode is on.
- Test mode replaces the old sandbox mode (`MEHO_SANDBOX_MODE`). Its code
  is removed in later steps of release 0.50.

Where test mode shows:

| Surface | What it shows |
|---|---|
| Web console | A red banner on every page: "Test mode is on. A robot login approves waiting requests on this install. Do not connect real systems." The element has `data-yolo-banner`. |
| `GET /api/v1/health` | `yolo_mode: "on"` or `"off"`. |
| `GET /ready` | `features.approval_queue.yolo_mode` (for a caller with metrics access). |
| `GET /version` | `YOLO_MODE` in `agent_switches`: it changes what an agent reads. |
| MCP | The server instructions start with one `<<TEST_MODE>>` … `<<END_TEST_MODE>>` block with the banner sentence. `meho_status` carries `yolo_mode: "on"`. With test mode off, nothing is added to either. |
| `meho status`, `meho login` | One warning line on stderr. |
| Audit log | One `test_mode.on` row at each start with test mode on. |
| Log | One `test_mode_on` warning line at each start with test mode on. |

## Key types

All in `backend/src/meho_backplane/yolo_mode.py`:

- `yolo_mode_active()` and `yolo_mode_label()`: whether test mode is on,
  read from the settings.
- `is_test_mode_robot(operator)`: true only when test mode is on, the
  robot login is set, and the login's `sub` is exactly that value.
- `start_yolo_mode(settings)`: the start step (called from `main.py`,
  right after the sandbox mode step). It refuses an empty robot login
  (`YoloModeConfigError`). With test mode on it writes the audit row and
  the warning line.
- `TEST_MODE_BANNER`, `TEST_MODE_ROBOT_RULE` (`test_mode:robot_approval`),
  `TEST_MODE_AUDIT_PATH` (`test_mode.on`).

In `backend/src/meho_backplane/auth/approval_sign_in.py`:

- `ApprovalAuth.test_mode_robot`: the proof of a robot approve.
- `test_mode_robot_auth(operator)`: builds that proof from the session's
  own sign-in (`channel: web`, the session's `auth_time`, `sid` and `acr`).

## Control flow

A console approve (`POST /ui/approvals/{id}/approve`):

1. The route calls `web_approval_auth`
   (`ui/routes/approvals/sign_in.py`). When `is_test_mode_robot` is true,
   it returns `test_mode_robot_auth(operator)` and asks no approval
   sign-in. For every other login it runs the approval sign-in check as
   before.
2. `approve_request` (`operations/approval_queue.py`) checks the role,
   the approve rules and the request as for every approve.
3. For a robot proof (`_is_test_mode_robot_proof`: the proof is marked and
   the login is still the robot with test mode on), the sign-in age and
   one-use checks are not asked. Any other proof keeps them.
4. The `approval.decision` audit row carries `approval_auth` with
   `test_mode_robot: true`, and `rule: "test_mode:robot_approval"`.

The Approve button: `approve_sign_in_state` tells the console that the
robot login needs no sign-in, so the button is active.

A console reject needs no new sign-in for anyone, so nothing changes there.

A REST or CLI approve builds its proof with
`check_fresh_approval_sign_in`, which never marks a proof as a robot
proof. So test mode changes nothing on those paths. The guard test
`test_no_approve_path_outside_the_console_reads_test_mode` in
`backend/tests/test_yolo_mode.py` fails when a REST route, an MCP tool or
a CLI command that approves names test mode.

A start:

1. `start_yolo_mode` runs after the sandbox mode step in the app start.
2. Test mode off: nothing happens.
3. Test mode on: an empty `YOLO_MODE_ROBOT_SUB` refuses the start. Else one
   audit row is committed (`path: test_mode.on`,
   `operator_sub: system:test-mode`, class `security_event`, no tenant,
   payload `{yolo_mode, host, robot_sub}`; `host` is the host of the MCP
   resource URI), and one `test_mode_on` warning line is logged.

## Settings and chart

| Setting | Env var | Helm value | Default |
|---|---|---|---|
| `Settings.yolo_mode` | `YOLO_MODE` | `config.yoloMode.enabled` | `false` |
| `Settings.yolo_mode_robot_sub` | `YOLO_MODE_ROBOT_SUB` | `config.yoloMode.robotSub` | empty |

The chart renders both variables only when `config.yoloMode.enabled` is
true. The chart schema then requires a non-empty `robotSub`. Both are
install variables and never in the settings file (see
[settings.md](settings.md)).

## Dependencies

- The console approval sign-in: [approvals.md](approvals.md) and
  `auth/web_approval_sign_in.py`.
- The MCP server instructions: `mcp/server.py` (`_test_mode_band`).
- The CLI: `cli/internal/cmd/status.go` (`printTestModeWarning`,
  `checkTestMode`), called from `status.go` and `login.go`.

## Known issues

- The CLI warning after `meho login` reads `/api/v1/health` with the new
  login. A login that may not read the health gets no warning there.

## References

- Operator guide: docs-site "Approvals and break-glass", section "Test mode".
- Delegated decisions: [approvals.md](approvals.md), section "Delegated
  decisions are allowed only while test mode is on".
