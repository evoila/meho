# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reset the second factor, or the passkeys, of one account (#4746, #6232).

``sudo meho-host reset-second-factor <user>`` runs this module in the core
pod with ``kubectl exec``::

    python -m meho_backplane.core.reset_second_factor --by <linux user> --host <host> -- <user>

It is the way back in for a person of realm ``meho`` who lost the one-time
code app and the recovery codes. It logs in to the Keycloak Admin REST API
as ``meho-admin`` with the client secret the pod already has
(``KEYCLOAK_ADMIN_CLIENT_SECRET``), so the secret never leaves the cluster
and is never printed. Then it:

1. finds the user by exact user name (Keycloak ignores case in user names);
2. checks that it can reach the MEHO database, before it changes anything;
3. deletes the user's credentials of type ``otp`` and
   ``recovery-authn-codes``;
4. adds the required actions ``UPDATE_PASSWORD`` and ``CONFIGURE_TOTP``, so
   the next login asks for a new password and a new code app;
5. writes one ``audit_log`` row for each tenant of the user: the Linux
   user, the host, the Keycloak user, what was removed and the time. The
   rows are written also when step 3 or 4 fails part-way, and they then say
   so. A write whose reply was lost (a timeout) may have worked, so the
   rows list it as such.

With ``--passkeys`` it is the way back for a person who lost a passkey, for
example with a phone. Steps 3 and 4 are then different:

3. delete the user's Keycloak credentials of type ``webauthn-passwordless``
   and ``webauthn``. The password, the one-time code and the recovery codes
   stay, and the next login asks for nothing new;
4. end every Keycloak session of the user, so the lost device is signed out.

The approval passkeys that MEHO stores itself are not in Keycloak. So step 5
also removes them, in every tenant, and ends the person's console sessions,
in the transaction of the audit rows. It does so also when step 3 or 4
failed, or when Keycloak did not give the user's groups (steps 3 and 4 are
then left out): a lost device must not go on approving because Keycloak
fails. Only the login and step 1 must work, because MEHO knows the person by
the Keycloak user id.

Exit code ``0`` when all is done and the audit rows are written. Exit code
``3`` on any failure, after one ``[FAIL]`` line; ``meho-host`` turns it into
its own exit code 1. Exit code ``2`` for a wrong command line. See
docs/codebase/linux-server-meho-host.md.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.webauthn_models import WebAuthnCredential
from meho_backplane.core.keycloak_api import REALM, Admin, HttpAdmin, RealmStageError
from meho_backplane.db.engine import dispose_engine, get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog, WebSession
from meho_backplane.memory.audit import INTERNAL_METHOD
from meho_backplane.settings import get_settings

__all__ = [
    "AUDIT_PATH",
    "EXIT_DONE",
    "EXIT_FAILED",
    "NEXT_LOGIN_ACTIONS",
    "OPERATOR_SUB",
    "PASSKEY_TYPES",
    "SECOND_FACTOR_TYPES",
    "Reset",
    "main",
    "reset_second_factor",
    "write_audit_rows",
]

EXIT_DONE = 0
EXIT_FAILED = 3
#: The credential types of the second factor: the one-time code and the
#: recovery codes (Keycloak 26.3 and later).
SECOND_FACTOR_TYPES = ("otp", "recovery-authn-codes")
#: The credential types of a passkey: the one that replaces the password, and
#: the one that is only a second step.
PASSKEY_TYPES = ("webauthn-passwordless", "webauthn")
_TYPE_WORDS = {
    "otp": "the one-time code",
    "recovery-authn-codes": "the recovery codes",
    "webauthn-passwordless": "a sign-in passkey",
    "webauthn": "a second-step passkey",
}
NEXT_LOGIN_ACTIONS = ("UPDATE_PASSWORD", "CONFIGURE_TOTP")
OPERATOR_SUB = "system:meho-host"
AUDIT_PATH = "meho-host.reset-second-factor"
_USERS = f"/admin/realms/{REALM}/users"
_HTTP_TIMEOUT_S = 10.0


class ResetError(Exception):
    """A failure, as one plain sentence with no secret in it."""


