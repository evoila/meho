# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Console routes that check no role carry the platform-admin role note too.

A platform admin may work in a tenant where they have no role group. There
every audit row of their requests carries ``tenant_role_source:
platform_admin``. The console writes that check a role get the note from
their token check (``test_platform_admin_role_source_audit.py``). The routes
here check no role. They get the note from the session dependency, which
reads what the session's last token check showed.

The tests drive the real app with a made-up platform admin login, the way a
person uses the console:

* The person signs in to tenant A, where they have a role group.
* They switch to tenant C, where they have none.
* They use one of the routes. Every audit row of that request carries the
  note, in both audit modes.

The same person in tenant A, and a person who is not a platform admin, get
no note. One more test starts in tenant C with no kept token check (the
first request after a restart).

The last test runs two requests in a row. A route that checks the role
refreshes the aged-out token, and the sign-in server now gives the person
another role group in tenant C. The next route that checks no role names the
source of the new token, not the one the session kept for the old token.

One more test uses two tabs of one session. Tab 2 switches the tenant while
the form body of a write in tab 1 is still on its way. The rows of tab 1
keep the note of the tenant tab 1 works in.
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import timedelta
from typing import Any

import httpx
import httpx2
import pytest
import respx
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, Tenant
from meho_backplane.main import app
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, revalidation
from meho_backplane.ui.auth import flow as oauth_flow
from meho_backplane.ui.auth.revalidation import reset_read_revalidation_cache_for_testing
from meho_backplane.ui.auth.session_ref import session_ref
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.web_push.endpoints import check_subscription
from meho_backplane.web_push.keys import new_private_key, reset_key_cache_for_testing
from meho_backplane.web_push.recipients import LoginFacts
from meho_backplane.web_push.store import save_subscription
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_platform_admin_role_source_audit import (
    _ENTRY_A_ADMINS,
    _SUB,
    _TENANT_A,
    _TENANT_C,
    INSIDE,
    OUTSIDE,
    PLAIN,
    Login,
    _all_rows,
    _audit_mode,
    _noted,
    _reset,
    _run,
    _token,
)

_PUSH_ENDPOINT = "https://fcm.googleapis.com/fcm/send/browser-one"
_TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", f"{ISSUER.replace('/realms/', '/admin/realms/')}")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", "made-up-admin-secret")
    monkeypatch.setenv("MCP_CLIENT_PER_TOOL_KIND", "true")
    monkeypatch.setenv("WEB_PUSH_ENABLED", "true")
    monkeypatch.setenv("WEB_PUSH_VAPID_PRIVATE_KEY", new_private_key())
    _reset()
    reset_key_cache_for_testing()
    yield
    _reset()
    reset_key_cache_for_testing()


@pytest.fixture
def key() -> Iterator[Any]:
    """An RSA keypair whose public half the mocked JWKS endpoint serves.

    The Keycloak admin login fails (401), so a tool sign-out writes its
    failed row without a call to a real Keycloak.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        rsa_key = make_rsa_keypair("console-routes-role-source-kid")
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(rsa_key))
        mock.post(_TOKEN_URL).mock(return_value=httpx.Response(401))
        yield rsa_key


def _seed_tenants() -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for tenant_id, slug in ((_TENANT_A, "team-a"), (_TENANT_C, "team-c")):
                session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    _run(_do())


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _seed_push(login: Login) -> str:
    """Store one browser of *login*; return the stored row's id."""
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    checked = check_subscription(
        endpoint=_PUSH_ENDPOINT, p256dh=_b64url(point), auth=_b64url(os.urandom(16))
    )

    async def _do() -> str:
        from sqlalchemy import select

        from meho_backplane.web_push.models import PushSubscription

        async with get_sessionmaker()() as session, session.begin():
            await save_subscription(
                session,
                operator_sub=login.sub,
                tenant_id=login.tenant_id,
                subscription=checked,
                facts=LoginFacts(tenant_role=None),
            )
            row_id = await session.scalar(
                select(PushSubscription.id).where(PushSubscription.endpoint == _PUSH_ENDPOINT)
            )
            return str(row_id)

    return _run(_do())


