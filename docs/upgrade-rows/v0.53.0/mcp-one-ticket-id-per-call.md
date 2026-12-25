## Note
Over MCP, a `work_ref` argument that names another ticket id than the `Meho-Work-Ref` header of the request is refused (`work_ref_conflict`) in every tool that writes the ticket id; before, the argument won. A request with two `Meho-Work-Ref` headers with different ids gets HTTP 400 on every route.

## Action
If a client or gateway sends the `Meho-Work-Ref` header, send the same ticket id in `work_ref` (only `call_operation` and `meho_agents_run` inherit the header when `work_ref` is left out). A gateway must replace the header of the client, not add a second one.
