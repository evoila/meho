## Note
A built-in operation that makes a new credential stores it and answers with the place, never the value: `harbor.robot.create` needs `vault_target`, `vault.auth.approle.generate_secret_id` needs `store.vault_kv`, and `vault.token.create` refuses every call and names `vault.token.create_and_store`; secret fields in the answer of such an operation are hidden, like in every other answer.

## Action
A script or agent prompt that calls `harbor.robot.create` sets `vault_target`, one that calls `vault.auth.approle.generate_secret_id` sets `store.vault_kv`, and one that calls `vault.token.create` calls `vault.token.create_and_store`; the machine that needs the credential reads it from that Vault place.
