## Note

`COMPOSITE_MAX_DEPTH`, `DISPATCH_CONCURRENCY_SLOT_TTL_SECONDS`, `HTTP_MAX_REQUEST_BODY_BYTES`, `MEHO_CONNECTOR_MAX_RESPONSE_BYTES`, `RESULT_HANDLE_MAX_RECORD_BYTES`, `RESULT_QUERY_EXECUTOR_WORKERS`, `RESULT_REDUCTION_MAX_DECODED_BYTES`, `RESULT_REDUCTION_MAX_DEPTH`, and `RESULT_REDUCTION_MAX_NODES` are now fixed at their defaults (8 levels, 3600 s, 32 MiB, 100 MiB, 16 MiB, 4 threads, 64 MiB, 64 levels, and 2000000 values).

## Action

Remove the nine variables from `extraEnv`. If you had set one above its default, work that needed the higher value is refused after the update.
