## Note
When request counting is on (`REQUEST_USAGE_RETENTION_DAYS` is set), routine REST and MCP requests no longer write a `legacy_request` audit row: the request counting record holds them. The request counting record is written after the answer is sent; when that write fails, it is logged and dropped, so a routine request can leave no record. Changes and refusals still write their audit row before the answer. With request counting off, every request still writes its `legacy_request` row. `AUDIT_WRAPPER_ROWS_RETIRED` is gone. `KEEP_SEARCH_QUESTION_TEXT` replaces `OPERATION_SEARCH_STORE_QUERY_TEXT` and `DOCS_DEBUG_LOG_QUERY_TEXT`. MEHO no longer reads the three old variables; at start it writes a `removed_install_variable` warning for each one that is still set.

## Action
Read routine requests from the request counting records. Remove `AUDIT_WRAPPER_ROWS_RETIRED` from `extraEnv`. If you set one of the two search-text variables, rename it to `KEEP_SEARCH_QUESTION_TEXT`.
