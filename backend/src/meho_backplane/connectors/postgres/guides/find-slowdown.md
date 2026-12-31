---
id: postgres.server.find-slowdown
title: Find out why a PostgreSQL server is slow, blocked or full
when_to_use: Queries hang or are slow, connections run out, the disk fills up, or a standby is behind.
applies_to:
  - connector: postgres
    versions: ">=15,<19"
operations:
  - postgres.activity
  - postgres.settings
  - postgres.query
  - postgres.databases
  - postgres.tables
  - postgres.indexes
  - postgres.replication
---
Every operation here only reads. This connector cannot end a session, run
VACUUM or drop an index: report what a person must do.

## Steps

1. **Look at the sessions.** Call `postgres.activity`. Look for
   `wait_event_type: Lock` (waits for another session), for
   `state: idle in transaction` with an old `xact_start` (holds its locks and
   stops the cleanup of dead rows), and for `state: active` with an old
   `query_start`.
2. **Find who blocks.** Call `postgres.query` with

   ```sql
   SELECT DISTINCT pid, pg_blocking_pids(pid) AS blocked_by
   FROM pg_locks WHERE NOT granted
   ```

   Follow `blocked_by` to a `pid` that waits for nobody, and find that `pid`
   in step 1.
3. **Count the connections.** Compare the sessions whose `backend_type` is
   `client backend` with `max_connections` from `postgres.settings`.
4. **Find what fills the disk.** Call `postgres.databases`, then
   `postgres.tables` and `postgres.indexes` with the `database`. High
   `dead_tuples` next to an old or empty `last_autovacuum` means the cleanup
   does not keep up: go back to step 1 and look for old transactions.
5. **Check the standby.** Call `postgres.replication` on the primary:
   `replay_lag` per standby, in seconds. On a standby, `in_recovery` is true
   and `wal_receiver` holds the state.

## What goes wrong often

- A long list comes as a link to the stored result. Sort and filter all of it
  with `result_query`. The sample can miss the session that blocks.
- A failed call means unknown. It does not mean that nothing is wrong.
- `postgres.activity` never shows the SQL text. With `complete: false` the
  login may not see every session: counts by state are then too low. The role
  `pg_read_all_stats` fixes that.
- Tables and indexes belong to one database. Without `database` you read the
  database `postgres`, which is often empty.
- `postgres.query` refuses a superuser login, `pg_stat_activity` and
  `pg_settings`. Use the operations above for those two.
- `truncated: true` means more rows exist. Narrow the query or raise
  `max_rows`.
- An index with `scans: 0` can still be needed: it may enforce a unique rule
  or serve queries on a standby, and the counters may be new.
- `replay_lag: null` is not zero. It can be null when nothing was written for
  a while: compare `replay_lsn` with `sent_lsn`.
- No standby in the list does not prove that none exists. It may have lost
  its connection.