@dataclass
class Reset:
    """What one run found and changed. The audit row is made from it."""

    username: str
    user_id: str = ""
    #: ``--passkeys``: remove the passkeys, not the one-time code.
    passkeys: bool = False
    tenant_ids: list[uuid.UUID] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    required_actions: list[str] = field(default_factory=list)
    #: Writes whose reply was lost: a credential type, ``required_actions`` or
    #: ``signed_out``. Keycloak may have done them.
    uncertain: list[str] = field(default_factory=list)
    #: Only with ``passkeys``: Keycloak ended the user's sessions.
    signed_out: bool = False
    #: Only with ``passkeys``, set when the audit rows are committed.
    approval_passkeys_removed: int = 0
    console_sessions_ended: int = 0
    error: str = ""

    @property
    def changed(self) -> bool:
        """True when Keycloak did or may have done a write."""
        return bool(self.removed or self.required_actions or self.uncertain or self.signed_out)


def _say(line: str) -> None:
    print(line, flush=True)


def _fail(problem: str, fix: str) -> int:
    print(f"[FAIL] {problem} Fix: {fix}", file=sys.stderr, flush=True)
    return EXIT_FAILED


async def _get(admin: Admin, path: str, what: str, **params: str) -> Any:
    try:
        reply = await admin.call("GET", path, params=params or None)
    except RealmStageError as exc:
        raise ResetError(f"{what}: {exc}") from None
    if reply.status != 200:
        raise ResetError(f"{what}: Keycloak answered HTTP {reply.status}")
    return reply.data


async def find_user(admin: Admin, username: str) -> dict[str, Any] | None:
    """The full user with this user name, or ``None`` when there is none."""
    found = await _get(
        admin, _USERS, f"cannot look up user {username}", username=username, exact="true"
    )
    if not isinstance(found, list):
        raise ResetError(f"cannot look up user {username}: the answer is not a list")
    wanted = username.strip().lower()
    users = [
        u for u in found if isinstance(u, dict) and str(u.get("username", "")).lower() == wanted
    ]
    if not users:
        return None
    if len(users) > 1 or not users[0].get("id"):
        raise ResetError(f"Keycloak gave no single user for the name {username}")
    path = f"{_USERS}/{quote(str(users[0]['id']), safe='')}"
    user = await _get(admin, path, f"cannot read user {username}")
    if not isinstance(user, dict) or user.get("id") != users[0]["id"]:
        raise ResetError(f"cannot read user {username}: the answer is not that user")
    return user


async def _tenants_of(admin: Admin, user_path: str, username: str) -> list[uuid.UUID]:
    """The tenants of the user's groups (``meho_tenant`` is ``<uuid>:<name>:<role>``).

    An answer of another shape is a failure, not "no tenants": the audit row
    of a tenant would then be missing. Only a key that is absent or null
    counts as empty; ``""``, ``0`` or ``false`` is a wrong shape.
    """
    groups = await _get(
        admin,
        f"{user_path}/groups",
        f"cannot read the groups of {username}",
        briefRepresentation="false",
    )
    unreadable = ResetError(f"cannot read the groups of {username}: the answer is not readable")
    if not isinstance(groups, list):
        raise unreadable
    tenants: set[uuid.UUID] = set()
    for group in groups:
        if not isinstance(group, dict):
            raise unreadable
        attributes = group.get("attributes")
        if attributes is None:
            continue
        if not isinstance(attributes, dict):
            raise unreadable
        values = attributes.get("meho_tenant")
        if values is None:
            continue
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise unreadable
        for value in values:
            try:
                tenants.add(uuid.UUID(value.split(":", 1)[0]))
            except ValueError:
                continue
    return sorted(tenants)


def _credentials_to_remove(
    credentials: Any, username: str, kinds: tuple[str, ...]
) -> list[tuple[str, str]]:
    """The ``(type, id)`` of each credential of *kinds* in Keycloak's answer.

    An entry that MEHO cannot read is a failure. It may be a passkey, so to
    skip it would report a reset that did not remove everything.
    """
    problem = f"cannot read the credentials of {username}"
    if not isinstance(credentials, list):
        raise ResetError(f"{problem}: the answer is not a list")
    found: list[tuple[str, str]] = []
    for credential in credentials:
        kind = credential.get("type") if isinstance(credential, dict) else None
        if not isinstance(kind, str) or not kind:
            raise ResetError(f"{problem}: an entry has no type")
        if kind not in kinds:
            continue
        credential_id = credential.get("id")
        if not isinstance(credential_id, str) or not credential_id:
            raise ResetError(f"{problem}: the entry of {_TYPE_WORDS[kind]} has no id")
        found.append((kind, credential_id))
    return found


