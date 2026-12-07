# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Does a Keycloak address serve the same login keys as MEHO's own login?

Login keys are the public keys a Keycloak uses to sign its logins. The
same login keys mean the same login system, also under a second name or an
IP that :func:`~meho_backplane.targets.high_risk.meho_own_reason` does not
match. :func:`same_login_keys` answers:

* ``same_login_keys`` -- a signing key is in both lists (the same key id
  and the same key; the key is compared in one fixed form, so another
  encoding of the same key is the same key);
* ``other_login_keys`` -- MEHO proved other keys, with every entry of both
  lists read;
* ``not_checked`` -- anything else. The check fails closed.

MEHO reads its own key list fresh from its own login address (no cache),
and the list of the realm with the same name from the target, at the root
and at ``/auth`` (where MEHO's chart serves Keycloak), with the target's
TLS settings. The realm is the one in the issuer address, else the one the
discovery document names, else the one in ``keycloak_admin_url``. Every
entry of a list is read first, and an entry counts as read only when it is
well formed (a signature algorithm in ``alg`` must fit the key type and
curve); then a key that cannot sign a login (by its key type and curve,
or because its ``use``, ``key_ops`` or ``alg`` says so) is left out on both
sides. Both
lists are public, so no credential is sent. The function opens no database
session, writes nothing and keeps no state.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import unquote, urlsplit

import structlog

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.targets.high_risk import read_settings
from meho_backplane.targets.keycloak_realm_warnings import realm_from_url

if TYPE_CHECKING:
    from meho_backplane.settings import Settings

__all__ = ["LoginKeysAnswer", "login_address", "same_login_keys"]

_log = structlog.get_logger(__name__)

LoginKeysAnswer = Literal["same_login_keys", "other_login_keys", "not_checked"]
_PathVerdict = Literal["same", "other", "absent", "unknown"]
#: The readable signing keys of a list (key id, key in DER form), and whether
#: every entry was readable.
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

#: The fields of an entry that are strings when present (RFC 7517 section 4).
_STRING_FIELDS: Final = ("kty", "use", "alg", "kid")

#: The key types that can sign, and the curves of an ``OKP`` key that can sign
#: (RFC 8037: ``X25519`` and ``X448`` are for key agreement only).
_SIGNING_KEY_TYPES: Final = frozenset({"RSA", "EC"})
_SIGNING_OKP_CURVES: Final = frozenset({"Ed25519", "Ed448"})

#: The ``use`` of a key that can sign a login.
_SIGNING_USE: Final = "sig"

#: The ``key_ops`` that let a public key check a login's signature.
_SIGNING_OPS: Final = frozenset({"sign", "verify"})

#: The signature algorithms of a key with a public half, each with the key type
#: and the curves it needs (RFC 7518, RFC 8037, RFC 8812).
_SIGNING_ALGS: Final[dict[str, tuple[str, frozenset[str] | None]]] = {
    **{f"{family}{bits}": ("RSA", None) for family in ("RS", "PS") for bits in (256, 384, 512)},
    "ES256": ("EC", frozenset({"P-256"})),
    "ES384": ("EC", frozenset({"P-384"})),
    "ES512": ("EC", frozenset({"P-521"})),
    "ES256K": ("EC", frozenset({"secp256k1"})),
    "EdDSA": ("OKP", _SIGNING_OKP_CURVES),
    "Ed25519": ("OKP", frozenset({"Ed25519"})),
    "Ed448": ("OKP", frozenset({"Ed448"})),
}

#: The last path parts of a standard Keycloak key list address, after
#: ``realms/<realm>``.
_KEY_LIST_TAIL: Final = ("protocol", "openid-connect", "certs")

_NOT_FOUND: Final = 404
_OK: Final = 200
_KEYCLOAK_PRODUCT: Final = "keycloak"

#: The time limit for reading one path of the target, in seconds.
_PATH_READ_LIMIT_SECONDS: Final = 5.0


def _is_refusal(exc: BaseException) -> bool:
    """A refusal of the block list, or of the address check of the target.

    The address check's connect error carries the address rule's own error
    in ``refusal``.
    """
    return isinstance(exc, PrincipalBlockedStepError) or isinstance(
        getattr(exc, "refusal", None), FixedMessageError
    )


def _is_keycloak(target: Any) -> bool:
    product = getattr(target, "product", None)
    return isinstance(product, str) and product.strip().lower() == _KEYCLOAK_PRODUCT


def _well_formed(key: object) -> bool:
    """Whether every field the check uses has the JSON type the standard gives it."""
    if not isinstance(key, dict):
        return False
    kid, kty = key.get("kid"), key.get("kty")
    if not isinstance(kid, str) or not kid or not isinstance(kty, str):
        return False
    if any(name in key and not isinstance(key[name], str) for name in _STRING_FIELDS):
        return False
    ops = key.get("key_ops", [])
    if not isinstance(ops, list) or not all(isinstance(op, str) for op in ops):
        return False
    values = [key.get(name) for name in _PUBLIC_PARTS.get(kty, ("",))]
    if not all(isinstance(value, str) and _BASE64URL.fullmatch(value) for value in values):
        return False
    return _alg_fits(key)


def _alg_fits(key: dict[str, Any]) -> bool:
    """Whether a signature algorithm in ``alg`` fits the key type and curve.

    An ``alg`` that is not a signature algorithm fits any key.
    """
    needs = _SIGNING_ALGS.get(key.get("alg", ""))
    if needs is None:
        return True
    kty, curves = needs
    return key["kty"] == kty and (curves is None or key.get("crv") in curves)


def _can_sign(key: dict[str, Any]) -> bool:
    """Whether the key can sign a login: its type and curve can, and nothing limits it.

    Only for a well-formed entry (:func:`_well_formed`).
    """
    kty = key["kty"]
    if kty not in _SIGNING_KEY_TYPES and not (
        kty == "OKP" and key.get("crv") in _SIGNING_OKP_CURVES
    ):
        return False
    ops = key.get("key_ops")
    return (
        key.get("use") in (None, _SIGNING_USE)
        and (ops is None or bool(_SIGNING_OPS.intersection(ops)))
        and (key.get("alg") is None or key["alg"] in _SIGNING_ALGS)
    )


def _read_key(key: object) -> bytes | None:
    """The public key of one entry in DER form.

    ``None`` when the entry is not well formed or holds no readable key.
    """
    from authlib.jose import JsonWebKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    if not _well_formed(key):
        return None
    try:
        public = JsonWebKey.import_key(key).get_public_key()
        return bytes(public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo))
    except Exception:  # any key that does not load is unreadable
        return None


