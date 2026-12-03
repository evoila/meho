## Note
When MEHO cannot read a target's secret during a probe (`meho targets probe`, the `targets.probe` operation, the re-probe button and the "Test connection" card), the probe now answers that error and keeps the stored result for every connector, also for a connector that catches the error itself; before, such a connector stored "not reachable" although the system was never at fault. For such a connector the error message is a fixed text, with no text of the store's error. The "Test connection" card says that MEHO could not read the secret of the target.

## Action
None. A script that took a "not reachable" probe answer as a sign of a broken system sees an error instead when the secret store fails.
