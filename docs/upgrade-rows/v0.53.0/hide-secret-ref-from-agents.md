## Note
Agent callers (agent tokens and hosted agent runs) no longer see a target's credential store path (`secret_ref`) in REST target responses (`GET /api/v1/targets`, `GET /api/v1/targets/{name}`, `PATCH /api/v1/targets/{name}`), resolver near-miss/ambiguity errors, target probe secret errors, or operation dispatch secret/auth errors (`target_secret_not_found`, `connector_vault_forbidden`, `vault_write_identity_forbidden`, `vault_credentials_read_error`, `connector_auth_failed`). `secret_ref_derived` stays present (`true` or `false`). People still see `secret_ref` as before.

## Action
No setting is needed; this behavior is always on. Update any agent automation that parsed `secret_ref` from target responses or secret-store error extras to ask an operator to check or restage the target's credential instead.
