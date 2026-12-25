# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hand-coded Keycloak Admin REST path templates — the reconcile-lane surface.

Every request path the keycloak connector dispatches is declared here as
a module-level ``_*_PATH`` template constant, and every handler builds
its concrete path from one of these templates via :func:`fill_path` —
never from an inline f-string. Placeholder names are byte-for-byte the
pinned spec's own path-parameter names (``{realm}``, ``{client-uuid}``,
``{user-id}``, ``{role-name}`` — ``docs/keycloak-26.3/`` on the
operator's spec shelf), so the spec-reconcile lane
(:mod:`tests.test_connectors_keycloak_spec_reconcile`, #2988) can
introspect these live constants and assert each declared
``METHOD:/path`` is served by the pinned spec verbatim — the #2944
introspect-live-constants pattern (never a hardcoded mirror that can
drift). Before #2988 the paths lived as inline f-strings across four
modules; hoisting them here is what makes the lane's enumeration
introspectable.

Three constants are dispatched but deliberately **outside** the pinned
Admin REST spec's scope (the spec's only top-level path family is
``/admin/realms``); the lane pins them as evidenced exclusions rather
than reconciling them:

* :data:`_TOKEN_PATH` — the OIDC token endpoint the admin-token mint
  POSTs. Specified by OAuth 2.0 (RFC 6749 §3.2) / OIDC discovery
  (``/realms/{realm}/.well-known/openid-configuration``), not by the
  Admin REST OpenAPI document. ``keycloak.user.check_login`` POSTs it too.
* :data:`_LOGOUT_PATH` — the OIDC logout endpoint ``keycloak.user.check_login``
  POSTs with the refresh token to end the session its login test opened.
  Specified by OIDC, not by the Admin REST OpenAPI document.
* :data:`_SERVERINFO_PATH` — the admin console's server-info endpoint
  (best-effort version read in
  :meth:`~meho_backplane.connectors.keycloak.connector.KeycloakConnector._server_version`).
  Stable in practice but not modeled by the published Admin REST
  OpenAPI document.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from meho_backplane.flight_recorder.capture import FilledPath

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "_ADMIN_EVENTS_PATH",
    "_AUTH_CONFIG_PATH",
    "_AUTH_EXECUTION_CONFIG_PATH",
    "_AUTH_EXECUTION_RAISE_PRIORITY_PATH",
    "_AUTH_FLOWS_PATH",
    "_AUTH_FLOW_ADD_STEP_PATH",
    "_AUTH_FLOW_ADD_SUBFLOW_PATH",
    "_AUTH_FLOW_COPY_PATH",
    "_AUTH_FLOW_EXECUTIONS_PATH",
    "_CLIENT_ROLE_PATH",
    "_CLIENT_ROLE_USERS_PATH",
    "_CLIENT_SCOPE_PATH",
    "_CLIENT_SCOPE_PROTOCOL_MAPPERS_PATH",
    "_CLIENT_SCOPE_PROTOCOL_MAPPER_PATH",
    "_EVENTS_CONFIG_PATH",
    "_EVENTS_PATH",
    "_GROUP_REALM_COMPOSITE_PATH",
    "_GROUP_ROLE_MAPPINGS_PATH",
    "_IDENTITY_PROVIDERS_PATH",
    "_REQUIRED_ACTIONS_PATH",
    "_ROLE_BY_ID_COMPOSITES_PATH",
    "_UNREGISTERED_REQUIRED_ACTIONS_PATH",
    "_USER_BRUTE_FORCE_PATH",
    "_USER_CREDENTIALS_PATH",
    "_USER_CREDENTIAL_PATH",
    "_USER_REALM_COMPOSITE_PATH",
    "_USER_ROLE_MAPPINGS_CLIENT_PATH",
    "_USER_SESSIONS_PATH",
    "fill_path",
    "quote_segment",
]

# -- templates reconciled against the pinned Admin REST spec ----------------

