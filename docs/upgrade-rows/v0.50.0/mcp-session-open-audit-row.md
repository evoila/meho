## Note
Every new MCP session writes one audit row, `mcp.session_open`, with the event class `security_event`. It holds the name the client tool gives for itself, marked as self-declared, so a filter on security events returns these rows too. If the row cannot be written, the session does not start.

## Action
If you read security events, expect one `mcp.session_open` row for each new MCP session.
