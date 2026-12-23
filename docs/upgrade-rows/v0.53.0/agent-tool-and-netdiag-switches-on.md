## Note
Three switches are gone and their behaviour is now always on: `AGENT_OPERATION_TOOLS_FROM_MCP` (hosted agent runs always get `list_operation_groups`, `search_operations`, and `call_operation` built from the MCP tools, including exact-op mode, `preview_hash`, and `idempotency_key`), `AGENT_READS_CUSTOM_DESCRIPTION` (agents always read an admin's non-empty `custom_description` in search hits, exact-op contracts, and keyword search), and `MEHO_NETDIAG_TIMEOUT_HINT` (timed-out network probes always include a no-route `hint`).

## Action
Remove `AGENT_OPERATION_TOOLS_FROM_MCP`, `AGENT_READS_CUSTOM_DESCRIPTION`, and `MEHO_NETDIAG_TIMEOUT_HINT` from `extraEnv`.