_ADMIN_REALMS_PATH = "/admin/realms"
_ADMIN_REALM_PATH = "/admin/realms/{realm}"
_CLIENTS_PATH = "/admin/realms/{realm}/clients"
_CLIENT_PATH = "/admin/realms/{realm}/clients/{client-uuid}"
_CLIENT_SECRET_PATH = "/admin/realms/{realm}/clients/{client-uuid}/client-secret"
_CLIENT_PROTOCOL_MAPPERS_PATH = (
    "/admin/realms/{realm}/clients/{client-uuid}/protocol-mappers/models"
)
_CLIENT_SCOPES_PATH = "/admin/realms/{realm}/client-scopes"
_CLIENT_SCOPE_PATH = "/admin/realms/{realm}/client-scopes/{client-scope-id}"
_CLIENT_SCOPE_PROTOCOL_MAPPERS_PATH = (
    "/admin/realms/{realm}/client-scopes/{client-scope-id}/protocol-mappers/models"
)
_CLIENT_SCOPE_PROTOCOL_MAPPER_PATH = (
    "/admin/realms/{realm}/client-scopes/{client-scope-id}/protocol-mappers/models/{id}"
)
_USERS_PATH = "/admin/realms/{realm}/users"
_USER_PATH = "/admin/realms/{realm}/users/{user-id}"
_USER_ROLE_MAPPINGS_PATH = "/admin/realms/{realm}/users/{user-id}/role-mappings"
_USER_ROLE_MAPPINGS_REALM_PATH = "/admin/realms/{realm}/users/{user-id}/role-mappings/realm"
_USER_RESET_PASSWORD_PATH = "/admin/realms/{realm}/users/{user-id}/reset-password"
_USER_LOGOUT_PATH = "/admin/realms/{realm}/users/{user-id}/logout"
_USER_SESSIONS_PATH = "/admin/realms/{realm}/users/{user-id}/sessions"
_USER_CREDENTIALS_PATH = "/admin/realms/{realm}/users/{user-id}/credentials"
_USER_BRUTE_FORCE_PATH = "/admin/realms/{realm}/attack-detection/brute-force/users/{user-id}"
# Client role writes: a user's role mappings on one client (the spec names the
# client placeholder ``{client-id}`` here, though it holds the client UUID), and
# the role of one client.
_USER_ROLE_MAPPINGS_CLIENT_PATH = (
    "/admin/realms/{realm}/users/{user-id}/role-mappings/clients/{client-id}"
)
_CLIENT_ROLE_PATH = "/admin/realms/{realm}/clients/{client-uuid}/roles/{role-name}"
# The users who hold one client role directly (the client role remove card).
_CLIENT_ROLE_USERS_PATH = "/admin/realms/{realm}/clients/{client-uuid}/roles/{role-name}/users"
# One stored credential of a user.
_USER_CREDENTIAL_PATH = "/admin/realms/{realm}/users/{user-id}/credentials/{credentialId}"
_ROLES_PATH = "/admin/realms/{realm}/roles"
_ROLE_PATH = "/admin/realms/{realm}/roles/{role-name}"
# The roles one role is made of (its direct parts), by the role's id.
_ROLE_BY_ID_COMPOSITES_PATH = "/admin/realms/{realm}/roles-by-id/{role-id}/composites"
_ROLE_USERS_PATH = "/admin/realms/{realm}/roles/{role-name}/users"
_GROUPS_PATH = "/admin/realms/{realm}/groups"
_GROUP_PATH = "/admin/realms/{realm}/groups/{group-id}"
_GROUP_CHILDREN_PATH = "/admin/realms/{realm}/groups/{group-id}/children"
_GROUP_MEMBERS_PATH = "/admin/realms/{realm}/groups/{group-id}/members"
# The roles a group gives directly (the group member add approval card).
_GROUP_ROLE_MAPPINGS_PATH = "/admin/realms/{realm}/groups/{group-id}/role-mappings"
# Every realm role a group gives: its own, its parent groups' and the parts of composites.
_GROUP_REALM_COMPOSITE_PATH = (
    "/admin/realms/{realm}/groups/{group-id}/role-mappings/realm/composite"
)
_USER_GROUPS_PATH = "/admin/realms/{realm}/users/{user-id}/groups"
# Every realm role a user has: direct, from groups and the parts of composites.
_USER_REALM_COMPOSITE_PATH = "/admin/realms/{realm}/users/{user-id}/role-mappings/realm/composite"
# NB: the user-group membership sub-resource uses the camelCase ``{groupId}``
# path-parameter name (a Keycloak spec quirk — the groups resource itself uses
# the hyphenated ``{group-id}``); the placeholder is byte-for-byte the pinned
# spec's own name so the #2988 reconcile lane resolves it.
_USER_GROUP_PATH = "/admin/realms/{realm}/users/{user-id}/groups/{groupId}"
# Realm delete preview (#3886): how many users and groups go with the realm.
_USERS_COUNT_PATH = "/admin/realms/{realm}/users/count"
_GROUPS_COUNT_PATH = "/admin/realms/{realm}/groups/count"
# Login flows: the approval sign-in flow op and the identity provider list.
_AUTH_FLOWS_PATH = "/admin/realms/{realm}/authentication/flows"
_AUTH_FLOW_EXECUTIONS_PATH = "/admin/realms/{realm}/authentication/flows/{flowAlias}/executions"
_AUTH_FLOW_ADD_STEP_PATH = (
    "/admin/realms/{realm}/authentication/flows/{flowAlias}/executions/execution"
)
_AUTH_FLOW_ADD_SUBFLOW_PATH = (
    "/admin/realms/{realm}/authentication/flows/{flowAlias}/executions/flow"
)
_AUTH_CONFIG_PATH = "/admin/realms/{realm}/authentication/config/{id}"
# The passkey step op: copy a flow, give a step its config, move a step up.
_AUTH_FLOW_COPY_PATH = "/admin/realms/{realm}/authentication/flows/{flowAlias}/copy"
_AUTH_EXECUTION_CONFIG_PATH = "/admin/realms/{realm}/authentication/executions/{executionId}/config"
_AUTH_EXECUTION_RAISE_PRIORITY_PATH = (
    "/admin/realms/{realm}/authentication/executions/{executionId}/raise-priority"
)
_IDENTITY_PROVIDERS_PATH = "/admin/realms/{realm}/identity-provider/instances"
# Safe reads of the login setup: required actions and the event settings.
_REQUIRED_ACTIONS_PATH = "/admin/realms/{realm}/authentication/required-actions"
_UNREGISTERED_REQUIRED_ACTIONS_PATH = (
    "/admin/realms/{realm}/authentication/unregistered-required-actions"
)
_EVENTS_CONFIG_PATH = "/admin/realms/{realm}/events/config"
# Safe reads of the saved login events and admin events.
_EVENTS_PATH = "/admin/realms/{realm}/events"
_ADMIN_EVENTS_PATH = "/admin/realms/{realm}/admin-events"

