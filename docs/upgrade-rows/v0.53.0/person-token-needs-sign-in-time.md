## Note
A token that names a client (`azp` or `client_id`) and has no `principal_kind` claim counts as a person only when it has the sign-in time (`auth_time`, a positive whole number). A session id (`sid` or `session_state`) alone no longer makes it a person; such a token now counts as a service login, so person-only pages and tools refuse it. Keycloak puts `auth_time` in every token of a person through its `basic` client scope.

## Action
None with the shipped Keycloak realm. With another sign-in system, or a realm whose person sign-in clients lack the `basic` scope, make sure a person's access token has `auth_time`.
