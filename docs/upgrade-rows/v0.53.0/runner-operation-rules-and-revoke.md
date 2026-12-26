## Note
A satellite runner no longer gets an operation that `approvals.operations` of the install's or the tenant's policy file names, because it waits for a person on every call. It leaves the runner's list at the next poll, a check of it at a site reads `unknown` with `op_requires_approval`, and a new list or check with it is refused (422). A new runner list with an operation whose own row needs approval is refused too. A revoked runner gets no queued command, read or write, also when its long-poll was open during the revoke.

## Action
Look for checks with a `runner_name` that read `unknown` with `op_requires_approval` after the upgrade. Take the operation out of `approvals.operations` if it may run with no person there, or delete the check.