# -- dispatched, but outside the Admin REST spec's scope (see docstring) ----

_TOKEN_PATH = "/realms/{realm}/protocol/openid-connect/token"
_LOGOUT_PATH = "/realms/{realm}/protocol/openid-connect/logout"
_SERVERINFO_PATH = "/admin/serverinfo"


_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def quote_segment(value: Any) -> str:
    """Percent-encode one value for one URL path segment.

    Encodes ``/`` (``safe=""``) and ``.`` so that neither slash-based nor
    dot-segment path traversal (``..``) can alter the request path structure.
    A traversal-shaped id such as ``../../../../realms/master/clients``
    becomes ``%2E%2E%2F%2E%2E%2F%2E%2E%2F%2E%2E%2Frealms%2Fmaster%2Fclients``
    and cannot climb out of the realm sub-tree.  A bare ``..`` id becomes
    ``%2E%2E`` and is not normalised by httpx.  Mirrors the ArgoCD connector's
    ``_quote_name`` (``argocd/ops_write.py:130-132``).

    :func:`fill_path` applies it to every value, so a handler never calls
    it for a path it builds from a template.
    """
    return quote(str(value), safe="").replace(".", "%2E")


def fill_path(template: str, values: Mapping[str, Any]) -> str:
    """Substitute *values* into *template*'s ``{placeholder}`` segments.

    Fail-loud contract, both directions: every placeholder in *template*
    must have a value and every provided key must name a placeholder — a
    typo'd key or a missing segment raises :exc:`ValueError` at the call
    site instead of dispatching a malformed URL. Every value is encoded
    with :func:`quote_segment`, so a ``/``, a ``?`` or a ``..`` in a realm
    name or an id stays inside its one path segment. Callers pass raw
    values, never encoded ones. The result keeps *template*
    (:class:`FilledPath`), so the trace masks the filled segments of an
    operation that sends a secret.
    """
    placeholders = set(_PLACEHOLDER_RE.findall(template))
    provided = set(values)
    if placeholders != provided:
        raise ValueError(
            f"fill_path template {template!r} declares placeholders "
            f"{sorted(placeholders)} but got values for {sorted(provided)}"
        )
    filled = _PLACEHOLDER_RE.sub(lambda match: quote_segment(values[match.group(1)]), template)
    return FilledPath(filled, template)
