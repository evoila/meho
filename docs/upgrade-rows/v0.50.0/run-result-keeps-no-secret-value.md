## Note
The stored answer of a background run (`async: true`, or an approval run in the background) keeps no secret value, also for an operation that makes a new credential: each secret value is replaced by the fixed placeholder, and the other fields stay. The copy on the approval request is stored the same way. At each start, MEHO rewrites answers stored earlier to this form and keeps the rows.

## Action
A script that reads a new credential from a background run gets the placeholder. Call such an operation without `async: true` to get the new value in the answer.
