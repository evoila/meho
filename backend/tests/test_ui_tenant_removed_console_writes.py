# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A console request of a person whose token does not list the tenant goes to the tenant picker.

A person works in tenant C. Another route stored a new token for the
session, and that token lists only tenant A. On the next console request
the session middleware checks the new token. It moves the session to the
only tenant left and does not run the request:

* a page load gets a ``303`` to the tenant picker;
* an htmx request gets ``204`` with ``HX-Redirect`` to the picker;
* a caller that asks for JSON gets ``409`` with ``{"detail": "tenant_removed"}``.

The tests walk the console writes that check no role, with and without a
form field. None of them leaves an audit row.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, WebSession
from meho_backplane.main import app
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import rotate_refresh
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.web_push.keys import new_private_key, reset_key_cache_for_testing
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
    _TENANT_A,
    _TENANT_C,
    Login,
    _all_rows,
    _audit_mode,
    _reset,
    _run,
)
from tests.test_platform_admin_role_source_console_routes import (
    _ROUTES,
    _TOKEN_URL,
    _seed_session,
    _seed_tenants,
)

_SUB = "person-two-tenants"
_ENTRY_C_OPERATORS = f"{_TENANT_C}:team-c:Operators"
_PICKER = "/ui/tenant?notice=removed"

#: The person works in tenant C, a tenant the new token does not list.
_PERSON = Login(_SUB, False, _TENANT_C, expect_note=False)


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
    monkeypatch.setenv("WEB_PUSH_ENABLED", "true")
    monkeypatch.setenv("WEB_PUSH_VAPID_PRIVATE_KEY", new_private_key())
    _reset()
    reset_key_cache_for_testing()
    # Wrapper rows on: every one of the writes leaves a row when it runs.
    _audit_mode(monkeypatch, retired=False)
    yield
    _reset()
    reset_key_cache_for_testing()


@pytest.fixture
def key() -> Iterator[Any]:
    """An RSA keypair whose public half the mocked JWKS endpoint serves."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        rsa_key = make_rsa_keypair("tenant-removed-console-writes-kid")
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(rsa_key))
        mock.post(_TOKEN_URL).mock(return_value=httpx.Response(401))
        yield rsa_key


def _token(key: Any, entries: list[str]) -> str:
    return mint_token(key, sub=_SUB, extra_claims={"meho_tenants": entries})


class _RemovedConsole:
    """A console session in tenant C whose stored token now lists only tenant A.

    It has the fields the route helpers of the role note tests use.
    """

    def __init__(self, key: Any, headers: dict[str, str]) -> None:
        self.login = _PERSON
        token = _token(key, [_ENTRY_A_ADMINS, _ENTRY_C_OPERATORS])
        self.other_session = _seed_session(token, _SUB, _TENANT_A, signed_in=True)
        self.session_id = _seed_session(token, _SUB, _TENANT_C, signed_in=True)
        self.client = TestClient(app, follow_redirects=False)
        self.client.cookies.set(SESSION_COOKIE_NAME, str(self.session_id))
        csrf = mint_csrf_token(str(self.session_id))
        self.client.cookies.set(CSRF_COOKIE_NAME, csrf)
        self.headers = {"X-CSRF-Token": csrf, **headers}
        self._store_token(_token(key, [_ENTRY_A_ADMINS]))

    def _store_token(self, access_token: str) -> None:
        """Store a new token on the row, as a token refresh of another route does."""

        async def _do() -> None:
            async with get_sessionmaker()() as session, session.begin():
                await rotate_refresh(
                    session,
                    self.session_id,
                    presented_refresh="refresh-token-plaintext",
                    new_access_token=access_token,
                    new_refresh_token="refresh-token-plaintext-2",
                )

        _run(_do())

    def post(self, path: str, data: dict[str, str]) -> Any:
        return self.client.post(path, data=data, headers=self.headers)

    def assert_moved_to_the_only_tenant_left(self) -> None:
        async def _do() -> WebSession:
            async with get_sessionmaker()() as session:
                row = await session.get(WebSession, self.session_id)
                assert row is not None
                return row

        row = _run(_do())
        assert (row.tenant_id, row.tenant_chosen, row.can_switch_tenant) == (_TENANT_A, True, False)


def _new_rows(before: set[Any]) -> list[AuditLog]:
    return [row for row in _all_rows() if row.id not in before]


_HTMX = {"HX-Request": "true"}
_PAGE = {"Accept": "text/html,application/xhtml+xml"}


@pytest.mark.parametrize("route", list(_ROUTES))
@pytest.mark.parametrize("caller", ["htmx", "page"])
def test_a_console_write_of_a_person_whose_token_lacks_the_tenant_goes_to_the_picker(
    key: Any, route: str, caller: str
) -> None:
    _seed_tenants()
    console = _RemovedConsole(key, _HTMX if caller == "htmx" else _PAGE)
    before = {row.id for row in _all_rows()}

    response = _ROUTES[route](console)

    if caller == "htmx":
        assert response.status_code == 204, (response.status_code, response.text)
        assert response.headers["hx-redirect"] == _PICKER
    else:
        assert response.status_code == 303, (response.status_code, response.text)
        assert response.headers["location"] == _PICKER
    assert _new_rows(before) == []
    console.assert_moved_to_the_only_tenant_left()


@pytest.mark.parametrize("caller", ["htmx", "page"])
def test_a_page_load_of_a_person_whose_token_lacks_the_tenant_goes_to_the_picker(
    key: Any, caller: str
) -> None:
    _seed_tenants()
    console = _RemovedConsole(key, _HTMX if caller == "htmx" else _PAGE)

    response = console.client.get("/ui/account", headers=console.headers)

    if caller == "htmx":
        assert response.status_code == 204
        assert response.headers["hx-redirect"] == _PICKER
    else:
        assert response.status_code == 303
        assert response.headers["location"] == _PICKER
    console.assert_moved_to_the_only_tenant_left()
    picker = console.client.get(_PICKER)
    assert "the tenant you worked in" in picker.text


@pytest.mark.parametrize("accept", ["application/json", "*/*", None], ids=["json", "any", "none"])
@pytest.mark.parametrize("route", ["sessions-revoke-others", "tools-sign-out"])
def test_a_json_caller_whose_token_lacks_the_tenant_gets_409(
    key: Any, route: str, accept: str | None
) -> None:
    _seed_tenants()
    console = _RemovedConsole(key, {} if accept is None else {"Accept": accept})
    if accept is None:
        console.client.headers.pop("accept", None)
    before = {row.id for row in _all_rows()}

    response = _ROUTES[route](console)

    assert response.status_code == 409, (response.status_code, response.text)
    assert response.json() == {"detail": "tenant_removed"}
    assert _new_rows(before) == []
    console.assert_moved_to_the_only_tenant_left()
