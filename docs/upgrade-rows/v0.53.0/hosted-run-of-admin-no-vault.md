## Note
A hosted agent run that a person with Admin rights starts by hand (for example with `meho agent run`) cannot read secrets from Vault. This covers a `tenant_admin` of the current tenant, a person who is `tenant_admin` in any other tenant of the same login, and a platform admin. Vault reads the rights from the person's own token, while the run acts with the `operator` role. MEHO refuses the run's Vault login before it contacts Vault. A run that a person with no Admin rights starts, and a run through the scheduler, read secrets as before.

## Action
If a hosted agent needs secrets, start its runs with a login that has no Admin rights in any tenant, or run it through the scheduler.
