## Note
At each start, MEHO replaces the field `secret_id` of `vault.auth.approle.generate_secret_id` and the field `secret` of `harbor.robot.create` with `[REDACTED:secret_value]` in stored run results and approval results. Every other field of those answers stays. The log line `stored_credential_values_cleared` gives the number of changed rows for each operation.

## Action
None. To check that no row holds a value, count the rows of those two operations whose field is not the placeholder; the count is 0 after the first start.
