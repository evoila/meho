## Note

The scheduler, the checks runner (and its watchdog), the event drain, and the topology refresh always run at fixed intervals (30 s, 10 s, 10 s, and 3600 s), knowledge upkeep runs weekly (604800 s), and `SCHEDULER_ENABLED`, `SCHEDULER_TICK_INTERVAL_SECONDS`, `SENSOR_RUNNER_ENABLED`, `SENSOR_RUNNER_TICK_INTERVAL_SECONDS`, `EVENT_DRAIN_ENABLED`, `EVENT_DRAIN_TICK_INTERVAL_SECONDS`, `TOPOLOGY_REFRESH_INTERVAL_SECONDS`, and `KNOWLEDGE_UPKEEP_INTERVAL_SECONDS` (Helm key `config.knowledgeUpkeepIntervalSeconds`) are gone.

## Action

Remove `config.knowledgeUpkeepIntervalSeconds` from your Helm values file and remove those eight variables from `extraEnv`.
