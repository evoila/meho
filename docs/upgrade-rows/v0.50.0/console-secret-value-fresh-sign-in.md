## Note
The web console shows a secret value only when the person signed in again in the last 5 minutes (the console's second sign-in at `/ui/auth/approval-sign-in`, with the console approval client `UI_KEYCLOAK_APPROVE_CLIENT_ID`, default `meho-web-approve`). This holds for the Vault read, a call with `reveal_secret` on the Operations page, and the new value page `/ui/secret-values/<id>`, which shows the value of an approved request for every operation. Without the fresh sign-in nothing runs and the console shows a link to sign in again. The route `POST /ui/vault/read/reveal` is gone: the Vault "Show value" link opens the value page. Each shown value, and each refused try, writes one `secret_value.web_console` audit row with `shown_in: "web_console"` and no value.

## Action
Check that the console approval client exists in Keycloak and its redirect URI `<BACKPLANE_URL>/ui/auth/approval-callback` is set, so people can sign in again before they see a value. No other action.
