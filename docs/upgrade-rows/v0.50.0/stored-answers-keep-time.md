## Note
MEHO keeps the stored answer of a run and the copy of the answer on an approved request for 30 days (`OPERATION_RESULT_RETENTION_DAYS`). A daily clean-up then replaces the answer with a short stub that keeps the result state and says that the answer was removed. At the first run after the update, about one minute after the start, every such answer older than 30 days is replaced. The audit log is not changed.

## Action
To keep the answers longer, set `OPERATION_RESULT_RETENTION_DAYS` to a higher number of days before the update, or to `0` to keep them for ever. The log line `stored_answer_retention_done` gives the number of changed rows. The list of all keep times is at https://github.com/evoila/meho/blob/main/docs/architecture/keep-times.md