def _seed_session(
    access_token: str, sub: str, tenant_id: uuid.UUID, *, signed_in: bool
) -> uuid.UUID:
    """A session row. *signed_in* keeps what the login's token check showed."""

    async def _do() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=sub,
                tenant_id=tenant_id,
                access_token=access_token,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
                tenant_chosen=True,
                can_switch_tenant=True,
                tenant_admin=True if signed_in else None,
            )
            return uuid.UUID(str(decrypted.id))

    return _run(_do())


class Console:
    """A console session of *login*, in the tenant *login* works in."""

    def __init__(self, key: Any, login: Login, *, after_restart: bool = False) -> None:
        self.login = login
        token = _token(key, login)
        # A second session of the same person, for the two revoke routes.
        self.other_session = _seed_session(token, login.sub, _TENANT_A, signed_in=True)
        if after_restart:
            session_id = _seed_session(token, login.sub, login.tenant_id, signed_in=False)
            reset_read_revalidation_cache_for_testing()
        else:
            # Signed in to tenant A, like the login callback.
            session_id = _seed_session(token, login.sub, _TENANT_A, signed_in=True)
        self.client = TestClient(app, follow_redirects=False)
        self.client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
        csrf = mint_csrf_token(str(session_id))
        self.client.cookies.set(CSRF_COOKIE_NAME, csrf)
        self.headers = {"X-CSRF-Token": csrf, "HX-Request": "true"}
        if not after_restart and login.tenant_id != _TENANT_A:
            switched = self.post("/ui/tenant/switch", {"tenant": str(login.tenant_id)})
            assert switched.status_code == 303, switched.text

    def post(self, path: str, data: dict[str, str]) -> Any:
        return self.client.post(path, data=data, headers=self.headers)


def _revoke_others(console: Console) -> Any:
    return console.post("/ui/account/sessions/revoke-others", {})


def _revoke_one(console: Console) -> Any:
    ref = session_ref(console.other_session)
    return console.post("/ui/account/sessions/revoke", {"session_ref": ref})


def _tool_sign_out(console: Console) -> Any:
    return console.post("/ui/account/tools/sign-out", {"tool": "claude-desktop"})


def _push_status(console: Console) -> Any:
    _seed_push(console.login)
    return console.post("/ui/account/push/status", {"endpoint": _PUSH_ENDPOINT})


def _push_remove(console: Console) -> Any:
    row_id = _seed_push(console.login)
    return console.post("/ui/account/push/remove", {"subscription_id": row_id})


def _push_unsubscribe(console: Console) -> Any:
    _seed_push(console.login)
    return console.post("/ui/account/push/unsubscribe", {"endpoint": _PUSH_ENDPOINT})


def _memory_preview(console: Console) -> Any:
    return console.post("/ui/memory/preview", {"body": "**hello**"})


_ROUTES: dict[str, Callable[[Console], Any]] = {
    "sessions-revoke-others": _revoke_others,
    "sessions-revoke": _revoke_one,
    "tools-sign-out": _tool_sign_out,
    "push-status": _push_status,
    "push-remove": _push_remove,
    "push-unsubscribe": _push_unsubscribe,
    "memory-preview": _memory_preview,
}

#: With the wrapper rows retired, a preview is a routine request: it leaves
#: no audit row at all (its request usage event records it).
_NO_ROW_WHEN_RETIRED = {"memory-preview"}


def _route_rows(console: Console, route: str) -> list[AuditLog]:
    before = {row.id for row in _all_rows()}
    response = _ROUTES[route](console)
    assert response.status_code == 200, (response.status_code, response.text)
    return [row for row in _all_rows() if row.id not in before]


