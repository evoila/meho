## Note
A hosted agent run that a `tenant_admin` starts by hand (for example with `meho agent run`) cannot read secrets from Vault. Vault reads the role from the person's own token, which says `tenant_admin`, while the run acts with the `operator` role. MEHO refuses the run's Vault login before it contacts Vault. A run that an `operator` starts, and a run through the scheduler, read secrets as before.

## Action
If a hosted agent needs secrets, start its runs with a login that has the `operator` role, or run it through the scheduler.
