# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Approval-gated write ops for :class:`KeycloakConnector` (G3.13-T4 #1406).

Nine mutating ops that retire the consumer's five Keycloak bootstrap
scripts (``keycloak-bootstrap-meho-{admin,cli,mcp,web}.sh`` and
``keycloak-provision-meho-user.sh``). Every op registers
``requires_approval=True`` — no write dispatches without going through
the human approve-queue (G11.7-T1 #1401):

==================================  ===========  ===========================================
op_id                               safety       Admin REST API
==================================  ===========  ===========================================
``keycloak.realm.create``           dangerous    ``POST /admin/realms``
``keycloak.realm.update``           dangerous    ``PUT .../realms/{realm}``
``keycloak.client.create``          dangerous    ``POST .../realms/{realm}/clients``
``keycloak.client.update``          dangerous    ``PUT .../clients/{id}``
``keycloak.client_scope.create``    dangerous    ``POST .../client-scopes``
``keycloak.protocol_mapper.create`` dangerous    ``POST .../clients/{id}/protocol-mappers/models``
``keycloak.user.create``            dangerous    ``POST .../realms/{realm}/users``
``keycloak.user.reset_password``    dangerous    ``PUT .../users/{id}/reset-password``
``keycloak.role_mapping.assign``    dangerous    ``POST .../users/{id}/role-mappings/realm``
``keycloak.user.logout``            dangerous    ``POST .../users/{id}/logout``
==================================  ===========  ===========================================

Four more writes (client roles, user details and one stored credential) have
their own modules: ``ops_write_client_role`` (``keycloak.role_mapping.client.assign``
and ``.remove``, dangerous), ``ops_write_user_update`` (``keycloak.user.update``,
dangerous) and ``ops_write_user_credential``
(``keycloak.user.credential.delete``, dangerous). Their op rows are in
``ops_write_account_schemas``.

``keycloak.user.logout`` (#3851) came later. It ends every live session of
one user, so their refresh tokens stop working at once.

``keycloak.idp.create`` (identity-provider federation) is **deliberately
deferred**: the issue (#1406) notes it is "not exercised by current
scripts", so it stays out of this PR to keep scope on the script-retiring
ops. A future task can add it under the same registrar walk.

Name → UUID resolution (load-bearing)
=====================================

Keycloak addresses every object by an internal **UUID**, never its human
name. So every write that targets an existing object first resolves the
name to a UUID via a find-by-name dance on the connector
(:meth:`~meho_backplane.connectors.keycloak.connector.KeycloakConnector._find_client_uuid`
/ ``_find_user_uuid`` / ``_find_realm_role``). ``client.update`` /
``user.reset_password`` / ``role_mapping.assign`` accept either the human
name (``client_id`` / ``username`` / target ``username``) — resolved
here — or an explicit ``id`` UUID when the caller already has it. A create
returns the new object's UUID parsed from the ``Location`` header.

Idempotency (load-bearing)
==========================

Re-running a create must be a no-op-equivalent success, not an error.
``_write_admin`` swallows an HTTP **409 Conflict** (already-exists) and
surfaces ``conflict=True``; the create handlers map that to
``{created: false, conflict: true}`` with ``status="ok"`` so a re-run of a
bootstrap script's create step does not fail the dispatch. The handler
then resolves the existing object's UUID so the caller still gets the id
it would have gotten on a fresh create.

Password handling (critical security)
=====================================

``user.create`` and ``user.reset_password`` **never** carry the password
inline in op params. The password is read from the operator's configured
credential backend under the operator's identity: ``password_secret_ref``
is resolved through the credential-backend seam
(:func:`~meho_backplane.connectors._shared.vault_creds.load_vault_secret_data`,
#2229), so a schemeless ref reads the deployment default (Vault KV-v2 —
honouring ``password_secret_mount`` / ``password_secret_key``) while a
``<kind>:`` ref (e.g. ``gsm:<project>/<secret>#password``) reaches that
backend. This is the same seam the connector's admin-credential loader
rides (``session.py``); the write-op reader no longer opens hvac
directly. Two layers of defence keep the password out of audit +
broadcast:

* The **op params** carry only a secret *ref*, never the secret — so the
  audit row's ``params_hash`` (params are never stored verbatim) hashes a
  path, and the broadcast ``params`` view carries a path.
* Both ops are additionally pinned in
  :data:`meho_backplane.broadcast.events._CREDENTIAL_WRITE_OPS` so the
  broadcast classifier collapses them to aggregate-only — defence in
  depth for a future param-shape change.

The handlers return **value-free** confirmations (username / realm /
created flag), never the password.

References
----------

* Task: https://github.com/evoila/meho/issues/1406
* Parent initiative: https://github.com/evoila/meho/issues/1388
* Human approve-queue + write-op redaction: G11.7-T1 #1401.
* Keycloak 26.3 Admin REST API:
  https://www.keycloak.org/docs-api/26.3.3/rest-api/index.html
* RealmRepresentation / ClientRepresentation / ClientScopeRepresentation /
  ProtocolMapperRepresentation / UserRepresentation /
  CredentialRepresentation / RoleRepresentation:
  https://www.keycloak.org/docs-api/latest/javadocs/org/keycloak/representations/idm/package-summary.html
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from meho_backplane.connectors._shared.vault_creds import (
    load_param_secret_data,
    strip_credential_value,
)
from meho_backplane.connectors.keycloak._paths import (
    _ADMIN_REALM_PATH,
    _ADMIN_REALMS_PATH,
    _CLIENT_PATH,
    _CLIENT_PROTOCOL_MAPPERS_PATH,
    _CLIENT_SCOPES_PATH,
    _CLIENTS_PATH,
    _USER_LOGOUT_PATH,
    _USER_RESET_PASSWORD_PATH,
    _USER_ROLE_MAPPINGS_REALM_PATH,
    _USERS_PATH,
    fill_path,
)
from meho_backplane.connectors.keycloak.managed_realm_check import read_managed_realm
from meho_backplane.connectors.keycloak.ops_meho_own_login_guard import (
    refuse_login_realm_write,
    refuse_own_client_write,
)
from meho_backplane.connectors.keycloak.ops_write_client_secret import (
    KeycloakClientCallError,
    client_secret_ref_problem,
    requested_with_secret_mark,
    with_client_secret,
)
from meho_backplane.connectors.keycloak.ops_write_merge import read_merge_write
from meho_backplane.connectors.keycloak.ops_write_realm_smtp import (
    SMTP_PASSWORD_PREFIX,
    SMTP_PASSWORD_REF_PARAM,
    has_inline_smtp_password,
    inline_smtp_password_reason,
    with_smtp_password,
)
from meho_backplane.connectors.keycloak.ops_write_user_identity import read_user_for_write
from meho_backplane.connectors.keycloak.realm_params import (
    REALM_PARAM_OPS,
    check_answered_realm,
    new_realm_problem,
    realm_param,
)
from meho_backplane.connectors.keycloak.session import resolve_realm_config

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector
    from meho_backplane.connectors.keycloak.session import KeycloakTargetLike

__all__ = [
    "WHEN_TO_USE_WRITE_BY_GROUP",
    "WRITE_OPS",
    "KeycloakPasswordSecretError",
    "KeycloakRoleNotFoundError",
    "KeycloakUserNotFoundError",
    "keycloak_client_create",
    "keycloak_client_scope_create",
    "keycloak_client_update",
    "keycloak_protocol_mapper_create",
    "keycloak_realm_create",
    "keycloak_realm_update",
    "keycloak_role_mapping_assign",
    "keycloak_user_create",
    "keycloak_user_logout",
    "keycloak_user_reset_password",
]

#: KV-v2 mount the password reader defaults to when the op omits
#: ``password_secret_mount``. Mirrors the Vault connector's default mount.
_DEFAULT_PASSWORD_MOUNT = "secret"

#: Default field name read out of the Vault secret payload when the op
#: omits ``password_secret_key``.
_DEFAULT_PASSWORD_KEY = "password"


class KeycloakPasswordSecretError(Exception):
    """The Vault secret backing a user password is missing or malformed.

    Raised when ``password_secret_ref`` resolves to a secret that lacks the
    requested key (default ``password``) or carries a non-string / empty
    value. The message names the path + key (never the value) so the
    operator can fix the secret.
    """


class KeycloakUserNotFoundError(Exception):
    """A user write targeted a username/UUID that does not exist."""


class KeycloakRoleNotFoundError(Exception):
    """A role-mapping assign referenced a realm role that does not exist."""


# ---------------------------------------------------------------------------
# Credential-backend-sourced password reader (operator-context)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _PasswordSecretTarget:
    """Adapter presenting the op's ``password_secret_ref`` to the seam.

    :func:`~meho_backplane.connectors._shared.vault_creds.load_vault_secret_data`
    reads its ``secret_ref`` off a
    :class:`~meho_backplane.connectors._shared.vault_creds.BasicCredentialsTargetLike`
    (``name`` / ``host`` / ``secret_ref``). A user-write password lives at
    a **per-op** ``password_secret_ref``, not at the connector target's
    admin ``secret_ref`` — so this thin adapter carries the connector
    target's ``name`` / ``host`` for log + error attribution while pointing
    the seam at the op's password ref. Not frozen: the structural Protocol
    declares settable members, so an immutable dataclass would not satisfy
    it.
    """

    name: str
    host: str
    secret_ref: str | None


async def _read_password_from_vault(
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
    *,
    prefix: str = "password",
) -> str:
    """Read a user password via the credential-backend seam (#2229).

    *prefix* names the three params: ``<prefix>_secret_ref`` /
    ``<prefix>_secret_mount`` / ``<prefix>_secret_key``. The user ops use
    the default ``password``; ``keycloak.realm.update`` reads the realm's
    SMTP password with ``smtp_password``.

    The password is **never** an inline param — only its secret *ref* is.
    ``password_secret_ref`` is resolved through
    :func:`~meho_backplane.connectors._shared.vault_creds.load_vault_secret_data`,
    so a schemeless ref reads the deployment-default backend (Vault KV-v2,
    honouring ``password_secret_mount`` / ``password_secret_key``) while an
    explicit ``<kind>:`` ref (e.g. ``gsm:<project>/<secret>#password``)
    reaches that backend. ``password_secret_mount`` is the Vault KV-v2
    mount (a Vault-only knob gsm ignores, matching the seam contract);
    ``password_secret_key`` (default ``password``) names the field in the
    returned payload — for a schemed ref carrying a ``#field`` fragment the
    backend has already narrowed the payload to that one field, so the
    fragment subsumes ``password_secret_key``. The read runs under the
    operator's identity (the seam forwards the operator JWT); the write-op
    reader no longer opens hvac directly.

    Raises :exc:`KeycloakPasswordSecretError` when the requested key is
    absent or its value is not a non-empty string, and
    :exc:`~meho_backplane.connectors._shared.vault_creds.SecretRefReadError`
    when Vault refuses or cannot serve the read (#3864).
    """
    ref_param = f"{prefix}_secret_ref"
    secret_ref = str(params[ref_param]).strip()
    mount = str(params.get(f"{prefix}_secret_mount") or _DEFAULT_PASSWORD_MOUNT).strip()
    key = str(params.get(f"{prefix}_secret_key") or _DEFAULT_PASSWORD_KEY).strip()

    # #3864: a denied or missing password ref raises SecretRefReadError, so
    # the write fails with a clear error about this ref, not the target's.
    secret_data = await load_param_secret_data(
        _PasswordSecretTarget(name=target.name, host=target.host, secret_ref=secret_ref),
        operator,
        param=ref_param,
        mount=mount,
    )
    value = secret_data.get(key) if isinstance(secret_data, dict) else None
    # Whitespace-strip as the connector's credential loaders do (a trailing
    # newline would otherwise ride into the user's Keycloak password); check
    # emptiness post-strip so a whitespace-only secret is rejected, not set.
    stripped = strip_credential_value(value) if isinstance(value, str) else None
    if not stripped:
        raise KeycloakPasswordSecretError(
            f"keycloak_password_secret: credential secret at "
            f"{ref_param}={secret_ref!r} (mount={mount!r}) carries no "
            f"usable string value under key {key!r}. Store the password under "
            f"that key (or set {prefix}_secret_key, or select it with a "
            f"'#field' fragment on a schemed ref) so the write can source "
            f"it without the password ever appearing in op params."
        )
    return stripped


def _temporary_flag(params: dict[str, Any]) -> bool:
    """Resolve the ``temporary`` credential flag (default ``False``).

    Keycloak's CredentialRepresentation ``temporary=true`` forces a
    password change on first login. Defaults to ``False`` (a permanent
    password) — the bootstrap scripts provision service/operator accounts
    with a permanent password.
    """
    return bool(params.get("temporary", False))


# ---------------------------------------------------------------------------
# Realm writes
# ---------------------------------------------------------------------------


async def keycloak_realm_create(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Create a realm (``POST /admin/realms``).

    Op-id: ``keycloak.realm.create``. ``representation`` is the
    RealmRepresentation body. The new realm is the target's managed realm:
    the body sent to Keycloak always names it. ``realm`` and
    ``representation.realm`` are each checked on their own, and one that
    names another realm is refused before anything is sent. A
    409 (realm already exists) is treated as an idempotent success.
    Returns a value-free confirmation: the realm name + created/conflict
    flags.
    """
    for path in REALM_PARAM_OPS["keycloak.realm.create"]:
        realm_param(params, path, "keycloak.realm.create", target)
    problem = new_realm_problem(target)
    if problem is not None:
        raise ValueError(problem)
    realm_name = resolve_realm_config(target).managed_realm
    representation = {**params["representation"], "realm": realm_name}
    result = await self._write_admin(
        target, "POST", _ADMIN_REALMS_PATH, operator=operator, json=representation
    )
    return {
        "realm": realm_name,
        "created": not result.conflict,
        "conflict": result.conflict,
    }


async def keycloak_realm_update(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Update a realm's top-level config (``PUT /admin/realms/{realm}``).

    Op-id: ``keycloak.realm.update``. Defaults to the target's managed
    realm. ``realm`` must be the managed realm; another realm is refused.
    ``representation`` is the partial RealmRepresentation. The handler reads
    the realm, puts the given fields on top, and PUTs the full realm back, so
    fields the caller did not send stay as they are (#3941, see :mod:`.ops_write_merge`). Returns a
    value-free confirmation plus the read-back check. Both realm names must
    be plain names (:mod:`.realm_params`) and are percent-encoded as one
    path segment. A read that answers with another realm than the managed
    realm is refused before anything is sent (:func:`.check_answered_realm`).
    A 403 on that read is refused before anything is sent too, with the
    fixed explanation of :func:`.read_managed_realm`.

    The realm's SMTP password comes only from ``smtp_password_secret_ref``
    (see :mod:`.ops_write_realm_smtp`): it is read here and set as
    ``smtpServer.password`` in the body sent to Keycloak. A ``password``
    inside ``representation.smtpServer`` is refused before anything is sent.
    """
    if has_inline_smtp_password(params):
        raise ValueError(f"keycloak.realm.update: {inline_smtp_password_reason()}")
    realms = resolve_realm_config(target)
    realm_name = (
        realm_param(params, "realm", "keycloak.realm.update", target) or realms.managed_realm
    )
    new_name = (
        realm_param(params, "representation.realm", "keycloak.realm.update", target) or realm_name
    )
    representation = dict(params["representation"])
    path = fill_path(_ADMIN_REALM_PATH, {"realm": realm_name})
    current = await read_managed_realm(self, target, operator, path)
    refuse_login_realm_write(realm_name, current, representation)
    check_answered_realm("keycloak.realm.update", current, target)
    if params.get(SMTP_PASSWORD_REF_PARAM):
        password = await _read_password_from_vault(
            operator, target, params, prefix=SMTP_PASSWORD_PREFIX
        )
        representation["smtpServer"] = with_smtp_password(
            representation.get("smtpServer"), password
        )
    check = await read_merge_write(
        self,
        operator,
        target,
        path=path,
        requested=representation,
        read_back_path=fill_path(_ADMIN_REALM_PATH, {"realm": new_name}),
        before=current,
    )
    return {"realm": realm_name, "updated": True, **check}


# ---------------------------------------------------------------------------
# Client writes
# ---------------------------------------------------------------------------


async def keycloak_client_create(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Create a client (``POST /admin/realms/{realm}/clients``).

    Op-id: ``keycloak.client.create``. ``representation`` is the
    ClientRepresentation (flows / redirect URIs / protocol mappers). A 409
    (clientId already exists) is treated as an idempotent success, and the
    existing client's UUID is resolved so the caller always gets an ``id``.
    Returns the internal UUID + created/conflict flags — never the client
    secret. ``client_secret_ref`` names a stored secret: MEHO reads it here
    and sets it as ``secret`` (:mod:`.ops_write_client_secret`). A client
    that already exists keeps its secret.
    """
    realms = resolve_realm_config(target)
    representation = dict(params["representation"])
    client_id = str(representation.get("clientId") or params.get("client_id") or "").strip()
    representation.setdefault("clientId", client_id)
    representation = await with_client_secret(operator, target, params, representation)
    result = await self._write_admin(
        target,
        "POST",
        fill_path(_CLIENTS_PATH, {"realm": realms.managed_realm}),
        operator=operator,
        json=representation,
    )
    uuid = result.created_uuid()
    if uuid is None and client_id:
        # 409 (no Location) or a create that returned no Location header:
        # resolve the existing client's UUID so the caller still gets an id.
        uuid = await self._find_client_uuid(
            target, realms.managed_realm, client_id, operator=operator
        )
    return {
        "client_id": client_id,
        "id": uuid,
        "created": not result.conflict,
        "conflict": result.conflict,
    }


async def keycloak_client_update(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Update a client (``PUT /admin/realms/{realm}/clients/{id}``).

    Op-id: ``keycloak.client.update``. Keys on the client's internal UUID;
    pass it directly via ``id``, or pass ``client_id`` (the human clientId)
    and the handler resolves the UUID via ``?clientId=`` lookup.
    ``representation`` is the partial ClientRepresentation. The handler
    reads the client, puts the given fields on top, and PUTs the full
    client back, so fields the caller did not send (and every protocol
    mapper) stay as they are (#3941, see :mod:`.ops_write_merge`). Raises
    :exc:`KeycloakClientCallError` when the
    clientId resolves to no client. ``client_secret_ref`` names a stored
    secret: MEHO reads it after the check of its own sign-in clients and
    sets it as ``secret`` (:mod:`.ops_write_client_secret`).
    """
    problem = client_secret_ref_problem(params)
    if problem is not None:
        raise KeycloakClientCallError(problem)
    realms = resolve_realm_config(target)
    uuid = _opt_str(params.get("id"))
    client_id = _opt_str(params.get("client_id"))
    if uuid is None:
        if client_id is None:
            raise KeycloakClientCallError(
                "keycloak.client.update requires either 'id' (UUID) or 'client_id'"
            )
        uuid = await self._find_client_uuid(
            target, realms.managed_realm, client_id, operator=operator
        )
        if uuid is None:
            raise KeycloakClientCallError(
                "keycloak.client.update: the realm of the target has no client with "
                "the 'client_id' of this call. Nothing was changed."
            )
    path = fill_path(_CLIENT_PATH, {"realm": realms.managed_realm, "client-uuid": uuid})
    current = await self._get_admin_json(target, path, operator=operator)
    await refuse_own_client_write(
        self,
        operator,
        target,
        "keycloak.client.update",
        realms.managed_realm,
        current,
        named=client_id,
        requested=requested_with_secret_mark(params),
    )
    requested = await with_client_secret(operator, target, params, dict(params["representation"]))
    check = await read_merge_write(
        self, operator, target, path=path, requested=requested, before=current
    )
    return {"id": uuid, "client_id": client_id, "updated": True, **check}


async def keycloak_client_scope_create(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Create a client scope (``POST /admin/realms/{realm}/client-scopes``).

    Op-id: ``keycloak.client_scope.create``. ``representation`` is the
    ClientScopeRepresentation (its ``protocolMappers`` ride in the body).
    A 409 (scope name already exists) is an idempotent success. Returns the
    scope name + created/conflict flags.
    """
    realms = resolve_realm_config(target)
    representation = dict(params["representation"])
    name = str(representation.get("name") or params.get("name") or "").strip()
    representation.setdefault("name", name)
    result = await self._write_admin(
        target,
        "POST",
        fill_path(_CLIENT_SCOPES_PATH, {"realm": realms.managed_realm}),
        operator=operator,
        json=representation,
    )
    return {
        "name": name,
        "id": result.created_uuid(),
        "created": not result.conflict,
        "conflict": result.conflict,
    }


async def keycloak_protocol_mapper_create(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Add a protocol mapper to a client (``POST .../clients/{id}/protocol-mappers/models``).

    Op-id: ``keycloak.protocol_mapper.create``. This is the op that wires
    the ``tenant_id`` / ``tenant_role`` claims the backplane row-scopes on.
    Keys on the client's internal UUID; pass it via ``id`` or pass
    ``client_id`` (the human clientId) for name→UUID resolution.
    ``representation`` is the ProtocolMapperRepresentation. A 409 (a mapper
    with that name already exists on the client) is an idempotent success.
    """
    realms = resolve_realm_config(target)
    uuid = _opt_str(params.get("id"))
    client_id = _opt_str(params.get("client_id"))
    if uuid is None:
        if client_id is None:
            raise ValueError(
                "keycloak.protocol_mapper.create requires either 'id' (client UUID) or 'client_id'"
            )
        uuid = await self._find_client_uuid(
            target, realms.managed_realm, client_id, operator=operator
        )
        if uuid is None:
            raise KeycloakUserNotFoundError(
                f"keycloak.protocol_mapper.create: no client with clientId={client_id!r} "
                f"in realm {realms.managed_realm!r}"
            )
    representation = dict(params["representation"])
    mapper_name = _opt_str(representation.get("name"))
    client_path = fill_path(_CLIENT_PATH, {"realm": realms.managed_realm, "client-uuid": uuid})
    await refuse_own_client_write(
        self,
        operator,
        target,
        "keycloak.protocol_mapper.create",
        realms.managed_realm,
        await self._get_admin_json(target, client_path, operator=operator),
        named=client_id,
    )
    result = await self._write_admin(
        target,
        "POST",
        fill_path(
            _CLIENT_PROTOCOL_MAPPERS_PATH,
            {"realm": realms.managed_realm, "client-uuid": uuid},
        ),
        operator=operator,
        json=representation,
    )
    return {
        "client_uuid": uuid,
        "client_id": client_id,
        "mapper_name": mapper_name,
        "created": not result.conflict,
        "conflict": result.conflict,
    }


# ---------------------------------------------------------------------------
# User writes (password sourced from Vault, never inline)
# ---------------------------------------------------------------------------


async def keycloak_user_create(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Create a user with a Vault-sourced password (``POST .../users``).

    Op-id: ``keycloak.user.create``. ``representation`` is the
    UserRepresentation (username / email / enabled / attributes). The
    password is read from Vault (``password_secret_ref``) and set as a
    permanent credential in the create body — it is **never** an inline
    param. A 409 (username already exists) is an idempotent success; the
    existing user's UUID is then resolved. Returns the UUID + value-free
    flags, never the password.
    """
    realms = resolve_realm_config(target)
    representation = dict(params["representation"])
    username = str(representation.get("username") or params.get("username") or "").strip()
    representation.setdefault("username", username)
    representation.setdefault("enabled", True)

    if params.get("password_secret_ref"):
        password = await _read_password_from_vault(operator, target, params)
        representation["credentials"] = [
            {"type": "password", "value": password, "temporary": _temporary_flag(params)}
        ]

    result = await self._write_admin(
        target,
        "POST",
        fill_path(_USERS_PATH, {"realm": realms.managed_realm}),
        operator=operator,
        json=representation,
    )
    uuid = result.created_uuid()
    if uuid is None and username:
        uuid = await self._find_user_uuid(target, realms.managed_realm, username, operator=operator)
    return {
        "username": username,
        "id": uuid,
        "created": not result.conflict,
        "conflict": result.conflict,
    }


async def keycloak_user_reset_password(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Reset a user's password from Vault (``PUT .../users/{id}/reset-password``).

    Op-id: ``keycloak.user.reset_password``. Keys on the user's internal
    UUID; pass it via ``id`` or pass ``username`` for name→UUID resolution.
    The new password is read from Vault (``password_secret_ref``) and PUT
    as a CredentialRepresentation — **never** an inline param. Returns a
    value-free confirmation; the response never carries the password.
    """
    realms = resolve_realm_config(target)
    user = await read_user_for_write(
        self, operator, target, params, op_id="keycloak.user.reset_password"
    )
    uuid = user.uuid
    password = await _read_password_from_vault(operator, target, params)
    credential = {"type": "password", "value": password, "temporary": _temporary_flag(params)}
    await self._write_admin(
        target,
        "PUT",
        fill_path(
            _USER_RESET_PASSWORD_PATH,
            {"realm": realms.managed_realm, "user-id": uuid},
        ),
        operator=operator,
        json=credential,
        idempotent_conflict=False,
    )
    return {"id": uuid, "username": user.username, "password_reset": True}


async def keycloak_user_logout(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """End every live session of one user (``POST .../users/{id}/logout``).

    Op-id: ``keycloak.user.logout``. Keys on the user's internal UUID; pass
    it via ``id`` or pass ``username`` for name→UUID resolution. Keycloak
    answers 204 whether or not the user had sessions, so a second run is a
    success too. A user that does not exist raises
    :exc:`KeycloakUserNotFoundError`. The op reads and returns no credential.
    """
    realms = resolve_realm_config(target)
    user = await read_user_for_write(self, operator, target, params, op_id="keycloak.user.logout")
    uuid = user.uuid
    try:
        await self._write_admin(
            target,
            "POST",
            fill_path(
                _USER_LOGOUT_PATH,
                {"realm": realms.managed_realm, "user-id": uuid},
            ),
            operator=operator,
            idempotent_conflict=False,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise KeycloakUserNotFoundError(
                f"keycloak.user.logout: no user with id={uuid!r} in realm {realms.managed_realm!r}"
            ) from exc
        raise
    return {"id": uuid, "username": user.username, "logged_out": True}


# ---------------------------------------------------------------------------
# Role-mapping assign (privilege grant)
# ---------------------------------------------------------------------------


async def keycloak_role_mapping_assign(
    self: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Assign realm roles to a user (``POST .../users/{id}/role-mappings/realm``).

    Op-id: ``keycloak.role_mapping.assign``. A privilege grant
    (``safety_level="dangerous"``). Keys on the user's internal UUID (pass
    ``id`` or ``username``). ``roles`` is a list of **realm role names**;
    each is resolved to its full RoleRepresentation (the endpoint requires
    ``{id, name}`` in the body). The realm role-mappings endpoint is
    idempotent server-side — re-assigning an already-held role is a no-op —
    so this op is naturally re-runnable. Raises
    :exc:`KeycloakRoleNotFoundError` when a named role does not exist, or
    when Keycloak answers with a role of another name. ``assigned_roles``
    holds the names of the roles Keycloak returned.
    """
    realms = resolve_realm_config(target)
    user = await read_user_for_write(
        self, operator, target, params, op_id="keycloak.role_mapping.assign"
    )
    uuid = user.uuid
    role_names = [str(r).strip() for r in params["roles"] if str(r).strip()]
    role_reprs: list[dict[str, Any]] = []
    for name in role_names:
        role = await self._find_realm_role(target, realms.managed_realm, name, operator=operator)
        if role is None or role.get("name") != name:
            raise KeycloakRoleNotFoundError(
                f"keycloak.role_mapping.assign: realm role {name!r} does not exist in realm "
                f"{realms.managed_realm!r}"
            )
        role_reprs.append(role)
    await self._write_admin(
        target,
        "POST",
        fill_path(
            _USER_ROLE_MAPPINGS_REALM_PATH,
            {"realm": realms.managed_realm, "user-id": uuid},
        ),
        operator=operator,
        json=role_reprs,  # type: ignore[arg-type]  # KC accepts a JSON array body here
        idempotent_conflict=False,
    )
    return {
        "id": uuid,
        "username": user.username,
        "assigned_roles": [role["name"] for role in role_reprs],
    }


def _opt_str(value: Any) -> str | None:
    """Return a trimmed non-empty string, or ``None`` for absent/blank input."""
    if isinstance(value, str):
        trimmed = value.strip()
        return trimmed or None
    return None


# The op-metadata table + curated blurbs + JSON-schema fragments live in a
# sibling module so this handler module stays under the file-size budget.
# Re-exported here so existing importers (and the connector's
# ``register_operations`` walk) keep importing from ``ops_write``.
from meho_backplane.connectors.keycloak.ops_write_schemas import (  # noqa: E402
    WHEN_TO_USE_WRITE_BY_GROUP,
    WRITE_OPS,
)
