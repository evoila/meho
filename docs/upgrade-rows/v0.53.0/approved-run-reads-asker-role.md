## Note
When MEHO's own agent runs a call after its approval, MEHO first reads the role of the login that asked from Keycloak. A Reader, or a login with no role in the tenant, gets the Reader refusal and nothing runs; when Keycloak does not answer, nothing runs either.

## Action
None when the Keycloak admin client is set up (it needs to read users, groups and clients, which the shipped `meho-admin` client can). Without an admin client the role of the token counts, as before.
