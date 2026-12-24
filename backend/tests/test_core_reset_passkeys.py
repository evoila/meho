# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``meho-host reset-second-factor --passkeys`` in the core pod (#6232).

A person lost a passkey, for example with a phone. The reset removes every
passkey of that person in Keycloak (saved answers) and in MEHO (the test
database), signs the person out, and writes the audit rows. It touches no
other person, no password and no one-time code. When Keycloak fails, the
approval passkeys in MEHO go all the same, and the command still fails.
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth import webauthn_service as svc
from meho_backplane.auth.webauthn_models import WebAuthnCredential
from meho_backplane.core import reset_second_factor as rsf
from meho_backplane.core.keycloak_api import RealmStageError, Reply
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, WebSession
from meho_backplane.settings import get_settings
from tests._webauthn_soft_authenticator import SoftAuthenticator
from tests.test_core_reset_second_factor import (
    _CODES,
    _CREDS,
    _ID,
    _OTP,
    _PASSWORD,
    _SECRET,
    _TENANT,
    _USER,
    _USERS,
    FakeAdmin,
)

_OTHER_TENANT = uuid.UUID("99999999-2222-4333-8444-555555555555")
_SOMEONE_ELSE = "7f1d2c3b-0000-4000-8000-00000000000a"
_BINDING = "b" * 64
_ORIGIN = "https://meho.test"
_LOGOUT = ("POST", f"{_USER}/logout")
_GROUPS = ("GET", f"{_USER}/groups")
_PASSKEY = {"id": "cred-passkey", "type": "webauthn-passwordless", "userLabel": "iPhone"}
_SECOND_STEP = {"id": "cred-second", "type": "webauthn"}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", _ORIGIN)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _admin(credentials: list[dict[str, Any]] | None = None) -> FakeAdmin:
    admin = FakeAdmin(
        [_PASSWORD, _OTP, _CODES, _PASSKEY, _SECOND_STEP] if credentials is None else credentials
    )
    admin.replies[_LOGOUT] = Reply(204, None)
    return admin


async def _run(admin: FakeAdmin, user: str = "admin") -> int:
    args = argparse.Namespace(user=user, by="alice", host="meho-node-1", passkeys=True)
    return await rsf._run(admin, args, _SECRET, "meho-admin")


async def _add_passkey(
    device: SoftAuthenticator, *, tenant_id: uuid.UUID = _TENANT, user_sub: str = _ID
) -> uuid.UUID:
    async with get_sessionmaker()() as db:
        options = await svc.begin_registration(
            db, tenant_id=tenant_id, user_sub=user_sub, user_name="someone"
        )
        row = await svc.finish_registration(
            db,
            tenant_id=tenant_id,
            user_sub=user_sub,
            credential_json=json.dumps(device.register(options, origin=_ORIGIN)),
            label="phone",
        )
        return row.id


async def _touch(device: SoftAuthenticator, *, user_sub: str = _ID) -> WebAuthnCredential:
    async with get_sessionmaker()() as db:
        options = await svc.begin_assertion(
            db, tenant_id=_TENANT, user_sub=user_sub, binding_hash=_BINDING
        )
        return await svc.verify_assertion(
            db,
            tenant_id=_TENANT,
            user_sub=user_sub,
            credential_json=json.dumps(device.assertion(options, origin=_ORIGIN)),
            binding_hash=_BINDING,
        )


async def _add_session(*, tenant_id: uuid.UUID = _TENANT, user_sub: str = _ID) -> uuid.UUID:
    async with get_sessionmaker()() as db, db.begin():
        row = WebSession(
            id=uuid.uuid4(),
            operator_sub=user_sub,
            tenant_id=tenant_id,
            access_token=b"made-up",
            refresh_token=b"made-up",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        db.add(row)
        return row.id


async def _revoked(model: type[Any]) -> dict[uuid.UUID, bool]:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(model))).scalars()
        return {row.id: row.revoked_at is not None for row in rows}


