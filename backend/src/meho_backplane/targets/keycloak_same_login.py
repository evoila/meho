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
  login system. A key counts only when it is well formed and loads.

The check fails closed (:func:`same_login_keys`, :func:`_path_verdict`).
``True`` sets the ``meho`` mark. ``False`` stores the address and the time.
A Keycloak target counts as high risk unless both are set and the address
is its address now (:func:`~meho_backplane.targets.high_risk.is_high_risk`).

The check runs at register, at a change of the target's address, and at a
probe. It never runs inside a call decision.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

import structlog

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.targets.high_risk import is_keycloak, meho_mark, read_settings
from meho_backplane.targets.keycloak_realm_warnings import realm_from_url

if TYPE_CHECKING:
    from meho_backplane.db.models import Target as TargetORM

__all__ = [
    "LoginKeysResult",
    "check_login_keys",
    "login_address",
    "probe_login_keys",
    "require_probe_check",
    "same_login_keys",
]

_log = structlog.get_logger(__name__)

#: The result a probe's audit row names.
LoginKeysResult = Literal["same_login_keys", "other_login_keys", "not_checked"]
PathVerdict = Literal["same", "other", "absent", "unknown"]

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

_BASE64URL: Final = re.compile(r"[A-Za-z0-9_-]+")

#: Keycloak's own answer (with a 404) for a realm it does not have.
_NO_SUCH_REALM: Final = {"error": "Realm does not exist"}

_TARGET_CHANGED: Final = "The target changed while the probe started. Run the probe again."

_NOT_FOUND: Final = 404
_OK: Final = 200

#: The target whose probe check ran in this request (:func:`probe_login_keys`).
_checked_for: ContextVar[tuple[uuid.UUID, int | None] | None] = ContextVar(
    "login_keys_checked_for", default=None
)


