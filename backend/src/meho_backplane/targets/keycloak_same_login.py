# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Is a Keycloak target MEHO's own login system, under another name or address?

A second name or address of MEHO's own Keycloak (an IP, another DNS name)
does not match MEHO's login address, so :func:`~meho_backplane.targets.high_risk.meho_own_reason`
does not find it. This module finds it by its login keys:

* MEHO reads the public key list of its own login realm fresh from its own
  login address (not from the cache of login checks).
* MEHO reads the public key list of the realm with the same name from the
  target, at the target's address, with the target's TLS settings, at the
  root and at ``/auth`` (where MEHO's chart serves Keycloak). Both lists
  are public: no credential is sent.
* A key in both lists (the same key id and the same key) means the same
  login system.

The check fails closed. :func:`same_login_keys` gives ``True`` (same keys),
``False`` (proved other keys: a well-formed list with at least one key,
none of them MEHO's, and every other path answers 404 or other keys) or
``None`` (not proved). :func:`check_login_keys` stores the answer on a
target row: ``True`` sets the ``meho`` mark, ``False`` stores the address
it checked in ``login_keys_other_address``, and anything else clears it.
A Keycloak target counts as high risk unless that address is its address
now (:func:`~meho_backplane.targets.high_risk.is_high_risk`).

The check runs at register, at a change of the target's address, and at a
probe. It never runs inside a call decision.
"""

from __future__ import annotations

import json
import uuid
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, Literal

import structlog

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.targets.high_risk import SOURCE_MEHO, is_keycloak, read_settings
from meho_backplane.targets.keycloak_realm_warnings import realm_from_url

if TYPE_CHECKING:
    from meho_backplane.db.models import Target as TargetORM

__all__ = [
    "LoginKeysResult",
    "check_login_keys",
    "clear_login_keys_proof",
    "login_address",
    "same_login_keys",
]

_log = structlog.get_logger(__name__)

#: The result a probe's audit row names.
LoginKeysResult = Literal["same_login_keys", "other_login_keys", "not_checked"]

#: The paths a realm's key list is read from: the root, and ``/auth``, where
#: MEHO's chart serves Keycloak (``KC_HTTP_RELATIVE_PATH``).
_KEY_LIST_PATHS: Final = ("", "/auth")

#: The public parts of a key, per key type. Two keys are the same when their
#: key id, type and these parts are the same.
_PUBLIC_PARTS: Final[dict[str, tuple[str, ...]]] = {
    "RSA": ("n", "e"),
    "EC": ("crv", "x", "y"),
    "OKP": ("crv", "x"),
}

_NOT_FOUND: Final = 404
_OK: Final = 200

#: The target whose proof this probe removed first (:func:`clear_login_keys_proof`).
_cleared_for: ContextVar[uuid.UUID | None] = ContextVar("login_keys_cleared_for", default=None)


async def clear_login_keys_proof(tenant_id: uuid.UUID, name: str) -> None:
    """Remove the stored proof of the target *name* in its own committed step.

    Each probe path calls it first, before any row lock. A failure ends the probe."""
    from fastapi import HTTPException

    from meho_backplane.api.v1.targets import resolve_route_target
    from meho_backplane.db.engine import get_sessionmaker

    try:
        async with get_sessionmaker()() as session, session.begin():
            row = await resolve_route_target(session, tenant_id, name)
            row.login_keys_other_address = None
    except HTTPException:
        raise
    except Exception as exc:
        detail = "MEHO could not start the login key check, so the probe proved nothing."
        raise HTTPException(status_code=503, detail=detail) from exc
    _cleared_for.set(row.id)


def require_cleared(row: Any) -> None:
    """Refuse to probe a Keycloak *row* whose path did not run :func:`clear_login_keys_proof`."""
    if is_keycloak(row) and _cleared_for.get() != row.id:
        raise RuntimeError("a probe path must call clear_login_keys_proof first")


def _key_set(jwks: object) -> set[tuple[str, ...]] | None:
    """The keys of a well-formed public key list, each as its key id, type and public parts.

    ``None`` unless the list has at least one key and every entry is a key
    with a key id, a known type and all its public parts.
    """
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list) or not keys:
        return None
    found: set[tuple[str, ...]] = set()
    for key in keys:
        kid, kty = (key.get("kid"), key.get("kty")) if isinstance(key, dict) else (None, None)
        if not isinstance(kid, str) or not kid or kty not in _PUBLIC_PARTS:
            return None
        values = [key.get(name) for name in _PUBLIC_PARTS[kty]]
        if not all(isinstance(value, str) and value for value in values):
            return None
        found.add((kid, kty, *values))
    return found


async def _own_login_keys() -> set[tuple[str, ...]] | None:
    """The keys of MEHO's own login realm, read fresh from MEHO's own login address."""
    from meho_backplane.auth.jwt import _http_get_json, _resolve_jwks_uri
    from meho_backplane.settings import get_settings

    return _key_set(await _http_get_json(await _resolve_jwks_uri(get_settings())))


def login_address(target: Any) -> str | None:
    """The full address the check reads for *target*: base address and TLS server name.

    ``None`` when MEHO cannot build it.
    """
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector

    try:
        base = KeycloakConnector()._base_url(target)
    except (KeyError, ValueError):
        return None
    return f"{base} {getattr(target, 'tls_server_name', None) or ''}".strip()


async def _target_key_list(target: Any, realm: str, path: str) -> tuple[int, object]:
    """Read the public key list of *realm* from *target*: the status and the body.

    Uses the Keycloak connector's client, so the target's address check and
    TLS settings (``verify_tls``, ``tls_ca_pin``, ``tls_server_name``) hold.
    Sends no credential.
    """
    from meho_backplane.connectors.adapters.http import _read_capped_json_response
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector
    from meho_backplane.connectors.keycloak.session import quote_segment

    connector = KeycloakConnector()
    client = await connector._ephemeral_http_client(target)
    async with client:
        response = await _read_capped_json_response(
            client,
            "GET",
            f"{path}/realms/{quote_segment(realm)}/protocol/openid-connect/certs",
            extensions=connector._request_extensions(target),
        )
    if response.status_code != _OK:
        return response.status_code, None
    return response.status_code, json.loads(response.content)


async def same_login_keys(target: Any) -> bool | None:
    """Whether *target* serves a login key of MEHO's own login realm.

    ``True``: a key is in both lists. ``False``: proved other keys (see the
    module text). ``None``: not proved. A block refusal is raised.
    """
    settings = read_settings()
    realm = realm_from_url(str(settings.keycloak_issuer_url)) if settings else None
    if realm is None:
        return None
    try:
        own = await _own_login_keys()
        if not own:
            return None
        answers = [await _target_key_list(target, realm, path) for path in _KEY_LIST_PATHS]
    except PrincipalBlockedStepError:
        raise
    except Exception as exc:
        _log.info(
            "login_keys_not_checked",
            target_id=str(getattr(target, "id", "")),
            error=type(exc).__name__,
        )
        return None
    lists = [(status, _key_set(body) if status == _OK else None) for status, body in answers]
    if any(keys and own & keys for _, keys in lists):
        return True
    if any(keys is None and status != _NOT_FOUND for status, keys in lists):
        return None
    return False if any(keys is not None for _, keys in lists) else None


async def check_login_keys(row: TargetORM) -> LoginKeysResult | None:
    """Run :func:`same_login_keys` on a Keycloak target *row* and store the answer.

    ``None`` for a target of another product: nothing runs. The address is
    taken before the read, so a result is stored only for the address it
    was made for. A ``meho`` mark set here never goes away.
    """
    row.login_keys_other_address = None
    if not is_keycloak(row):
        return None
    address = login_address(row)
    same = await same_login_keys(row)
    if same is None:
        return "not_checked"
    if not same:
        row.login_keys_other_address = address
        return "other_login_keys"
    row.high_risk = True
    row.high_risk_source = SOURCE_MEHO
    return "same_login_keys"
