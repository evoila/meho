## Note
MEHO keeps the stored answer of a run and the copy of the answer on an approved request for 30 days (`OPERATION_RESULT_RETENTION_DAYS`). A daily clean-up then replaces the answer with a short stub that keeps the result state and says that the answer was removed. The first run after the update starts about one minute after MEHO starts and replaces the answers older than 30 days. A run starts no new batch after 15 minutes, so a very large store can need more than one daily run. The audit log is not changed.

## Action
To keep the answers longer, set `OPERATION_RESULT_RETENTION_DAYS` to a higher number of days before the update, or to `0` to keep them for ever. With the Helm chart, set the value `storedAnswers.retentionDays` (for example `--set storedAnswers.retentionDays=90`). The log line `stored_answer_retention_done` gives the number of changed rows. The list of all keep times is at https://github.com/evoila/meho/blob/main/docs/architecture/keep-times.md
