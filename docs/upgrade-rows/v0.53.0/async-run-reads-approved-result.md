## Note
When an MCP caller starts a governed call with `call_operation(..., async: true)` that waits for approval, polling `call_operation` with `run_id` now reads the live approval request instead of returning the stale initial `awaiting_approval` envelope with `extras.run_status: "succeeded"`. While waiting, `extras.run_status` is `"awaiting_approval"`; once a person approves and the operation runs, polling `run_id` returns the approved run's redacted result or `result_query` handle; rejected, expired, or withdrawn requests return `status: "denied"` with a plain-word message.

## Action
No setting or migration is required. Agents that previously worked around stale `run_id` answers after approval can now poll the original `run_id` directly to read the approved call's output.
