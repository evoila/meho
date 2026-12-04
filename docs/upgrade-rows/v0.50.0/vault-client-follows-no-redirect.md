## Note
MEHO's Vault client follows no redirect, for a login, a read and a write, also on the same host, and the unwrap of the satellite runner follows none either. A Vault answer with a 3xx ends the call with the sentence "The secret store answered with a redirect. MEHO does not follow a redirect.", and the server log event `vault_redirect_not_followed` names the status and the host of the redirect. A Vault cluster whose standby node cannot forward a request to the active node (forwarding between the nodes is broken) answers with such a redirect, so a call to that standby fails.

## Action
None for most installs. If the log shows `vault_redirect_not_followed` with the host of your active Vault node, point `VAULT_ADDR` at the active node.
