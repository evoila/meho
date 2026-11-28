## Note
`loki.get` refuses a path with a part that is `.` or `..`, also when the dots are percent-encoded (`%2e`). It refuses the call before any request goes to Loki. A dot inside a part, such as `app.v1`, works as before.

## Action
If a script calls `loki.get` with `.` or `..` in the path, give it the plain path under `/loki/api/v1` instead. No schema action.
