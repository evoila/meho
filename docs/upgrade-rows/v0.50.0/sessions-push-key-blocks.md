## Note
`meho sessions push` hides a private key block as one marker, also when the lines of two or more keys are mixed, and keeps the text after the `END` line. An open session that the earlier CLI already sent with a private key block in it can get a conflict on its next push: the push answers 409 `session_conflict`.

## Action
When a push answers 409 `session_conflict` after the upgrade, start a new session. A session started with the new CLI needs nothing.
