## Note
Before an approved call runs (in MEHO's own agent, after an approve in the console, the CLI or REST, and on a re-run), MEHO reads the role of the login that asked from Keycloak. A Reader, a login with no role in the tenant, or a role below the lowest role the operation needs gets a refusal and nothing runs; when Keycloak does not answer, nothing runs either. Such a request does not run again. An agent or service client with a fixed `tenant_role` claim needs a fixed `tenant_id` claim too.

## Action
None when the Keycloak admin client is set up (it needs to read users, groups and clients, which the shipped `meho-admin` client can). Without an admin client the role of the token counts, as before.
