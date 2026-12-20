## Note
Audit rows always name the login client (`client` block, approval requester/approver client fields, and `mcp.session_open`), and every audit read (REST, CLI, MCP, and web console) always shows `secret_read_as`. The switches `AUDIT_CLIENT_IDENTITY` and `AUDIT_SECRET_READ_AS` are gone.

## Action
Remove `AUDIT_CLIENT_IDENTITY` and `AUDIT_SECRET_READ_AS` from `extraEnv` if set. Audit rows become slightly larger because every row includes the `client` block; older rows without `client` continue to read cleanly.
