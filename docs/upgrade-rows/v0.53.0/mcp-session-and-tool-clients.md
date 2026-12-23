## Note

MCP refuses a request after `initialize` without a valid `Mcp-Session-Id` header; Claude Code and Claude Desktop always sign in with `meho-mcp-code` and `meho-mcp-desktop`. `MCP_REQUIRE_SESSION_ID`, `MCP_CLIENT_PER_TOOL_KIND`, and the Helm chart key `config.mcpClientPerToolKind` are gone.

## Action

With your own Keycloak, run `meho admin keycloak bootstrap-clients` (or create the `meho-mcp-code` and `meho-mcp-desktop` clients) before the update. Remove `MCP_REQUIRE_SESSION_ID`, `MCP_CLIENT_PER_TOOL_KIND`, and `config.mcpClientPerToolKind` from your Helm values or environment configuration.
