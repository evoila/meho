# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Is a Keycloak target MEHO's own login system, under another name or address?

A second name or address of MEHO's own Keycloak (an IP, another DNS name)
does not match MEHO's login address, so :func:`~meho_backplane.targets.high_risk.meho_own_reason`
does not find it. This module finds it by its login keys:

* MEHO reads the public key list of its own login realm from its own login
  address (the list MEHO uses to check a login token).
* MEHO reads the public key list of the realm with the same name from the
  target, at the target's address, with the target's TLS settings. Both
  lists are public: no credential is sent.
* A key in both lists (the same key id and the same key) means the same
  login system.

:func:`same_login_keys` gives ``True`` (same keys), ``False`` (the realm is
missing on the target, or no key is the same) or ``None`` (MEHO could not
check). :func:`check_login_keys` stores the answer on a target row: ``True``
sets the ``meho`` mark, ``True`` and ``False`` set ``login_keys_checked_at``,
and ``None`` changes nothing, so the target still counts as high risk
(:func:`~meho_backplane.targets.high_risk.is_high_risk`).

The check runs at register, at a change of the target's address, and at a
probe. It never runs inside a call decision.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

import structlog

from meho_backplane.targets.high_risk import SOURCE_MEHO, is_keycloak
from meho_backplane.targets.keycloak_realm_warnings import realm_from_url

if TYPE_CHECKING:
    from meho_backplane.db.models import Target as TargetORM

__all__ = [
    "LOGIN_KEY_FIELDS",
    "LoginKeysResult",
    "check_login_keys",
    "login_keys_moved",
    "same_login_keys",
]

_log = structlog.get_logger(__name__)

#: The result a probe's audit row names.
LoginKeysResult = Literal["same_login_keys", "other_login_keys", "not_checked"]

#: A change of one of these target fields resets the check and runs it again.
LOGIN_KEY_FIELDS: Final = frozenset({"product", "host", "port", "fqdn", "tls_server_name"})

#: The public parts of a key, per key type. Two keys are the same when their
#: key id, type and these parts are the same.
_PUBLIC_PARTS: Final[dict[str, tuple[str, ...]]] = {
    "RSA": ("n", "e"),
    "EC": ("crv", "x", "y"),
    "OKP": ("crv", "x"),
}

_NOT_FOUND: Final = 404
_OK: Final = 200


def _key_set(jwks: object) -> set[tuple[str, ...]]:
    """The keys of a public key list, each as its key id, type and public parts.

    A key without a key id, with an unknown type or a missing part is left
    out: it can never count as the same key.
    """
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    found: set[tuple[str, ...]] = set()
    for key in keys if isinstance(keys, list) else ():
        if not isinstance(key, dict):
            continue
        kid, kty = key.get("kid"), key.get("kty")
        if not isinstance(kid, str) or not kid or not isinstance(kty, str):
            continue
        values = [key.get(name) for name in _PUBLIC_PARTS.get(kty, ())]
        texts = [value for value in values if isinstance(value, str) and value]
        if texts and len(texts) == len(values):
            found.add((kid, kty, *texts))
    return found


def _own_login_realm() -> str | None:
    """The realm of MEHO's own login address, or ``None`` when MEHO has none."""
    from meho_backplane.targets.high_risk import read_settings

    settings = read_settings()
    if settings is None:
        return None
    return realm_from_url(str(settings.keycloak_issuer_url))


async def _own_login_keys() -> set[tuple[str, ...]]:
    """The keys of MEHO's own login realm, read from MEHO's own login address."""
    from meho_backplane.auth.jwt import _fetch_jwks

    return _key_set(await _fetch_jwks())


async def _target_key_list(target: Any, realm: str) -> tuple[int, object]:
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
            f"/realms/{quote_segment(realm)}/protocol/openid-connect/certs",
            extensions=connector._request_extensions(target),
        )
    if response.status_code != _OK:
        return response.status_code, None
    return response.status_code, json.loads(response.content)


async def same_login_keys(target: Any) -> bool | None:
    """Whether *target* serves a login key of MEHO's own login realm.

    ``True``: a key is in both lists. ``False``: the target has no realm of
    that name (404), or no key is the same. ``None``: MEHO could not check
    (MEHO has no login realm or cannot read its own keys, the target cannot
    be reached, or it gives another answer).
    """
    realm = _own_login_realm()
    if realm is None:
        return None
    try:
        own = await _own_login_keys()
        if not own:
            return None
        status, body = await _target_key_list(target, realm)
    except Exception as exc:
        _log.info(
            "login_keys_not_checked",
            target_id=str(getattr(target, "id", "")),
            error=type(exc).__name__,
        )
        return None
    if status == _NOT_FOUND:
        return False
    if status != _OK or not isinstance(body, dict) or not isinstance(body.get("keys"), list):
        return None
    return bool(own & _key_set(body))


def login_keys_moved(row: Any, updates: Mapping[str, Any]) -> bool:
    """Whether the change *updates* gives *row* another value of a :data:`LOGIN_KEY_FIELDS` field.

    Read before the change is applied to *row*.
    """
    return any(
        name in updates and updates[name] != getattr(row, name, None) for name in LOGIN_KEY_FIELDS
    )


async def check_login_keys(row: TargetORM, *, again: bool = False) -> LoginKeysResult | None:
    """Run :func:`same_login_keys` on a Keycloak target *row* and store the answer.

    ``None`` for a target of another product: nothing runs. With *again*
    (after an address change) the old answer is cleared first: a check of
    the old address says nothing about the new one. A ``meho`` mark set
    here never goes away.
    """
    if again:
        row.login_keys_checked_at = None
    if not is_keycloak(row):
        return None
    same = await same_login_keys(row)
    if same is None:
        return "not_checked"
    row.login_keys_checked_at = datetime.now(UTC)
    if not same:
        return "other_login_keys"
    row.high_risk = True
    row.high_risk_source = SOURCE_MEHO
    return "same_login_keys"
