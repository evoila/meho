## Note
Free-form `postgres.query` now refuses credential-bearing system catalogs and views (`pg_authid`, `pg_shadow`, `pg_user_mapping`, foreign server/table/wrapper option views, subscription and setting catalogs), `SHOW ALL` and `SHOW` of connection or command settings, and `table_to_xml`/`schema_to_xml`/`database_to_xml`/`xpath_table`/`get_raw_page`/`pg_get_wal_block_info`. The curated `postgres.settings` op hides `primary_conninfo` and server command settings when they carry credentials or shell text.

## Action
No setting change is required. Use the curated `postgres.settings`, `postgres.connections`, and `postgres.activity` operations instead of querying `pg_settings` or `pg_stat_activity` through free-form `postgres.query`.
