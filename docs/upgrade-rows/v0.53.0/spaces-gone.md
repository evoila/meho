## Note

Spaces (`SPACES_ENABLED`, off by default), the record of who owns which system in a tenant, is gone with its seven operations. MEHO deletes the seven operation rows at the first start. The tables `space`, `space_member` and `resource_assignment` stay in the database with their rows, and MEHO does not read them any more.

## Action

Remove `SPACES_ENABLED` from `extraEnv` if you set it, and delete each check that runs `spaces.drift`: it can only answer `unknown` now. To keep the records, export the three tables, for example with `pg_dump -t space -t space_member -t resource_assignment`.
