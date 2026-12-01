## Note
The Vault login mount of a Vault target (`extras.vault_mount`) and the install setting `VAULT_OIDC_MOUNT_PATH` must be a plain mount path such as `jwt` or `team-a/jwt`: no empty, `.` or `..` part, and no `?`, `#`, `%`, backslash or control character. A create or update of a target with another value is refused, and MEHO does not start with another install value. A Vault target stored with text that is not a plain mount path cannot log in to Vault until its mount is corrected. A Vault target stored with a value that is not text logs in with the install mount, and MEHO refuses every change of that target that does not correct its mount. See https://github.com/evoila/meho/blob/main/docs/codebase/connectors-vault.md.

## Action
Before the upgrade, check `VAULT_OIDC_MOUNT_PATH` and the `vault_mount` of each Vault target. Change a value that is not a plain mount path to the mount name that Vault shows for the login method.
