## Note
`meho approvals approve <id>` for a request that runs a script now shows the script's SHA-256 and asks first. From a pipe it approves only when the matching SHA-256 is given. With several ids and with `--in-order`, approve does not approve a request that runs a script: approve it on its own, with its id. An id given twice is refused.

## Action
Change any script that approves such a request: pass the reviewed SHA-256 on standard input, or approve in a terminal or on the console.
