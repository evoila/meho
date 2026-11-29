## Note
`loki.get` checks the path up to the first `?` or `#`, and decodes each part of the path once. It refuses the call before any request goes to Loki when a decoded part is `.` or `..`, holds a slash, or names `push` or a name that starts with `delete` (in any case). A dot inside a part, such as `app.v1`, works. A Loki read follows no redirect. When Loki, or a proxy in front of it, answers a read with a redirect, the call ends with an error.

## Action
If a script calls `loki.get` with `.`, `..` or an encoded slash in the path, give it the plain path under `/loki/api/v1` instead. If a proxy in front of Loki answers reads with a redirect, set the target's address to the final Loki address. No schema action.
