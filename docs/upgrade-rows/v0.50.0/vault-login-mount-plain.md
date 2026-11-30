## Note
The Vault login mount of a Vault target (`extras.vault_mount`) and the install setting `VAULT_OIDC_MOUNT_PATH` must be a plain mount path such as `jwt` or `team-a/jwt`: no empty, `.` or `..` part, and no `?`, `#`, `%`, backslash or control character. A create or update of a target with another value is refused, MEHO does not start with another install value, and a Vault target stored with another value cannot log in to Vault until its mount is corrected. See https://github.com/evoila/meho/blob/main/docs/codebase/connectors-vault.md.

## Action
Before the upgrade, check `VAULT_OIDC_MOUNT_PATH` and the `vault_mount` of each Vault target. Change a value that is not a plain mount path to the mount name that Vault shows for the login method.
