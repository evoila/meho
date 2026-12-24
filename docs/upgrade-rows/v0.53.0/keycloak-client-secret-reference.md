## Note
`keycloak.client.create` and `keycloak.client.update` take the client secret as a reference: `client_secret_ref`, for example `vault:<path>#<field>`. MEHO reads the value under the identity of the caller in the approved call and sets it as the client's secret, so the value is not in the request, the approval card or the audit row. Such a call waits for a person on every call. A call with both `client_secret_ref` and `representation.secret` is refused. Both operations can now send a stored secret, so the call trace keeps no request or answer body of them, and an error answer of Keycloak shows its HTTP status and not Keycloak's text.

## Action
No action needed. A script that sends the secret in `representation.secret` still works; move it to `client_secret_ref`.
