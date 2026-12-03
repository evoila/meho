## Note
A failed probe of a target (the re-probe button, `meho targets probe`, the `targets.probe` operation and the "Test connection" card) now stores why it failed in a new field `reason`: `address_refused`, `name_unresolved`, `connect_failed`, `auth_failed`, `access_denied`, `tls_failed` or `other`. The card shows a fixed text for each reason. The stored error (`fingerprint.extras.error`) is now only the error's class name and the reason, never the text of the system. `tcp_unreachable` is now `connect_failed`. PostgreSQL, MSSQL and MongoDB no longer store a refused address, a name with no address or a credential MEHO could not read as `auth_failed`. A Kubernetes probe that cannot reach the API server, or whose vSphere Supervisor login fails, now stores "not reachable" with a reason, where it answered HTTP 500 before. The Vault probe is unchanged: it checks MEHO's own Vault connection.

The answer of the `targets.probe` operation and its text for the agent do not change unless you turn on the new switch `TARGETS_PROBE_REASON` (off by default). With it on, the answer holds `reason`.

The published target record schema (`docs/schemas/target-record-v1.schema.json`) has two new optional `fingerprint` fields, `reason` and `refusal`. It keeps version 1: a record without them is valid as before.

## Action
A toolkit repo that keeps its own copy of the target record schema needs the new copy before it checks a record that holds `reason` or `refusal`. A script that read `extras.error` or `tcp_unreachable` of a stored probe result reads `reason` instead.