def _assert_rows(rows: list[AuditLog], login: Login, *, route: str, retired: bool) -> None:
    if retired and route in _NO_ROW_WHEN_RETIRED:
        assert rows == []
        return
    assert rows, "the request left no audit row"
    for row in rows:
        assert row.operator_sub == login.sub, row.payload
        assert row.tenant_id == login.tenant_id, (row.path, row.payload)
    where = [(row.path, (row.payload or {}).get("op_id")) for row in rows]
    if login.expect_note:
        assert all(_noted(row) for row in rows), where
    else:
        assert not any(_noted(row) for row in rows), where


@pytest.mark.parametrize("retired", [False, True], ids=["wrapper-rows", "wrapper-rows-retired"])
@pytest.mark.parametrize(
    "login",
    [OUTSIDE, INSIDE, PLAIN],
    ids=["platform-admin-without-role-group", "platform-admin-in-own-tenant", "plain"],
)
@pytest.mark.parametrize("route", list(_ROUTES))
def test_the_note_follows_where_the_role_came_from(
    monkeypatch: pytest.MonkeyPatch, key: Any, route: str, login: Login, retired: bool
) -> None:
    _audit_mode(monkeypatch, retired=retired)
    _seed_tenants()
    console = Console(key, login)
    rows = _route_rows(console, route)
    _assert_rows(rows, login, route=route, retired=retired)


def test_first_request_after_a_restart_checks_the_token_once_and_has_the_note(
    key: Any,
) -> None:
    _seed_tenants()
    console = Console(key, OUTSIDE, after_restart=True)
    rows = _route_rows(console, "sessions-revoke-others")
    _assert_rows(rows, OUTSIDE, route="sessions-revoke-others", retired=False)


_ENTRY_C_ADMINS = f"{_TENANT_C}:team-c:Admins"


def _admin_token(key: Any, entries: list[str], *, expired: bool = False) -> str:
    """A token of the platform admin with the role groups *entries*."""
    claims: dict[str, Any] = {"meho_tenants": entries}
    if expired:
        now = int(time.time())
        # Past the 30 s leeway of the token check.
        claims.update({"iat": now - 3720, "nbf": now - 3720, "exp": now - 120})
    return mint_token(key, sub=_SUB, platform_admin=True, extra_claims=claims)


