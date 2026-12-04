## Note
A call with `reveal_secret: true` on the command line, REST or MCP no longer runs and makes no approval request, for a person's token, an agent login and a service login alike. It answers `status: "denied"` with one sentence and a link to the web console's Operations page, with the connector, the operation and the target filled in (`extras.reveal: "console_only"`, `extras.console_link`). A person opens the link and sees the value in the console. The link starts with `BACKPLANE_URL` when it is set. A call without `reveal_secret` answers as before. See https://github.com/evoila/meho/blob/main/docs/codebase/approvals.md.

## Action
Change scripts and clients that read secret values with `reveal_secret: true`: read the value in the web console instead. Set `BACKPLANE_URL` so the link is a full address. No schema action.
