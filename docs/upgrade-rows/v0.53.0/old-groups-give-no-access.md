## Note

The login groups MEHO-SA-Operators and MEHO-Approvers give no access. A login whose role comes from one of them gets `401 retired_role_group`, and the message names the group. This holds for a person who is also in another role group without the `meho_tenants` list, for a platform admin, and for a machine login. A sub-group counts too when the token names it, with the `meho_tenants` list or with full group paths; a token with short group names only does not show the parent group. In a login with several tenants, only the tenant of the old group is lost. A policy file that names the kind `SA-Operators` or `Approvers` is refused at import; a stored policy stays as it is. A new realm and `meho admin keycloak bootstrap-clients` make no `approver` mapper; an existing realm keeps its groups and mappers.

## Action

Before you upgrade, open MEHO-SA-Operators and MEHO-Approvers in Keycloak, and the groups `MEHO-<tenant>-SA-Operators` and `MEHO-<tenant>-Approvers` of each more tenant. Move each member, also of their sub-groups, to the Readers, Operators or Admins group of the same tenant, and take them out of the old group. Take the two old names out of `JWT_ROLE_GROUPS` if you set it. In your policy files, write `Operators` for `SA-Operators` and `Readers` for `Approvers`.
