## Note
Database step `0215` checks every table with a foreign key to `tenant` (across all schemas on PostgreSQL) or a `tenant_id` / `*_tenant_id` column in the current schema to see whether the legacy first-site tenant (`rdc-internal`, created by step `0018`) holds any data: if it holds zero rows, the row is removed so fresh and unused installs do not carry it; if it holds one row or more, the tenant and all of its data are left untouched.

## Action
Run database migrations as usual during the upgrade while no writers are creating new rows for `rdc-internal`. Check the migration log for `0215 first-site tenant` to see whether the row was removed or kept.
