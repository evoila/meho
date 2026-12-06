# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Does a Keycloak address serve the same login keys as MEHO's own login?

Login keys are the public keys a Keycloak uses to sign its logins. The
same login keys mean the same login system, also under a second name or an
IP that :func:`~meho_backplane.targets.high_risk.meho_own_reason` does not
match. :func:`same_login_keys` answers:

* ``same_login_keys`` -- a key is in both lists (the same key id and the
  same key; the key is compared in one fixed form, so another encoding of
  the same key is the same key);
* ``other_login_keys`` -- MEHO proved other keys;
* ``not_checked`` -- anything else. The check fails closed.

MEHO reads its own key list fresh from its own login address (no cache),
and the list of the realm with the same name from the target, at the root
and at ``/auth`` (where MEHO's chart serves Keycloak), with the target's
TLS settings. Both lists are public, so no credential is sent. The
function opens no database session, writes nothing and keeps no state.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Final, Literal

import structlog

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.targets.high_risk import read_settings
from meho_backplane.targets.keycloak_realm_warnings import realm_from_url

__all__ = ["LoginKeysAnswer", "login_address", "same_login_keys"]

_log = structlog.get_logger(__name__)

LoginKeysAnswer = Literal["same_login_keys", "other_login_keys", "not_checked"]
_PathVerdict = Literal["same", "other", "absent", "unknown"]
#: The readable keys of a list (key id, key in DER form), and whether every entry was readable.
_KeySet = tuple[set[tuple[str, bytes]], bool]

#: The paths a realm's key list is read from: the root, and ``/auth``, where
#: MEHO's chart serves Keycloak (``KC_HTTP_RELATIVE_PATH``).
_KEY_LIST_PATHS: Final = ("", "/auth")

#: The public parts of a key, per key type.
_PUBLIC_PARTS: Final[dict[str, tuple[str, ...]]] = {
    "RSA": ("n", "e"),
    "EC": ("crv", "x", "y"),
    "OKP": ("crv", "x"),
}

_BASE64URL: Final = re.compile(r"[A-Za-z0-9_-]+")

#: Keycloak's own answer (with a 404) for a realm it does not have. Its other
#: 404 answers (a path it has no route for) prove nothing.
_NO_SUCH_REALM: Final = {"error": "Realm does not exist"}

_NOT_FOUND: Final = 404
_OK: Final = 200
_KEYCLOAK_PRODUCT: Final = "keycloak"

#: The time limit for reading one path of the target, in seconds.
_PATH_READ_LIMIT_SECONDS: Final = 5.0


def _is_keycloak(target: Any) -> bool:
    product = getattr(target, "product", None)
    return isinstance(product, str) and product.strip().lower() == _KEYCLOAK_PRODUCT


def _key_set(jwks: object) -> _KeySet | None:
    """The readable keys of a public key list, and whether every entry was readable.

    A key is its key id and the loaded public key written out again in DER,
    so another encoding of the same key is the same key. ``None`` unless the
    list has at least one entry.
    """
    from authlib.jose import JsonWebKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list) or not keys:
        return None
    found: set[tuple[str, bytes]] = set()
    readable = 0
    for key in keys:
        kid, kty = (key.get("kid"), key.get("kty")) if isinstance(key, dict) else (None, None)
        if not isinstance(kid, str) or not kid or not isinstance(kty, str):
            continue
        values = [key.get(name) for name in _PUBLIC_PARTS.get(kty, ("",))]
        if not all(isinstance(value, str) and _BASE64URL.fullmatch(value) for value in values):
            continue
        try:
            public = JsonWebKey.import_key(key).get_public_key()
            found.add((kid, public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)))
        except Exception:  # any key that does not load is unreadable
            continue
        readable += 1
    return found, readable == len(keys)


async def _own_login_keys() -> _KeySet | None:
    """The keys of MEHO's own login realm, read fresh from MEHO's own login address."""
    from meho_backplane.auth.jwt import _http_get_json, _resolve_jwks_uri
    from meho_backplane.settings import get_settings

    return _key_set(await _http_get_json(await _resolve_jwks_uri(get_settings())))


