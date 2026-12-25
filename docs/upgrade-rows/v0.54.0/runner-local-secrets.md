## Note
A satellite runner can read the passwords of its site from a folder at that site. The target's `secret_ref` is `local:<name>`, and the runner reads the file `<name>` from the folder that `MEHO_RUNNER_LOCAL_SECRETS_DIR` names. The central MEHO stores only the name. A runner without this setting works as before.

## Action
Nothing, unless a check at a site needs a password. Then upgrade the central MEHO first and the runner after it, put the password file at the site, and set `MEHO_RUNNER_LOCAL_SECRETS_DIR` on the runner. The steps are at https://evoila.github.io/meho/latest/guides/satellite-gateway/#passwords-kept-at-the-site.