async def _reset_rows() -> dict[uuid.UUID | None, AuditLog]:
    async with get_sessionmaker()() as db:
        rows = await db.execute(select(AuditLog).where(AuditLog.path == rsf.AUDIT_PATH))
        return {row.tenant_id: row for row in rows.scalars()}


async def test_removes_only_the_passkeys_in_keycloak_and_signs_the_person_out(
    capfd: pytest.CaptureFixture[str],
) -> None:
    admin = _admin()

    assert await _run(admin) == rsf.EXIT_DONE

    # No password, no one-time code, no recovery codes, no new-login action.
    assert admin.writes() == [
        ("DELETE", f"{_CREDS}/cred-passkey"),
        ("DELETE", f"{_CREDS}/cred-second"),
        _LOGOUT,
    ]
    out = capfd.readouterr()
    assert "[ok]   removed a sign-in passkey of admin" in out.out
    assert "[ok]   signed admin out of Keycloak on every device" in out.out
    assert "alice on meho-node-1 reset the passkeys of admin" in out.out
    assert _SECRET not in out.out + out.err
    row = (await _reset_rows())[_TENANT]
    assert row.status_code == 200
    assert row.payload["removed_credentials"] == ["webauthn-passwordless", "webauthn"]
    assert row.payload["required_actions_set"] == []
    assert row.payload["signed_out"] is True
    assert row.payload["result"] == "ok"
    assert _SECRET not in str(row.payload)


async def test_the_lost_passkey_approves_nothing_any_more_and_a_new_one_does() -> None:
    lost, new, theirs = SoftAuthenticator(), SoftAuthenticator(), SoftAuthenticator()
    await _add_passkey(lost)
    await _add_passkey(theirs, user_sub=_SOMEONE_ELSE)
    await _touch(lost)

    assert await _run(_admin()) == rsf.EXIT_DONE

    with pytest.raises(svc.PasskeyRefusedError):
        await _touch(lost)
    added = await _add_passkey(new)
    assert (await _touch(new)).id == added
    # The lost passkey stays refused next to the new one.
    with pytest.raises(svc.PasskeyRefusedError):
        await _touch(lost)
    # The other person's passkey still works.
    await _touch(theirs, user_sub=_SOMEONE_ELSE)


async def test_every_tenant_is_cleaned_and_sees_only_its_own_passkeys(
    capfd: pytest.CaptureFixture[str],
) -> None:
    # The person's groups name only _TENANT; the other tenant has old rows.
    here = await _add_passkey(SoftAuthenticator())
    there = await _add_passkey(SoftAuthenticator(), tenant_id=_OTHER_TENANT)
    theirs = await _add_passkey(
        SoftAuthenticator(), tenant_id=_OTHER_TENANT, user_sub=_SOMEONE_ELSE
    )
    session_there = await _add_session(tenant_id=_OTHER_TENANT)
    session_theirs = await _add_session(tenant_id=_OTHER_TENANT, user_sub=_SOMEONE_ELSE)

    assert await _run(_admin()) == rsf.EXIT_DONE

    assert await _revoked(WebAuthnCredential) == {here: True, there: True, theirs: False}
    assert await _revoked(WebSession) == {session_there: True, session_theirs: False}
    rows = await _reset_rows()
    assert set(rows) == {_TENANT, _OTHER_TENANT}
    assert rows[_TENANT].payload["removed_approval_passkeys"] == [str(here)]
    assert rows[_TENANT].payload["ended_console_sessions"] == 0
    assert rows[_OTHER_TENANT].payload["removed_approval_passkeys"] == [str(there)]
    assert rows[_OTHER_TENANT].payload["ended_console_sessions"] == 1
    assert (
        "removed 2 approval passkey(s) and ended 1 console session(s) of admin in MEHO"
        in capfd.readouterr().out
    )


