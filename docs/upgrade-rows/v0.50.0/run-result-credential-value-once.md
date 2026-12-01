## Note
A background run of an operation that reads, makes, writes or uses a credential stores its answer without the values. The full answer waits, encrypted with `APPROVAL_HANDOFF_ENCRYPTION_KEY`, in the new table `operation_run_secret_result` (migration 0201). The person who started the run gets it once, in the first read of the run, within `APPROVAL_REVEAL_FETCH_WINDOW_SECONDS` after the run ended; every later read shows the answer with the mark `secret_value_withheld`. Once per server start, MEHO also clears the answer values of finished runs of these operations that were stored earlier, and keeps the rows.

## Action
Set `APPROVAL_HANDOFF_ENCRYPTION_KEY` as in the approvals guide: without it, MEHO keeps no value of such an answer. Read the answer of such a run at once; a script that reads the same run twice gets the value only the first time.
