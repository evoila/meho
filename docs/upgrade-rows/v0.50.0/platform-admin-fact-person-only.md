## Note
The platform admin fact counts for a person only. An agent login, a service login and a runner login have the rights of their own role in their own tenant, with or without the platform admin claim or the realm role named by `JWT_PLATFORM_ADMIN_ROLE_NAME`. Such a login gets 403 for an ingest of a built-in connector (an ingest with no `tenant_id`) and for a change to a shared docs collection. Without the Admin role it gets 403 `insufficient_role` on the settings export and on the list of platform admins. For an ingest job of another tenant it gets `ingest_job_not_found`.

## Action
Nothing to do when no agent, service or runner login holds the platform admin claim or the realm role.
