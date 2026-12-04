## Note
MEHO's Vault client follows no redirect: not for a login, a read or a write, not on the same host, and not for the unwrap of the satellite runner. A Vault answer with a 3xx ends the call with the sentence "The secret store answered with a redirect. MEHO does not follow a redirect.", and the server log event `vault_redirect_not_followed` names the status and the host of the redirect. This also holds for a proxy in front of Vault that answers with a redirect, for example from http to https. A Vault cluster whose standby node cannot forward a request to the active node answers with such a redirect, so a call to that standby fails.

## Action
None for most installs. If the log shows `vault_redirect_not_followed`, set the Vault address to the final address of Vault: `VAULT_ADDR` for the backplane, `MEHO_RUNNER_VAULT_ADDR` for the satellite runner. For a proxy that redirects from http to https, use the https address. For a standby node, use the active node.
