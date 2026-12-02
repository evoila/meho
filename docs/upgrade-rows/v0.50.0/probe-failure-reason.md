## Note
A failed probe of a target (the re-probe button, `meho targets probe`, the `targets.probe` operation and the "Test connection" card) now stores why it failed in a new field `reason`: `address_refused`, `name_unresolved`, `connect_failed`, `auth_failed`, `tls_failed` or `other`, and `targets.probe` returns it. The stored error (`fingerprint.extras.error`) is now only the error's class name and the reason, never the text of the system. `tcp_unreachable` is now `connect_failed`. PostgreSQL, MSSQL and MongoDB no longer store a refused address, a name with no address or a credential MEHO could not read as `auth_failed`. A Kubernetes probe that cannot reach the API server now stores "not reachable" with a reason, where it answered HTTP 500 before. The Vault probe is unchanged: it checks MEHO's own Vault connection.

## Action
None for the upgrade. A script or agent that read `extras.error` or `tcp_unreachable` of a probe reads `reason` instead.
