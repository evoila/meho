## Note
`proxmox.api.get`, `tempo.get` and `prometheus.get` follow no redirect. When the target answers one of them with a redirect (`301`, `302`, `303`, `307` or `308`), MEHO sends no second request and reads no body of that answer. The call ends with `connector_error`, with the text "Redirect response <code> from <host> to <host>, not followed." Both are host names only. A relative `Location` names the target's own host. Every other operation keeps its redirect rule.

## Action
If a reverse proxy in front of a Proxmox, Tempo or Prometheus target answers these calls with a redirect, set the target's address (host, port and, for Prometheus, `path_prefix`) to the address the proxy sends you to. No schema action.
