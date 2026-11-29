## Note
`meho sessions push` keeps the markers `[REDACTED:github_token]` and `[REDACTED:aws_access_key]` for the forms that the CLI of v0.48.0 hid, so an open session that the earlier CLI started goes on uploading with the new CLI. The other vendor access tokens (`glpat-...`, a chat or a payment token, a short `ghp_...`) get `[REDACTED:vendor_token]`. A line with such a token that the earlier CLI sent in clear makes the server answer 409 `session_conflict` for that session.

## Action
When a push answers 409 `session_conflict` after the upgrade, start a new session. The other sessions need nothing.
