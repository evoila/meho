## Note
Agent logins and hosted agent runs can no longer call or replay `secret.handoff.export` (or any operation with caller-only secret fields); MEHO refuses those calls synchronously with `agent_handoff_refused`. Imported (`ingested`) operations classified as `credential_mint` are also refused before any call is sent (`ingested_credential_mint_refused`), while built-in typed `credential_mint` operations that store credentials in Vault are unchanged.

## Action
None required for human operators or built-in typed connectors. If an agent workflow previously called `secret.handoff.export`, have a human operator perform the handoff instead.