def _key_set(jwks: object) -> tuple[set[tuple[str, bytes]], bool] | None:
    """The readable keys of a public key list, and whether every entry was readable.

    A key is its key id and the loaded public key written out again in one
    fixed form (DER), so another encoding of the same key is the same key.
    ``None`` unless the list has at least one entry.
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
        except Exception:
            continue
        readable += 1
    return found, readable == len(keys)


async def _own_login_keys() -> tuple[set[tuple[str, bytes]], bool] | None:
    """The keys of MEHO's own login realm, read fresh from MEHO's own login address."""
    from meho_backplane.auth.jwt import _http_get_json, _resolve_jwks_uri
    from meho_backplane.settings import get_settings

    return _key_set(await _http_get_json(await _resolve_jwks_uri(get_settings())))


def login_address(target: Any) -> str | None:
    """The full address the check reads for *target*: base address and TLS server name.

    ``None`` when MEHO cannot build it, and for a target of another product.
    """
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector

    extras = getattr(target, "extras", None)
    scheme = extras.get("scheme", "https") if isinstance(extras, dict) else "https"
    if not is_keycloak(target) or scheme not in ("http", "https"):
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
    try:
        return response.status_code, json.loads(response.content)
    except ValueError:
        return response.status_code, None


async def _path_verdict(
    target: Any, realm: str, path: str, own: tuple[set[Any], bool]
) -> PathVerdict:
    """The verdict of one path. A block refusal is raised; every other error is ``unknown``."""
    try:
        status, body = await _target_key_list(target, realm, path)
    except PrincipalBlockedStepError:
        raise
    except Exception as exc:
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


def _combined(verdicts: Sequence[PathVerdict]) -> bool | None:
    """Any ``same``: ``True``. Any ``other``, with only ``other`` or ``absent``: ``False``."""
    if "same" in verdicts:
        return True
    if "other" in verdicts and all(verdict in ("other", "absent") for verdict in verdicts):
        return False
    return None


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
    except Exception as exc:
        _log.info("login_keys_not_checked", error=type(exc).__name__)
        return None
    if not own:
        return None
    return _combined([await _path_verdict(target, realm, path, own) for path in _KEY_LIST_PATHS])


def _result(same: bool | None) -> LoginKeysResult:
    if same is None:
        return "not_checked"
    return "same_login_keys" if same else "other_login_keys"


async def check_login_keys(row: TargetORM) -> LoginKeysResult | None:
    """Run :func:`same_login_keys` on *row* and store the answer in the caller's request.

    For register and a change: the result rides with the row or address it
    is for. The change raises the check number, so a running probe cannot store.
    """
    row.login_keys_other_address = None
    row.login_keys_checked_at = None
    if not is_keycloak(row):
        return None
    address = login_address(row)
    same = await same_login_keys(row)
    if same is True:
        row.high_risk, row.high_risk_source = meho_mark(row.high_risk, row.high_risk_source)
    elif same is False:
        row.login_keys_other_address = address
        row.login_keys_checked_at = datetime.now(UTC)
    return _result(same)


async def probe_login_keys(
    row: TargetORM, refusal: Callable[[Any], Awaitable[str | None]] | None = None
) -> LoginKeysResult | None:
    """The key check of a probe in own committed steps, run right after the permission check.

    Start (clear, new check number), then the mark, or the address and time
    only while the number is still this one. A failed start ends with a 503.
    Before it clears or contacts anything, it stops with a 409 when the locked
    row is no live Keycloak target any more or *refusal* now refuses it.
    """
    from fastapi import HTTPException
    from sqlalchemy import update

    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Target

    _checked_for.set((row.id, None))
    if not is_keycloak(row):
        return None
    structlog.contextvars.bind_contextvars(audit_login_keys=_result(None))
    try:
        async with get_sessionmaker()() as session, session.begin():
            now = await session.get(Target, row.id, with_for_update=True)
            live = now is not None and now.deleted_at is None and is_keycloak(now)
            if not live or (refusal is not None and await refusal(now) is not None):
                raise HTTPException(status_code=409, detail=_TARGET_CHANGED)
            assert now is not None
            now.login_keys_other_address = None
            now.login_keys_checked_at = None
            now.login_keys_check_number += 1
            mine = now.login_keys_check_number
    except HTTPException:
        raise
    except Exception as exc:
        detail = "MEHO could not start the login key check, so the probe proved nothing."
        raise HTTPException(status_code=503, detail=detail) from exc
    _checked_for.set((row.id, mine))
    address = login_address(now)
    same = await same_login_keys(now)
    found = update(Target).where(Target.id == row.id)
    if same is False:
        found = found.where(Target.login_keys_check_number == mine)
        stored = {"login_keys_other_address": address, "login_keys_checked_at": datetime.now(UTC)}
        found = found.values(**stored)
    if same is not None:
        async with get_sessionmaker()() as session, session.begin():
            if same is True:
                # A direct UPDATE: the mark is the probe's own write here.
                held = await session.get(Target, row.id, with_for_update=True)
                mark = (
                    meho_mark(held.high_risk, held.high_risk_source)
                    if held
                    else meho_mark(False, None)
                )
                found = found.values(high_risk=mark[0], high_risk_source=mark[1])
            await session.execute(found)
    result = _result(same)
    structlog.contextvars.bind_contextvars(audit_login_keys=result)
    return result


async def live_probe_row(session: Any, row: Any) -> TargetORM:
    """The live row, loaded and locked again after the key check; each probe path goes on with it.

    A 404 when the target is gone; the 409 unless the key check counts for
    it (:func:`require_probe_check`). Nothing of the earlier copy is used.
    """
    from fastapi import HTTPException

    from meho_backplane.targets.resolver import resolve_target_by_id

    live = await resolve_target_by_id(session, row.tenant_id, row.id, for_update=True)
    if live is None:
        raise HTTPException(status_code=404, detail=f"target {row.name!r} not found")
    require_probe_check(live)
    return live


def require_probe_check(row: Any) -> None:
    """Refuse *row* unless it is the row state :func:`probe_login_keys` checked.

    A probe that wrote a check number goes on only when the row carries that
    number, whatever its product is now. A Keycloak row needs a written
    number. Else the probe stops with the 409.
    """
    from fastapi import HTTPException

    checked = _checked_for.get()
    wrote = checked[1] if checked is not None and checked[0] == row.id else None
    number = getattr(row, "login_keys_check_number", None)
    if (is_keycloak(row) and wrote is None) or (wrote is not None and number != wrote):
        structlog.contextvars.bind_contextvars(audit_login_keys=_result(None))
        raise HTTPException(status_code=409, detail=_TARGET_CHANGED)