def _refresh_gives(monkeypatch: pytest.MonkeyPatch, access_token: str) -> None:
    """The sign-in server answers a token refresh with *access_token*."""

    async def _handle(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == _TOKEN_URL
        assert b"grant_type=refresh_token" in request.content
        return httpx2.Response(
            200,
            json={
                "access_token": access_token,
                "refresh_token": "refresh-token-2",
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    class _Client(oauth_flow.AsyncOAuth2Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx2.MockTransport(_handle)
            super().__init__(*args, **kwargs)

    async def _endpoints() -> oauth_flow.OIDCEndpoints:
        return oauth_flow.OIDCEndpoints(
            issuer=ISSUER,
            authorization_endpoint=f"{ISSUER}/protocol/openid-connect/auth",
            token_endpoint=_TOKEN_URL,
            end_session_endpoint=None,
        )

    monkeypatch.setattr(oauth_flow, "AsyncOAuth2Client", _Client)
    monkeypatch.setattr(oauth_flow, "resolve_oidc_endpoints", _endpoints)


@pytest.mark.parametrize("retired", [False, True], ids=["wrapper-rows", "wrapper-rows-retired"])
@pytest.mark.parametrize(
    ("old_entries", "new_entries"),
    [
        ([_ENTRY_A_ADMINS], [_ENTRY_A_ADMINS, _ENTRY_C_ADMINS]),
        ([_ENTRY_A_ADMINS, _ENTRY_C_ADMINS], [_ENTRY_A_ADMINS]),
    ],
    ids=["gains-role-group", "loses-role-group"],
)
def test_after_a_route_refreshes_the_token_the_next_route_uses_the_new_token(
    monkeypatch: pytest.MonkeyPatch,
    key: Any,
    old_entries: list[str],
    new_entries: list[str],
    retired: bool,
) -> None:
    _audit_mode(monkeypatch, retired=retired)
    _seed_tenants()
    old_note = _ENTRY_C_ADMINS not in old_entries
    new_note = _ENTRY_C_ADMINS not in new_entries
    # The session works in tenant C. Its stored token has aged out since the
    # last request checked it, and that check kept the old token's answer.
    stale = _admin_token(key, old_entries, expired=True)
    session_id = _seed_session(stale, _SUB, _TENANT_C, signed_in=True)
    revalidation._platform_admin_roles[session_id] = (
        _TENANT_C,
        revalidation._token_digest(stale),
        old_note,
    )
    _refresh_gives(monkeypatch, _admin_token(key, new_entries))
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    csrf = mint_csrf_token(str(session_id))
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    headers = {"X-CSRF-Token": csrf, "HX-Request": "true"}

    # A route that checks the role refreshes the token.
    before = {row.id for row in _all_rows()}
    page = client.get("/ui/settings", headers=headers)
    assert page.status_code == 200, (page.status_code, page.text)
    page_rows = [row for row in _all_rows() if row.id not in before]
    assert all(_noted(row) is new_note for row in page_rows), [r.payload for r in page_rows]

    # Right after, routes that check no role name the source of the new token.
    for path, data in (
        ("/ui/account/sessions/revoke-others", {}),
        ("/ui/account/tools/sign-out", {"tool": "claude-desktop"}),
    ):
        before = {row.id for row in _all_rows()}
        response = client.post(path, data=data, headers=headers)
        assert response.status_code == 200, (path, response.status_code, response.text)
        rows = [row for row in _all_rows() if row.id not in before]
        assert rows, path
        assert all(row.tenant_id == _TENANT_C for row in rows), path
        assert all(_noted(row) is new_note for row in rows), (path, [r.payload for r in rows])


@pytest.mark.parametrize("retired", [False, True], ids=["wrapper-rows", "wrapper-rows-retired"])
@pytest.mark.parametrize(
    "login",
    [OUTSIDE, INSIDE],
    ids=["platform-admin-without-role-group", "platform-admin-in-own-tenant"],
)
@pytest.mark.parametrize("two_tabs", [False, True], ids=["one-tab", "two-tabs"])
def test_a_tenant_switch_in_another_tab_keeps_the_note_of_a_waiting_write(
    monkeypatch: pytest.MonkeyPatch, key: Any, login: Login, retired: bool, two_tabs: bool
) -> None:
    _audit_mode(monkeypatch, retired=retired)
    _seed_tenants()
    console = Console(key, login)
    other_tenant = _TENANT_A if login.tenant_id == _TENANT_C else _TENANT_C
    reached = asyncio.Event()
    go = asyncio.Event()

    async def _slow_body() -> AsyncIterator[bytes]:
        # The route asks for the form body after the session middleware ran.
        reached.set()
        await go.wait()
        yield b"tool=claude-desktop"

    async def _do() -> int:
        transport = httpx.ASGITransport(app=app)
        cookies = dict(console.client.cookies.items())
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://testserver", cookies=cookies
            ) as tab_1,
            httpx.AsyncClient(
                transport=transport, base_url="http://testserver", cookies=cookies
            ) as tab_2,
        ):
            headers = {**console.headers, "Content-Type": "application/x-www-form-urlencoded"}
            write = asyncio.create_task(
                tab_1.post("/ui/account/tools/sign-out", content=_slow_body(), headers=headers)
            )
            await reached.wait()
            if two_tabs:
                switched = await tab_2.post(
                    "/ui/tenant/switch",
                    data={"tenant": str(other_tenant)},
                    headers=console.headers,
                )
                assert switched.status_code == 303, switched.text
                page = await tab_2.get("/ui/account")
                assert page.status_code == 200, page.text
            go.set()
            return (await write).status_code

    before = {row.id for row in _all_rows()}
    assert _run(_do()) == 200
    rows = [
        row
        for row in _all_rows()
        if row.id not in before and row.path not in {"/ui/tenant/switch", "/ui/account"}
    ]
    _assert_rows(rows, login, route="tools-sign-out", retired=retired)
