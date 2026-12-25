## Note
The sign-in pages of the built-in Keycloak now have the look of the MEHO web console, in light and dark. Only the look changes: the texts, fields and steps stay the same. The upgrade restarts the built-in Keycloak once, and the bootstrap Job sets the login theme `meho` when the realm has no login theme. A login theme that an admin picked stays, and the log of the Job says so.

## Action
None. To use the MEHO look in place of a login theme you picked, open Realm settings, Themes in the Keycloak admin console and pick the login theme `meho`. With your own Keycloak, the look is optional: see https://evoila.github.io/meho/latest/install/keycloak-realm/#the-meho-sign-in-look.
