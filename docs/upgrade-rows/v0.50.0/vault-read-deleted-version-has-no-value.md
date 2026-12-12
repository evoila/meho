## Note
A read of a deleted Vault KV version (`vault.kv.read`) answers with `data: null` and the version number. Before, both fields were shown as `[REDACTED:secret_value]`, as if they held a secret value. MEHO keeps this answer only in its exact shape: `data: null`, a `version` that is a whole number or null, and no other field. In every answer of `vault.kv.read`, `version` is shown only when it is a whole number or null; an answer with any other `version` is hidden whole, so each of its fields is `[REDACTED:secret_value]`. The value page of the web console (`/ui/secret-values/<id>`) shows no field for such an approved read and says that the request has no hidden value; its `secret_value.web_console` audit row says `failed` / `no_value`, the same as for a secret with no field.

## Action
No action for the install. An agent or a script that reads `data` in the answer of `vault.kv.read` must accept `null`: it means that the version was deleted.
