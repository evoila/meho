## Note
A target can have a second, read-only login (`background_secret_ref`, a path in the credential store) that only the hourly topology refresh uses. Without it, nothing changes: the timer still skips a target whose login needs a person. The upgrade adds one empty column to `targets`.

## Action
Nothing to do. To keep the map of such a target fresh, create a read-only account in the vendor system, store its login inside the tenant's folder, let the check runner's Vault role read that path, and set `background_secret_ref` on the target. See https://github.com/evoila/meho/blob/main/docs/codebase/topology.md.
