## Note

`KEYCLOAK_JWKS_CACHE_TTL_SECONDS` (`config.keycloakJwksCacheTtlSeconds`), `KEYCLOAK_JWT_LEEWAY_SECONDS` (`config.keycloakJwtLeewaySeconds`), `FEED_STREAM_MAX_SECONDS`, `VAULT_TIMEOUT_SECONDS` (`config.vaultTimeoutSeconds`), `CORPUS_TIMEOUT_SECONDS`, `CORPUS_ANSWER_TIMEOUT_SECONDS`, `AGENT_APPROVAL_WAIT_TIMEOUT_SECONDS`, `AGENT_BUDGET_DEGRADE_THRESHOLD`, `AGENT_INVOKE_MAX_DEPTH`, `AGENT_MAX_OUTPUT_TOKENS` (`agent.maxOutputTokens`), and `AGENT_SYNC_TIMEOUT_SECONDS` are now fixed at their defaults (300 s, 30 s, 3600 s, 10 s, 10 s, 60 s, 1800 s, 0.8, 4, 4096, and 30 s).

## Action

Remove `config.keycloakJwksCacheTtlSeconds`, `config.keycloakJwtLeewaySeconds`, `config.vaultTimeoutSeconds` and `agent.maxOutputTokens` from your Helm values file; the chart refuses to render while one is there. Remove the eleven variables from `extraEnv`. A proxy in front of the docs add-on needs a read timeout above 60 seconds.
