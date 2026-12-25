## Note

New results are always written to the result cache. When the install has no result cache of its own, that is the broadcast store, as before. Results stored before the update stay readable until they expire. `RESULT_CACHE_WRITER_ENABLED` and the chart key `resultCache.writerEnabled` are gone, and Helm refuses a values file that still sets the key.

## Action

Remove `resultCache.writerEnabled` from your values file and `RESULT_CACHE_WRITER_ENABLED` from `extraEnv`. If you had `resultCache.enabled: true` with the writer off, check that MEHO can reach the result cache: new results go there after the update.
