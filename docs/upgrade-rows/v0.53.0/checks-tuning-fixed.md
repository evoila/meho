## Note

`CHECKS_INVESTIGATION_POLL_TIMEOUT_SECONDS`, `GATEWAY_RUNNER_STALE_AFTER_MULTIPLIER`, `SENSOR_AUTH_FAILURE_PARK_THRESHOLD`, `SENSOR_RUNNER_STALL_AFTER_TICKS`, `CHECKS_ALERT_ADVISORY_WINDOW_MINUTES`, `DISPATCH_ACTIVITY_ADVISORY_WINDOW_MINUTES`, `REFLEX_ADVISORY_WINDOW_MINUTES`, and `APPROVAL_OUTCOME_UNKNOWN_AFTER_MINUTES` are now fixed at their defaults (600 s, 3, 3, 6, 30 minutes, 30 minutes, 30 minutes, and 15 minutes). The three hint windows can no longer be turned off with `0`.

## Action

Remove the eight variables from `extraEnv`. If you had turned a hint off with `0`, agents see that hint again after the update.
