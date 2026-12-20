# `secret.handoff.export` is human-only and imported `credential_mint` operations are blocked

- **What changed:**
  1. Agent logins and hosted agent runs can no longer call or replay `secret.handoff.export` (or any operation with caller-only secret fields). Calls are refused with `status: "denied"` and `reason_code: "agent_handoff_refused"`, and an audit row is written synchronously. People outside a hosted agent run can still use `secret.handoff.export` with approval.
  2. Generic/imported (`source_kind="ingested"`) operations classified as `credential_mint` are refused with `status: "denied"` and `reason_code: "ingested_credential_mint_refused"` before any call is sent to the target. Built-in typed `credential_mint` operations that store new credentials in Vault are unchanged.
- **Upgrade action:** None required for human operators or built-in typed connectors. If an agent workflow previously called `secret.handoff.export`, have a human operator perform the handoff instead.
