## Note
Only a person can change the tenant policies for the flight recorder, the mail recipients and the model prices: a service login with `tenant_admin` that calls `PATCH /api/v1/tenants/flight-recorder-policy`, `/mail-recipient-policy` or `/model-prices` now gets `403 human_principal_required`. It can still read them. An add-on login is also refused on `/mcp`: `403 addon_route_closed` when it is paired, `403 addon_login_not_paired` when it is not.

## Action
If a script changes one of these policies with a service login, run that `meho tenants` command signed in as a person. An add-on uses the REST routes that are open to it, not `/mcp`.