async def _remove_credentials(
    admin: Admin, user_path: str, result: Reset, kinds: tuple[str, ...]
) -> None:
    """Delete the user's Keycloak credentials of *kinds*; record each in *result*."""
    credentials = await _get(
        admin, f"{user_path}/credentials", f"cannot read the credentials of {result.username}"
    )
    # The whole answer is checked before the first delete.
    for kind, credential_id in _credentials_to_remove(credentials, result.username, kinds):
        try:
            reply = await admin.call(
                "DELETE", f"{user_path}/credentials/{quote(credential_id, safe='')}"
            )
        except RealmStageError as exc:
            result.uncertain.append(kind)
            raise ResetError(f"cannot remove {_TYPE_WORDS[kind]}: {exc}") from None
        if reply.status not in (204, 404):
            raise ResetError(
                f"cannot remove {_TYPE_WORDS[kind]}: Keycloak answered HTTP {reply.status}"
            )
        if reply.status == 204:
            result.removed.append(kind)


async def _sign_out(admin: Admin, user_path: str, result: Reset) -> None:
    """End every Keycloak session of the user, so a lost device is signed out."""
    try:
        reply = await admin.call("POST", f"{user_path}/logout")
    except RealmStageError as exc:
        result.uncertain.append("signed_out")
        raise ResetError(f"cannot sign out {result.username}: {exc}") from None
    if reply.status != 204:
        raise ResetError(
            f"cannot sign out {result.username}: Keycloak answered HTTP {reply.status}"
        )
    result.signed_out = True


async def _change(admin: Admin, user: dict[str, Any], result: Reset) -> None:
    """Do steps 3 and 4 of the module docstring; record each step in *result*."""
    user_path = f"{_USERS}/{quote(result.user_id, safe='')}"
    if result.passkeys:
        await _remove_credentials(admin, user_path, result, PASSKEY_TYPES)
        await _sign_out(admin, user_path, result)
        return
    await _remove_credentials(admin, user_path, result, SECOND_FACTOR_TYPES)
    current = [str(a) for a in user.get("requiredActions") or []]
    wanted = current + [a for a in NEXT_LOGIN_ACTIONS if a not in current]
    # PUT replaces the whole list, so the user read above goes back with the new list.
    try:
        reply = await admin.call("PUT", user_path, json={**user, "requiredActions": wanted})
    except RealmStageError as exc:
        result.uncertain.append("required_actions")
        raise ResetError(f"cannot set what the next login asks for: {exc}") from None
    if reply.status != 204:
        raise ResetError(
            f"cannot set what the next login asks for: Keycloak answered HTTP {reply.status}"
        )
    result.required_actions = list(NEXT_LOGIN_ACTIONS)


async def reset_second_factor(
    admin: Admin,
    username: str,
    *,
    check_database: Callable[[], Awaitable[None]],
    passkeys: bool = False,
) -> Reset | None:
    """Do steps 1 to 4 of the module docstring. ``None`` when the user is unknown.

    A failure in step 3 or 4 is kept in :attr:`Reset.error`, so the caller
    still writes the audit row of what changed. With *passkeys*, a failure to
    read the groups is kept there too. Keycloak is then not changed, because
    not every tenant would get its row, but the caller still removes the
    approval passkeys in MEHO.
    """
    user = await find_user(admin, username)
    if user is None:
        return None
    result = Reset(
        username=str(user.get("username") or username),
        user_id=str(user["id"]),
        passkeys=passkeys,
    )
    user_path = f"{_USERS}/{quote(result.user_id, safe='')}"
    try:
        result.tenant_ids = await _tenants_of(admin, user_path, result.username)
    except ResetError as exc:
        if not passkeys:
            raise
        result.error = str(exc)
    try:
        await check_database()
    except Exception as exc:
        raise ResetError(
            "cannot reach the MEHO database, so no audit row could be written: "
            f"{type(exc).__name__}"
        ) from None
    if result.error:
        return result
    try:
        await _change(admin, user, result)
    except ResetError as exc:
        result.error = str(exc)
    return result


async def _check_database() -> None:
    async with get_sessionmaker()() as session:
        await session.execute(text("SELECT 1"))


