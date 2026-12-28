## Note
The MCP tool `call_operation` now only starts a call. A new MCP tool, `check_operation_run`, checks a call that runs in the background: it takes the `run_id` and, if you want to wait, `wait_seconds`. `call_operation` no longer takes these two inputs. It refuses them, runs nothing, and names the new tool. The default MCP tool list has 27 tools (23 without the docs add-on). The tool is also in the tool profiles `investigate` and `operate`. The REST API, the CLI and hosted agents did not change.

## Action
Start a new MCP session, so that the client reads the new tool list. If a gateway or a client has its own list of allowed MCP tools, add `check_operation_run`. A script that calls `call_operation` with `run_id` must call `check_operation_run` with only `run_id` and `wait_seconds`.
