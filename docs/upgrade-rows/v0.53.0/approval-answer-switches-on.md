## Note

The four approval-answer switches `APPROVAL_RETRY_OWN_AUDIT_ROW`, `APPROVAL_SAME_CALL_REUSE`, `MCP_APPROVAL_EXIT_CODE`, and `MCP_OWN_REQUEST_STATUS` are retired and always on. Retries with the same `idempotency_key` always write their own `approval.reuse` audit row; identical waiting calls by the same login always reuse the waiting request; MCP approval summaries (`meho_approvals_list` and `meho_approvals_get`) always include `resume_outcome.exit_code`; and `call_operation` on MCP always accepts `approval_request_id` to inspect the caller's own approval request.

## Action

Remove `APPROVAL_RETRY_OWN_AUDIT_ROW`, `APPROVAL_SAME_CALL_REUSE`, `MCP_APPROVAL_EXIT_CODE`, and `MCP_OWN_REQUEST_STATUS` from `extraEnv` or environment configuration; they are ignored.