def _key_set(jwks: object) -> _KeySet | None:
    """The readable signing keys of a public key list, and whether every entry was readable.

    Every entry is read first: an entry that is not well formed, has no key,
    or has a key that does not load makes the list incomplete, whatever its
    ``use`` says. A key is
    its key id and the loaded public key written out again in DER, so another
    encoding of the same key is the same key. Then a key that cannot sign a
    login is left out. ``None`` unless the list has at least one entry.
    """
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list) or not keys:
        return None
    found: set[tuple[str, bytes]] = set()
    complete = True
    for key in keys:
        public = _read_key(key)
        if public is None:
            complete = False
        elif isinstance(key, dict) and _can_sign(key):
            found.add((key["kid"], public))
    return found, complete


def _key_list_realm(url: str) -> str | None:
    """The realm of a standard Keycloak key list address.

    It is the path part right before ``/protocol/openid-connect/certs``, after
    a part ``realms``. So a base path with a part ``realms``, and a realm with
    the name ``realms``, are read right. ``None`` for any other address.
    """
    segments = [unquote(part) for part in urlsplit(url).path.split("/") if part]
    if len(segments) < 5 or tuple(segments[-3:]) != _KEY_LIST_TAIL or segments[-5] != "realms":
        return None
    return segments[-4]


async def _own_login_keys(settings: Settings) -> tuple[str | None, _KeySet | None]:
    """The keys of MEHO's own login realm, read fresh from MEHO's own login address.

    Also the realm the discovery document names: the one of the key list
    address, else the one of the issuer it names.
    """
    from meho_backplane.auth.jwt import _http_get_json

    discovery = await _http_get_json(
        f"{settings.keycloak_discovery_base}/.well-known/openid-configuration"
    )
    jwks_uri, issuer = discovery.get("jwks_uri"), discovery.get("issuer")
    if not isinstance(jwks_uri, str) or not jwks_uri:
        return None, None
    realm = _key_list_realm(jwks_uri)
    if realm is None and isinstance(issuer, str):
        realm = realm_from_url(issuer)
    return realm, _key_set(await _http_get_json(jwks_uri))


class _BracketedHost:
    """*target* with its bare IPv6 address written in the URL form ``[address]``."""

    def __init__(self, target: Any, host: str) -> None:
        self._target = target
        self.host = host

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _url_ready(target: Any) -> Any:
    """*target*, with a bare IPv6 host in brackets so it fits into a URL."""
    host = getattr(target, "host", None)
    try:
        address = ipaddress.ip_address(host) if isinstance(host, str) else None
    except ValueError:
        return target
    if isinstance(address, ipaddress.IPv6Address):
        return _BracketedHost(target, f"[{host}]")
    return target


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
        base = KeycloakConnector()._base_url(_url_ready(target))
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
    target = _url_ready(target)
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
    except Exception as exc:  # a failed read proves nothing
        if _is_refusal(exc):
            raise
        _log.info("login_keys_path_unknown", path=path or "/", error=type(exc).__name__)
        return "unknown"
    if status == _NOT_FOUND:
        return "other" if body == _NO_SUCH_REALM else "absent"
    found = _key_set(body) if status == _OK else None
    if found is None:
        return "unknown"
    if own[0] & found[0]:
        return "same"
    return "other" if found[1] else "unknown"


def _combined(verdicts: list[_PathVerdict], own_complete: bool) -> LoginKeysAnswer:
    """Any ``same`` wins.

    ``other`` needs MEHO's whole own list, and every path to be ``other``
    or ``absent``.
    """
    if "same" in verdicts:
        return "same_login_keys"
    if (
        own_complete
        and "other" in verdicts
        and all(verdict in ("other", "absent") for verdict in verdicts)
    ):
        return "other_login_keys"
    return "not_checked"


async def _meho_side() -> tuple[str, _KeySet] | None:
    """MEHO's own login realm and its key list, read fresh; ``None`` when MEHO has none.

    The realm is the one in the issuer address, else the one the discovery
    document names, else the one in ``keycloak_admin_url``. A block refusal
    is raised.
    """
    settings = read_settings()
    if settings is None:
        return None
    try:
        discovered, own = await _own_login_keys(settings)
    except Exception as exc:  # an unread own list proves nothing
        if _is_refusal(exc):
            raise
        _log.info("login_keys_not_checked", error=type(exc).__name__)
        return None
    realm = realm_from_url(str(settings.keycloak_issuer_url)) or discovered
    if realm is None and settings.keycloak_admin_url:
        realm = realm_from_url(settings.keycloak_admin_url)
    if realm is None or not own or not own[0]:
        return None
    return realm, own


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
    return _combined(verdicts, own[1])
