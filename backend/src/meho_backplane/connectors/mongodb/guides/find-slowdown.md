---
id: mongodb.server.find-slowdown
title: Find out why a MongoDB server is slow, full or behind
when_to_use: Operations are slow, connections run out, the disk fills up, or a replica set member is behind.
applies_to:
  - connector: mongodb
    versions: ">=7,<9"
operations:
  - mongodb.server_status
  - mongodb.current_ops
  - mongodb.replica_status
  - mongodb.databases
  - mongodb.db_stats
  - mongodb.collections
  - mongodb.collection_stats
  - mongodb.indexes
  - mongodb.count
---
Every operation here only reads. This connector cannot stop an operation,
build an index or read documents: report what a person must do.

## Steps

1. **Look at the server.** Call `mongodb.server_status`. When
   `connections.available` is near 0, new clients are refused. A small
   `uptime` means that the server restarted a short time ago.
2. **Look at what runs now.** Call `mongodb.current_ops` and sort by
   `secs_running`. `planSummary: COLLSCAN` means that the operation reads the
   whole collection. `waitingForLock: true` means that it waits for another
   one. `ns` is `database.collection`.
3. **Check the indexes.** For a `COLLSCAN`, call `mongodb.indexes` with
   `database` and `collection`, and `mongodb.count` for the size. A whole read
   of a small collection is normal.
4. **Check the replica set.** Call `mongodb.replica_status`. In
   `repl_set_status.members`, exactly one member has the state `PRIMARY`, the
   others `SECONDARY` or `ARBITER`, and `health` is 1. `lag_seconds` says how
   far a member is behind.
5. **Find what fills the disk.** Call `mongodb.databases`, then
   `mongodb.db_stats`, `mongodb.collections` and, for the big ones,
   `mongodb.collection_stats`. Compare `storageSize` with `totalIndexSize`.

## What goes wrong often

- A long list comes as a link to the stored result. Sort and filter all of it
  with `result_query`. The sample can miss the slow operation.
- A failed call means unknown. It does not mean that nothing is wrong.
- `lag_seconds: null` is not zero. It is null on the primary, on an arbiter,
  and on every member when there is no primary.
- `primary: null` in a replica set means that no write works now.
- `is_replica_set: false` is a single server: there is no copy of the data.
- Each call reads the member that the target names. Another member can show
  other operations and other numbers.
- An index with `expireAfterSeconds` deletes old documents by itself. Look
  for it when documents are missing.
- Deleted documents leave free room inside the files. `storageSize` does not
  shrink by itself, but MongoDB uses the room again.
- `mongodb.count` is an estimate. After a crash it can be wrong.
- `mongodb.collection_stats` does not work on a view: check `type` in
  `mongodb.collections` first.