@pytest.mark.parametrize(
    ("failing", "answer", "text"),
    [
        (("GET", _CREDS), Reply(500, None), "Keycloak answered HTTP 500"),
        (("GET", _CREDS), Reply(200, None), "the answer is not a list"),
        (("GET", _CREDS), Reply(200, [_PASSKEY, "odd"]), "an entry has no type"),
        (("GET", _CREDS), Reply(200, [_PASSKEY, None]), "an entry has no type"),
        (("GET", _CREDS), Reply(200, [_PASSKEY, {"id": "x"}]), "an entry has no type"),
        (("GET", _CREDS), Reply(200, [_PASSKEY, {"id": "x", "type": 7}]), "an entry has no type"),
        (
            ("GET", _CREDS),
            Reply(200, [_PASSKEY, {"type": "webauthn"}]),
            "the entry of a second-step passkey has no id",
        ),
        (
            ("GET", _CREDS),
            Reply(200, [_SECOND_STEP, {"id": "", "type": "webauthn-passwordless"}]),
            "the entry of a sign-in passkey has no id",
        ),
        (
            ("GET", _CREDS),
            Reply(200, [_SECOND_STEP, {"id": 7, "type": "webauthn-passwordless"}]),
            "the entry of a sign-in passkey has no id",
        ),
        (("DELETE", f"{_CREDS}/cred-passkey"), Reply(403, None), "Keycloak answered HTTP 403"),
        (_LOGOUT, Reply(403, None), "cannot sign out admin: Keycloak answered HTTP 403"),
        (_LOGOUT, RealmStageError("Keycloak request failed: ReadTimeout"), "ReadTimeout"),
    ],
)
async def test_a_keycloak_failure_fails_the_run_but_the_approval_passkeys_go(
    failing: tuple[str, str],
    answer: Reply | Exception,
    text: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    lost = await _add_passkey(SoftAuthenticator())
    session = await _add_session()
    admin = _admin()
    admin.replies[failing] = answer

    assert await _run(admin) == rsf.EXIT_FAILED

    assert await _revoked(WebAuthnCredential) == {lost: True}
    assert await _revoked(WebSession) == {session: True}
    out = capfd.readouterr()
    assert text in out.err
    assert "run the command again" in out.err
    assert "Nothing was changed" not in out.out + out.err
    assert "[ok]   signed admin out" not in out.out
    assert "had no passkey" not in out.out
    assert _SECRET not in out.out + out.err
    if failing == ("GET", _CREDS):
        # An answer with one unreadable entry deletes nothing in Keycloak.
        assert admin.writes() == []
    row = (await _reset_rows())[_TENANT]
    assert row.status_code == 500
    assert row.payload["result"] == "error"
    assert row.payload["signed_out"] is False
    assert row.payload["removed_approval_passkeys"] == [str(lost)]
    lost_reply = isinstance(answer, Exception)
    assert row.payload["maybe_changed"] == (["signed_out"] if lost_reply else [])
    assert ("a device may still be signed in" in out.out) is lost_reply


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (Reply(500, None), "Keycloak answered HTTP 500"),
        (Reply(403, None), "Keycloak answered HTTP 403"),
        (RealmStageError("Keycloak request failed: ReadTimeout"), "ReadTimeout"),
        (Reply(200, None), "the answer is not readable"),
        (Reply(200, ["odd"]), "the answer is not readable"),
        (Reply(200, [{"attributes": "odd"}]), "the answer is not readable"),
        (Reply(200, [{"attributes": {"meho_tenant": "odd"}}]), "the answer is not readable"),
    ],
)
async def test_unreadable_groups_fail_the_run_but_the_approval_passkeys_go(
    answer: Reply | Exception, text: str, capfd: pytest.CaptureFixture[str]
) -> None:
    # MEHO's own rows name the tenants, because Keycloak does not.
    here = await _add_passkey(SoftAuthenticator())
    theirs = await _add_passkey(SoftAuthenticator(), user_sub=_SOMEONE_ELSE)
    session_there = await _add_session(tenant_id=_OTHER_TENANT)
    session_theirs = await _add_session(tenant_id=_OTHER_TENANT, user_sub=_SOMEONE_ELSE)
    admin = _admin()
    admin.replies[_GROUPS] = answer

    assert await _run(admin) == rsf.EXIT_FAILED

    assert admin.writes() == []
    assert await _revoked(WebAuthnCredential) == {here: True, theirs: False}
    assert await _revoked(WebSession) == {session_there: True, session_theirs: False}
    out = capfd.readouterr()
    assert "cannot read the groups of admin" in out.err
    assert text in out.err
    assert "run the command again" in out.err
    assert "Nothing was changed" not in out.out + out.err
    assert "had no passkey" not in out.out
    assert _SECRET not in out.out + out.err
    rows = await _reset_rows()
    assert set(rows) == {_TENANT, _OTHER_TENANT}
    for row in rows.values():
        assert row.status_code == 500
        assert row.payload["result"] == "error"
        assert row.payload["signed_out"] is False
        assert row.payload["removed_credentials"] == []
        assert _SECRET not in str(row.payload)
    assert rows[_TENANT].payload["removed_approval_passkeys"] == [str(here)]
    assert rows[_OTHER_TENANT].payload["removed_approval_passkeys"] == []
    assert rows[_OTHER_TENANT].payload["ended_console_sessions"] == 1


