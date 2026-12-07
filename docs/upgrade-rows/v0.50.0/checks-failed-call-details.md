## Note
A new switch `CHECKS_FAILED_CALL_DETAILS`, off by default. With it on, the stored result of a check run whose call failed also names the HTTP status of the call (for example HTTP 404), or the phase (for example `connect` or `read timeout`) when no HTTP answer came. It never stores the path of the call. A check that runs on a remote runner stores `reason: runner_error`, and the line does not show for it. The dashboard page and the check list show this as one line under the state. The caller's answer and the audit row do not change. With the switch off, nothing changes. See https://github.com/evoila/meho/blob/main/docs/codebase/sensor.md.

## Action
None. To turn it on, set the switch with Helm: `extraEnv: [{name: CHECKS_FAILED_CALL_DETAILS, value: "true"}]`.
