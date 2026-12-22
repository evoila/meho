## Note

`ALEMBIC_CONFIG`, `MIGRATION_DB_WAIT_SECONDS`, `DATABASE_POOL_TIMEOUT` (chart key `config.databasePoolTimeout`), and `SCHEDULER_AGENT_SECRET_ENV_PATTERN` are now fixed at their defaults (shipped `alembic.ini`, 300 s, 30 s, and `MEHO_AGENT_SECRET_{tenant_id}_{client_id}`).

## Action

Remove `config.databasePoolTimeout` from your Helm values file and remove those four variables from `extraEnv`.