async def test_unreadable_groups_and_no_database_change_nothing(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    async def down() -> None:
        raise OSError("connection refused")

    passkey = await _add_passkey(SoftAuthenticator())
    monkeypatch.setattr(rsf, "_check_database", down)
    admin = _admin()
    admin.replies[_GROUPS] = Reply(500, None)

    assert await _run(admin) == rsf.EXIT_FAILED

    assert admin.writes() == []
    assert await _revoked(WebAuthnCredential) == {passkey: False}
    assert "Nothing was changed." in capfd.readouterr().err


async def test_no_audit_row_means_the_approval_passkeys_stay_and_the_run_fails(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    passkey = await _add_passkey(SoftAuthenticator())
    session = await _add_session()

    def broken(**_: Any) -> AuditLog:
        raise RuntimeError("disk full")

    monkeypatch.setattr(rsf, "AuditLog", broken)

    assert await _run(_admin()) == rsf.EXIT_FAILED

    assert await _revoked(WebAuthnCredential) == {passkey: False}
    assert await _revoked(WebSession) == {session: False}
    out = capfd.readouterr()
    assert "MEHO may still have the approval passkeys." in out.err
    assert "in MEHO" not in out.out


async def test_unknown_user_changes_nothing(capfd: pytest.CaptureFixture[str]) -> None:
    passkey = await _add_passkey(SoftAuthenticator())
    admin = _admin()
    admin.replies[("GET", _USERS)] = Reply(200, [])

    assert await _run(admin, user="nobody") == rsf.EXIT_FAILED

    assert admin.writes() == []
    assert await _revoked(WebAuthnCredential) == {passkey: False}
    assert "Nothing was changed." in capfd.readouterr().err
    assert await _reset_rows() == {}


async def test_a_second_run_is_safe(capfd: pytest.CaptureFixture[str]) -> None:
    await _add_passkey(SoftAuthenticator())
    assert await _run(_admin()) == rsf.EXIT_DONE
    capfd.readouterr()

    assert await _run(_admin([_PASSWORD, _OTP])) == rsf.EXIT_DONE

    out = capfd.readouterr().out
    assert "[note] admin had no passkey in Keycloak." in out
    assert "removed 0 approval passkey(s)" in out


async def test_the_plain_reset_leaves_the_passkeys() -> None:
    passkey = await _add_passkey(SoftAuthenticator())
    session = await _add_session()
    admin = _admin()
    args = argparse.Namespace(user="admin", by="alice", host="meho-node-1", passkeys=False)

    assert await rsf._run(admin, args, _SECRET, "meho-admin") == rsf.EXIT_DONE

    assert ("DELETE", f"{_CREDS}/cred-passkey") not in admin.writes()
    assert _LOGOUT not in admin.writes()
    assert await _revoked(WebAuthnCredential) == {passkey: False}
    assert await _revoked(WebSession) == {session: False}
    assert "removed_approval_passkeys" not in (await _reset_rows())[_TENANT].payload
