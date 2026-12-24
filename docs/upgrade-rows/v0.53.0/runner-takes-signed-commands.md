## Note
A satellite runner that has `SATELLITE_WRITE_VERIFY_KEY` set asks MEHO for signed commands between two check rounds, runs each command at most once, and reports its result with the audit records of the change. A runner without this key works as before. MEHO does not send approved changes to a runner yet. One nullable column is added to the table `gateway_command`.

## Action
None. Keep the folder `/var/lib/meho/runner-spool` of each runner on a kept volume.
