## Note
The command `meho secret read` is gone, also with `--approval`. The command line has no command that prints a secret value. Every form of the old command, also with flags, ends with the usage error `unknown command` and exit code 1, and prints nothing on stdout. `meho secret move` stays. A secret value is shown only on a value page of the web console. See https://github.com/evoila/meho/blob/main/docs/codebase/redaction.md.

## Action
Open the web console to see a value. Change every script that calls `meho secret read`: a script that needs a secret uses an operation that takes the secret by its place in Vault, so the script never holds the value. No schema action.
