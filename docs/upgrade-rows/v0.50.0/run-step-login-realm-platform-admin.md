## Note
With `CUSTOM_POLICY` on, a step of a multi-step operation that a person approved keeps its own approval by a platform admin when it writes to MEHO's own login realm, to `master`, to the target's admin realm or to a realm that MEHO fails to read, unless a platform admin approved the run. With the switch off, nothing changes. No schema migration.

## Action
With `CUSTOM_POLICY` on, make sure a platform admin approves such runs, or approves each such step in the console. No schema action.
