---
id: mssql.database.back-up-and-restore
title: Back up a SQL Server database, and restore it safely
when_to_use: Start here for any SQL Server task, such as a backup before a change, a restore or a check of databases and replicas.
applies_to:
  - connector: mssql
    versions: "*"
operations:
  - mssql.instance.about
  - mssql.databases.list
  - mssql.databases.files
  - mssql.backup.history
  - mssql.ha.sync-health
  - mssql.backup.database
  - mssql.backup.restore
---
## Read

1. `mssql.instance.about` shows the version and whether the server is
   clustered (`is_clustered`) or has availability groups (`is_hadr_enabled`).
2. `mssql.databases.list`: `state_desc` must be `ONLINE`. Note `size_mb` and
   `recovery_model_desc`.
3. `mssql.backup.history` with `database`: `type` is `D` for full, `I` for
   differential and `L` for log. The list stops at `limit` (200 when you leave
   it out), newest first.

## Back up

1. **Choose a new file name** in `path`, with the date in it. A backup to an
   old path replaces every backup in that file. The path is seen from the SQL
   Server service, not from you or MEHO.
2. **Tell the owner of the backup plan.** This is a normal full backup, not a
   copy-only one. Later differential backups build on it, so the file must be
   kept.
3. Preview it with `preview_operation`, then call `mssql.backup.database`. It
   waits for approval.
4. **Check.** `mssql.backup.history` must show a new row of type `D`. Write
   down the path: the history does not show it.

## Restore

A restore throws away everything written since the backup, and MEHO cannot
undo it.

1. Make a fresh backup of the present state first, to a new path.
2. With availability groups, call `mssql.ha.sync-health`. A database in a
   group cannot be restored over. A person must take it out of the group.
3. Ask a person to stop the applications. The restore fails while anyone uses
   the database, and MEHO cannot close their connections.
4. Preview it, then call `mssql.backup.restore`. It waits for approval. Set
   `replace: true` only when a person agreed to overwrite this database.
5. `mssql.databases.list` must show `ONLINE`. Then test the application.

## Quirks

- Leaving out `replace` does not protect the database. SQL Server can still
  overwrite it when the backup came from a database of that name.
- With `replace: true`, log records that were not backed up are lost.
- A restore under a second name on the same server fails: the files keep
  their old paths (`mssql.databases.files`), and those are in use. Test a
  backup on another server.
- On an availability group, each replica has its own history. The backup may
  have run on another one.
- The times in the history are the local time of the server.
- After a timeout or a lost connection the result is unknown. Read the history
  and the state before you repeat the call.
