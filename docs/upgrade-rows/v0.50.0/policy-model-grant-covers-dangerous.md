## Note
A standing grant and a run approval now cover a call by its risk level only: up to `dangerous`, never `destructive`. They can cover a `dangerous` operation that reads, writes or makes a credential, or that takes an address from the caller. A Keycloak write in MEHO's own login realm stays the one exception: no grant and no run approval covers it, and only a platform admin approves it. MEHO refuses to make a grant only when the risk level in force is `destructive`, when the person who makes it does not have the role the operation needs, or when the target name has a wildcard.

## Action
When you make a grant again, give it only the operations the automation needs.