def login_address(target: Any) -> str | None:
    """The address the check reads for *target*: base address and TLS server name.

    ``None`` when MEHO cannot build it, and for a target of another product.
    """
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector

    extras = getattr(target, "extras", None)
    scheme = extras.get("scheme", "https") if isinstance(extras, dict) else "https"
    if not _is_keycloak(target) or scheme not in ("http", "https"):
        return None
    try:
        base = KeycloakConnector()._base_url(target)
    except (KeyError, ValueError, TypeError):
        return None
    return f"{base} {getattr(target, 'tls_server_name', None) or ''}".strip()


async def _target_key_list(target: Any, realm: str, path: str) -> tuple[int, object]:
    """Read the public key list of *realm* from *target*: the status and the body.

    Uses the Keycloak connector's client, so the target's address check and
    TLS settings (``verify_tls``, ``tls_ca_pin``, ``tls_server_name``) hold.
    Sends no credential.
    """
    from meho_backplane.connectors.adapters.http import _read_capped_json_response
    from meho_backplane.connectors.keycloak._paths import quote_segment
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector

    connector = KeycloakConnector()
    client = await connector._ephemeral_http_client(target)
    async with client:
        response = await _read_capped_json_response(
            client,
            "GET",
            f"{path}/realms/{quote_segment(realm)}/protocol/openid-connect/certs",
            extensions=connector._request_extensions(target),
        )
    try:
        return response.status_code, json.loads(response.content)
    except ValueError:
        return response.status_code, None


async def _path_verdict(target: Any, realm: str, path: str, own: _KeySet) -> _PathVerdict:
    """The verdict of one path. A block refusal is raised; every other error is ``unknown``."""
    try:
        async with asyncio.timeout(_PATH_READ_LIMIT_SECONDS):
            status, body = await _target_key_list(target, realm, path)
    except PrincipalBlockedStepError:
        raise
    except Exception as exc:  # a failed read proves nothing
        _log.info("login_keys_path_unknown", path=path or "/", error=type(exc).__name__)
        return "unknown"
    if status == _NOT_FOUND:
        return "other" if body == _NO_SUCH_REALM else "absent"
    found = _key_set(body) if status == _OK else None
    if found is None:
        return "unknown"
    if own[0] & found[0]:
        return "same"
    # Other keys only when MEHO could read every entry of both lists.
    return "other" if found[1] and own[1] else "unknown"


def _combined(verdicts: list[_PathVerdict]) -> LoginKeysAnswer:
    """Any ``same`` wins. ``other`` needs every path to be ``other`` or ``absent``."""
    if "same" in verdicts:
        return "same_login_keys"
    if "other" in verdicts and all(verdict in ("other", "absent") for verdict in verdicts):
        return "other_login_keys"
    return "not_checked"


async def _meho_side() -> tuple[str, _KeySet] | None:
    """MEHO's own login realm and its key list, read fresh; ``None`` when MEHO has none."""
    settings = read_settings()
    realm = realm_from_url(str(settings.keycloak_issuer_url)) if settings else None
    if realm is None:
        return None
    try:
        own = await _own_login_keys()
    except Exception as exc:  # an unread own list proves nothing
        _log.info("login_keys_not_checked", error=type(exc).__name__)
        return None
    return (realm, own) if own and own[0] else None


async def same_login_keys(target: Any) -> LoginKeysAnswer:
    """Whether *target* serves a login key of MEHO's own login realm.

    Reads the target's two paths at the same time, each with its own time
    limit, so one match counts also when the other path fails. A block
    refusal is raised to the caller.
    """
    if login_address(target) is None:
        return "not_checked"
    meho = await _meho_side()
    if meho is None:
        return "not_checked"
    realm, own = meho
    results = await asyncio.gather(
        *(_path_verdict(target, realm, path, own) for path in _KEY_LIST_PATHS),
        return_exceptions=True,
    )
    verdicts: list[_PathVerdict] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        verdicts.append(result)
    return _combined(verdicts)
