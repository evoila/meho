## Note

Checks bound to a remote runner now always count like central checks (dashboards, alarms, check lists, and retention), and `RUNNER_CHECKS_ENABLED` is gone.

## Action

Remove `RUNNER_CHECKS_ENABLED` from `extraEnv` and check your dashboards, since runner checks now show there automatically.
