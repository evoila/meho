## Note

MEHO now reads the fields of a login token by fixed names: `tenant_id`, `meho_tenants`, `tenant_role`, `principal_kind`, `preferred_username` (a service account starts with `service-account-`), `capabilities`, `scope`, `platform_admin` and `runner_id`. The variables `JWT_TENANT_CLAIM_NAME`, `JWT_TENANTS_CLAIM_NAME`, `JWT_TENANT_ROLE_CLAIM_NAME`, `JWT_PRINCIPAL_KIND_CLAIM_NAME`, `JWT_SERVICE_ACCOUNT_USERNAME_CLAIM`, `JWT_SERVICE_ACCOUNT_USERNAME_PREFIX`, `JWT_CAPABILITIES_CLAIM_NAME`, `JWT_SCOPES_CLAIM_NAME`, `JWT_PLATFORM_ADMIN_CLAIM_NAME` and `JWT_RUNNER_ID_CLAIM_NAME` are gone. `MCP_RESOURCE_URI` and the chart key `config.mcpResourceUri` are gone too: the audience of an MCP token is always `BACKPLANE_URL` + `/mcp`.

## Action

If you set one of these variables to another value, first change your login server so its tokens carry the fixed names (agent logins must carry `principal_kind`) and the audience `BACKPLANE_URL` + `/mcp`. Then remove the variables from `extraEnv` and `config.mcpResourceUri` from your Helm values file; the chart refuses to render while that key is there.