async def _remove_in_meho(
    session: AsyncSession, user_id: str, now: datetime
) -> tuple[dict[uuid.UUID, list[str]], Counter[uuid.UUID]]:
    """Remove the person's approval passkeys and end their console sessions.

    In every tenant: the person lost the device, not a tenant. Returns the
    ids of the removed passkeys and the number of ended sessions, by tenant.
    The caller commits.
    """
    passkeys: dict[uuid.UUID, list[str]] = defaultdict(list)
    credentials = await session.scalars(
        select(WebAuthnCredential)
        .where(WebAuthnCredential.user_sub == user_id, WebAuthnCredential.revoked_at.is_(None))
        .order_by(WebAuthnCredential.created_at, WebAuthnCredential.id)
        .with_for_update()
    )
    for credential in credentials:
        credential.revoked_at = now
        passkeys[credential.tenant_id].append(str(credential.id))
    sessions: Counter[uuid.UUID] = Counter()
    web_sessions = await session.scalars(
        select(WebSession)
        .where(WebSession.operator_sub == user_id, WebSession.revoked_at.is_(None))
        .order_by(WebSession.id)
        .with_for_update()
    )
    for web_session in web_sessions:
        web_session.revoked_at = now
        sessions[web_session.tenant_id] += 1
    return passkeys, sessions


async def write_audit_rows(
    result: Reset, *, by: str, host: str, duration_ms: float
) -> list[uuid.UUID]:
    """Commit the audit rows of a run that changed something, in one transaction.

    One row for each tenant of the user, so the audit query of each tenant
    finds the reset. A user in no tenant gets one row without a tenant.

    With ``--passkeys`` the same transaction removes the approval passkeys
    and ends the console sessions (:func:`_remove_in_meho`), so neither
    lands without its row. A tenant that had one of them gets a row too,
    also when the user left it, and each row names only its own passkeys.
    """
    occurred_at = datetime.now(UTC)
    payload = {
        "op_id": AUDIT_PATH,
        "linux_user": by,
        "host": host,
        "keycloak_user": result.username,
        "keycloak_user_id": result.user_id,
        "removed_credentials": result.removed,
        "required_actions_set": result.required_actions,
        "maybe_changed": result.uncertain,
        "result": "error" if result.error else "ok",
        **({"error": result.error} if result.error else {}),
    }
    audit_ids: list[uuid.UUID] = []
    async with get_sessionmaker()() as session:
        passkeys: dict[uuid.UUID, list[str]] = {}
        sessions: Counter[uuid.UUID] = Counter()
        if result.passkeys:
            passkeys, sessions = await _remove_in_meho(session, result.user_id, occurred_at)
        found = {*result.tenant_ids, *passkeys, *sessions}
        tenants: list[uuid.UUID | None] = [*sorted(found)] or [None]
        for tenant_id in tenants:
            in_meho: dict[str, Any] = {}
            if result.passkeys:
                in_meho = {
                    "passkeys": True,
                    "signed_out": result.signed_out,
                    "removed_approval_passkeys": passkeys.get(tenant_id, []) if tenant_id else [],
                    "ended_console_sessions": sessions[tenant_id] if tenant_id else 0,
                }
            audit_ids.append(uuid.uuid4())
            session.add(
                AuditLog(
                    id=audit_ids[-1],
                    event_class=AuditEventClass.OPERATION_EXECUTION,
                    audit_query=False,
                    occurred_at=occurred_at,
                    operator_sub=OPERATOR_SUB,
                    tenant_id=tenant_id,
                    method=INTERNAL_METHOD,
                    path=AUDIT_PATH,
                    status_code=500 if result.error else 200,
                    duration_ms=Decimal(str(round(duration_ms, 3))),
                    payload={**payload, **in_meho},
                )
            )
        await session.commit()
    result.approval_passkeys_removed = sum(len(ids) for ids in passkeys.values())
    result.console_sessions_ended = sessions.total()
    return audit_ids


