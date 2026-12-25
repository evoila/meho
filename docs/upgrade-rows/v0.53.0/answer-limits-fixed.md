## Note

The seven limits of large answers (`JSONFLUX_SAMPLE_BYTE_BUDGET`, `RESULT_COMPLETE_RESPONSE_WIRE_MAX_BYTES`, `RESULT_HANDLE_MAX_SPILL_ROWS`, `RESULT_QUERY_MAX_OUTPUT_BYTES`, `RESULT_QUERY_MAX_OUTPUT_ROWS`, `RESULT_QUERY_RESPONSE_WIRE_MAX_BYTES`, and `RESULT_QUERY_TIMEOUT_SECONDS`) are now fixed at their defaults (4096 bytes, 262144 bytes, 10000 rows, 262144 bytes, 500 rows, 2097152 bytes, and 10 s).

## Action

Remove these variables from `extraEnv` if you set them.
