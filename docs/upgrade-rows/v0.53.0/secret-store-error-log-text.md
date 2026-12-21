## Note
The server log events `vault_login_failed`, `vault_request_failed`, `vault_capability_preflight_failed` and `targets_discover_connector_failed` hold no text of the error and no traceback. They keep the error class; the three Vault events also keep the store's HTTP status and request id. `vault_login_failed` no longer logs the login mount, and names why a login failed in a new field `store_reason` only when the reason is on MEHO's list of login reasons (for example `token is expired`). The field `store_text` is gone.

## Action
A log search or an alert that reads `store_text`, `login_mount` or `error` from these events reads `error_class`, `store_status` and `store_reason` instead. To see the store's own text, find the request id in the log of Vault or OpenBao.
