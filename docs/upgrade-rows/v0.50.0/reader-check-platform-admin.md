## Note
A platform admin whose role group in a tenant is Readers can ask for a change in that tenant. Before, MEHO refused such a call with `insufficient_role` and the Reader sentence, and it refused the re-run of the person's own approved request after a failed run for the same reason. Now the call gets the answer that an Admin of the tenant gets, and the re-run runs. A Reader who is not a platform admin is refused as before. A machine login with the platform admin claim keeps its own role.

## Action
None. Check who is in the platform admin group: every member can ask for changes in every tenant.