def _report(result: Reset) -> None:
    for kind in PASSKEY_TYPES if result.passkeys else SECOND_FACTOR_TYPES:
        if kind in result.removed:
            _say(f"[ok]   removed {_TYPE_WORDS[kind]} of {result.username}")
        if kind in result.uncertain:
            _say(
                f"[warn] Keycloak did not answer the removal of {_TYPE_WORDS[kind]} of "
                f"{result.username}, so it may be removed"
            )
    if result.passkeys:
        if not result.removed and not result.uncertain and not result.error:
            _say(f"[note] {result.username} had no passkey in Keycloak.")
        if result.signed_out:
            _say(f"[ok]   signed {result.username} out of Keycloak on every device")
        if "signed_out" in result.uncertain:
            _say(
                f"[warn] Keycloak did not answer the sign-out of {result.username}, "
                "so a device may still be signed in"
            )
        return
    if not result.removed and not result.uncertain:
        _say(f"[note] {result.username} had no one-time code and no recovery codes.")
    if result.required_actions:
        _say(
            f"[ok]   the next login of {result.username} asks for a new password and a new "
            "one-time code app, and gives twelve new recovery codes"
        )
    if "required_actions" in result.uncertain:
        _say(
            "[warn] Keycloak did not answer the change of what the next login of "
            f"{result.username} asks for, so it may be changed"
        )


def _report_in_meho(result: Reset) -> None:
    """Say what the committed transaction removed in MEHO itself."""
    if not result.passkeys:
        return
    _say(
        f"[ok]   removed {result.approval_passkeys_removed} approval passkey(s) and ended "
        f"{result.console_sessions_ended} console session(s) of {result.username} in MEHO"
    )


async def _run(admin: Admin, args: argparse.Namespace, secret: str, client_id: str) -> int:
    started = time.monotonic()
    try:
        if not await admin.login(REALM, client_id, secret):
            return _fail(
                f"Keycloak refused the login of {client_id}. Nothing was changed.", _SUPPORT
            )
        result = await reset_second_factor(
            admin, args.user, check_database=_check_database, passkeys=args.passkeys
        )
    except (ResetError, RealmStageError) as exc:
        return _fail(f"{exc}. Nothing was changed.", _SUPPORT)
    if result is None:
        return _fail(
            f"there is no user {args.user} in realm {REALM}. Nothing was changed.",
            "check the user name, for example in the Keycloak admin console, "
            "and run the command again.",
        )
    if not result.changed and not result.passkeys:
        return _fail(f"{result.error}. Nothing was changed.", _SUPPORT)
    _report(result)
    try:
        audit_ids = await write_audit_rows(
            result, by=args.by, host=args.host, duration_ms=(time.monotonic() - started) * 1000
        )
    except Exception as exc:
        still_there = " MEHO may still have the approval passkeys." if result.passkeys else ""
        return _fail(
            "the changes above were made or may have been made, but the audit row could not "
            f"be written ({type(exc).__name__}).{still_there}",
            f"run the command again, so the audit holds the reset. Then {_SUPPORT}",
        )
    _report_in_meho(result)
    what = "passkeys" if result.passkeys else "second factor"
    rows = "audit row" if len(audit_ids) == 1 else "audit rows (one per tenant)"
    _say(
        f"[ok]   wrote {rows} {', '.join(str(i) for i in audit_ids)}: {args.by} on "
        f"{args.host} reset the {what} of {result.username}"
    )
    if result.error:
        return _fail(
            f"{result.error}. The audit row lists what was changed and what may have changed.",
            f"run the command again. If it fails again, {_SUPPORT}",
        )
    return EXIT_DONE


_SUPPORT = "run 'meho-host support-bundle' and send the file to support."


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    suffix = f"/admin/realms/{REALM}"
    admin_url = settings.keycloak_admin_url.rstrip("/")
    secret = settings.keycloak_admin_client_secret.get_secret_value()
    if not admin_url.endswith(suffix) or not secret or not settings.keycloak_admin_client_id:
        return _fail(
            f"the MEHO core has no Keycloak admin login for realm {REALM}. Nothing was changed.",
            _SUPPORT,
        )
    try:
        async with httpx.AsyncClient(
            base_url=admin_url[: -len(suffix)], timeout=_HTTP_TIMEOUT_S
        ) as http:
            return await _run(HttpAdmin(http), args, secret, settings.keycloak_admin_client_id)
    finally:
        await dispose_engine()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m meho_backplane.core.reset_second_factor")
    parser.add_argument("--by", required=True, help="the Linux user who ran meho-host")
    parser.add_argument("--host", required=True, help="the host name of the machine")
    parser.add_argument(
        "--passkeys",
        action="store_true",
        help="remove the passkeys and sign the person out; the one-time code stays",
    )
    parser.add_argument("user", help="the user name in realm meho")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if not args.user.strip():
        print("the user name is empty", file=sys.stderr)
        return 2
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
