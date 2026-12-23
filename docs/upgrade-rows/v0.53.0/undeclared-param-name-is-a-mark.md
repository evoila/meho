## Note
When MEHO refuses the params of a call, the answer no longer repeats a key name that the operation's schema does not declare. It shows the fixed mark `<key>` in its place, for example `undeclared property: <key>` or `$.labels.<key>`. A declared name still shows, also a nested one. The hint still lists the declared params.

## Action
None. A script that read the refused key name from `validation_errors` compares the params it sent with the operation's schema now.
