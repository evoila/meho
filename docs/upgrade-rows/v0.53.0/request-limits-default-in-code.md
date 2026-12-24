## Note
The three request limits now default in code to `600` dispatches per minute per principal (`DISPATCH_RATE_LIMIT_PER_MINUTE`), `16` concurrent operations per principal (`DISPATCH_MAX_CONCURRENT_OPS`), and `60` new MCP sessions per minute per tenant (`MCP_SESSION_START_LIMIT_PER_MINUTE`). Previously these defaulted to `0` in code and were set only by the Helm chart. All three counters run on Valkey and fail closed when Valkey is missing or unreachable: every dispatch fails with `connector_error` and every MCP `initialize` fails with an error. Leaving a Helm chart value empty (`""`) or unset uses the code default; `"0"` turns a limit off.

## Action
No action for a Helm chart install (the limits are unchanged, and Valkey is already wired). For a Docker Compose, bare-metal, or local run without Valkey, either connect Valkey or set `DISPATCH_RATE_LIMIT_PER_MINUTE=0`, `DISPATCH_MAX_CONCURRENT_OPS=0`, and `MCP_SESSION_START_LIMIT_PER_MINUTE=0`.
