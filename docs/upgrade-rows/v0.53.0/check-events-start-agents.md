## Note

Check events (`check.sensor.changed`, `check.dashboard.changed`, `check.sensor.parked`) can always start a scheduled agent trigger that an admin set up for them; `CHECKS_AGENT_EVENTS` is gone.

## Action

Remove `CHECKS_AGENT_EVENTS` from `extraEnv` if you set it previously.
