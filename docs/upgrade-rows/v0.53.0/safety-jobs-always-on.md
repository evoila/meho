## Note

Six safety jobs always run, at fixed times in the code: approval expiry (300 s), grant expiry (300 s), the alarm for a silent satellite runner (30 s), the alarm for an unreported remote write (60 s), and the two jobs that take back a stuck agent run or operation run (30 s, at most 50 runs each time, a run counts as stuck after 60 s). An install that turned one of them off gets it back. These 16 variables are gone: `APPROVAL_EXPIRY_ENABLED`, `APPROVAL_EXPIRY_TICK_INTERVAL_SECONDS`, `GRANT_EXPIRY_ENABLED`, `GRANT_EXPIRY_TICK_INTERVAL_SECONDS`, `GATEWAY_DEADMAN_ENABLED`, `GATEWAY_DEADMAN_TICK_INTERVAL_SECONDS`, `GATEWAY_UNREPORTED_MINT_ENABLED`, `GATEWAY_UNREPORTED_MINT_TICK_INTERVAL_SECONDS`, `AGENT_RUN_REAPER_ENABLED`, `AGENT_RUN_REAPER_TICK_INTERVAL_SECONDS`, `AGENT_RUN_REAPER_MAX_PER_TICK`, `AGENT_RUN_LEASE_TTL_SECONDS`, `OPERATION_RUN_REAPER_ENABLED`, `OPERATION_RUN_REAPER_TICK_INTERVAL_SECONDS`, `OPERATION_RUN_REAPER_MAX_PER_TICK`, `OPERATION_RUN_LEASE_TTL_SECONDS`.

## Action

Remove the 16 variables from `extraEnv`; while one is still set, MEHO writes a warning at start. Turn off an outside job that did the same work.
