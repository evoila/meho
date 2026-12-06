## Note
The stored result of a failed check run names the error by its error code and its error class, for example `connector_timeout: ConnectTimeout`, and holds no error text. This holds for a central check, for a check on a remote runner, and for an error in the rule step. A code or a class name with more than 64 characters, or with characters other than ASCII letters, digits and `_`, shows as `error`. See https://github.com/evoila/meho/blob/main/docs/codebase/sensor.md.

## Action
None. To see the full error of a failed check, run its operation by hand: `meho operation call <connector_id> <op_id> --target <name>`.
