## Note
`meho sessions push` hides more secret shapes than the CLI of v0.48.0. A line that the earlier CLI hid keeps its bytes with the new CLI, so an open session goes on uploading. A line that the earlier CLI sent in clear and that the new CLI hides shows a conflict for that open session: the next push answers 409 `session_conflict`.

## Action
When a push answers 409 `session_conflict` after the upgrade, start a new session. The other sessions need nothing.
