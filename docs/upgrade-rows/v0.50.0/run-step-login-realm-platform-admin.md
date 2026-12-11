## Note
On every install, a step of a multi-step operation keeps its own approval when it is a Keycloak write to MEHO's own login realm, to `master`, to the target's admin realm or to a realm that MEHO fails to read. The approval of the run does not cover such a step, also when a platform admin approved the run: the step waits as its own request, and only a platform admin approves that request. No schema migration.

## Action
When a run reaches such a step, a platform admin approves the step's own request in the web console. No schema action.
