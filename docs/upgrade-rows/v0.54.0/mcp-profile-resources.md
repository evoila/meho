## Note
An MCP session with a tool profile (`?profile=<name>`) now gets only the MCP resources that match the tools of its profile. The docs resources are in no profile. The announcement feed of the tenant is only in a profile that starts from `operate`. A session without a profile works as before.

## Action
Nothing, unless a client with a profile reads `meho://docs/...` or the announcement feed. Connect that client without the profile, or with a profile that starts from `operate` for the feed.
