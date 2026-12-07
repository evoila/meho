# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The passkey touch of a console approve, with ``APPROVAL_PRESENCE_TOUCH=observe`` (#6215).

A console approve of a ``dangerous`` or ``destructive`` request shows the
touch card with the match code, sends the person to Keycloak for the
touch, and comes back. MEHO checks the ID token and writes the result on
the approval's audit row. The sign-in check of today still decides: a
failed touch never blocks the approval.

The tests use a fake Keycloak: the discovery document and the key set come
from respx, and the token endpoint answers with an ID token the test signs.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalPresenceChallenge,
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditLog,
    WebSession,
)
from meho_backplane.features import build_features_block
from meho_backplane.settings import Settings, get_settings
from meho_backplane.ui.auth import flow as oauth_flow
from meho_backplane.ui.auth.routes import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import revoke_session
from meho_backplane.ui.auth.touch_token import TOUCH_OK, check_touch_claims
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from meho_backplane.ui.routes.approvals.touch import TOUCH_RESULT_TEXT
from tests._console_app import console_app, console_app_guard
from tests.conftest import make_rsa_keypair, mint_token, public_jwks
from tests.test_ui_approvals import (
    _HX_HEADERS,
    _REQUESTER_SUB,
    _RESOLVE_OPERATOR,
    _RESUME_DISPATCH,
    _REVIEWER_SUB,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _csrf_token,
    _decision_approval_auth,
    _dispatch_result,
    _operator,
    _request_status,
    _seed_request,
    _seed_session_sync,
    _seed_tenant,
)
from tests.test_ui_auth_flow import _AUTHORIZATION_ENDPOINT, _mock_oidc_metadata

__all__ = ["_bff_env", "console_app_guard"]

_CALLBACK_URI = "https://meho.test/ui/auth/callback"
#: The token check behind the role check of a console route.
_VERIFY_TOKEN = "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh"
_PENDING = ApprovalRequestStatus.PENDING.value
_APPROVED = ApprovalRequestStatus.APPROVED.value


@pytest.fixture(autouse=True)
def _observe(_bff_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", "observe")
    get_settings.cache_clear()


def _seed_touch_request(level: str = "dangerous", tenant_id: uuid.UUID = _TENANT_A) -> uuid.UUID:
    return _seed_request(
        tenant_id=tenant_id,
        principal_sub=_REQUESTER_SUB,
        op_id="vsphere.vm.destroy",
        proposed_effect={
            "op_id": "vsphere.vm.destroy",
            "connector_id": "vsphere-1.x",
            "safety_level": level,
        },
        preview_hash="preview-hash" if level == "destructive" else None,
    )


def _admin(*, sign_in_age: int = 0) -> Operator:
    """The reviewer: an admin, who may approve another person's dangerous or destructive change."""
    return _operator(
        tenant_id=_TENANT_A,
        sub=_REVIEWER_SUB,
        role=TenantRole.TENANT_ADMIN,
        sign_in_age=sign_in_age,
    )


def _client(session_id: uuid.UUID) -> TestClient:
    """A console client over HTTPS (the cookies are ``Secure``), signed in as *session_id*."""
    client = TestClient(console_app(), base_url="https://testserver", follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    client.cookies.set(CSRF_COOKIE_NAME, _csrf_token(session_id))
    return client


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _challenges() -> list[ApprovalPresenceChallenge]:
    async def _do() -> list[ApprovalPresenceChallenge]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(ApprovalPresenceChallenge).order_by(ApprovalPresenceChallenge.created_at)
            )
            return list(rows.scalars())

    return _run(_do())


def _session_rows() -> list[tuple[uuid.UUID, bytes, bytes]]:
    async def _do() -> list[tuple[uuid.UUID, bytes, bytes]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(WebSession.id, WebSession.access_token, WebSession.refresh_token).order_by(
                    WebSession.id
                )
            )
            return [(row[0], row[1], row[2]) for row in rows]

    return _run(_do())


def _patch_token_endpoint(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | httpx2.Response | Exception
) -> list[httpx2.Request]:
    """Answer the token request of the fake Keycloak with *answer*."""
    calls: list[httpx2.Request] = []

    async def _handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            return answer
        return httpx2.Response(200, json=answer)

    class _TestOAuth2Client(oauth_flow.AsyncOAuth2Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx2.MockTransport(_handle)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(oauth_flow, "AsyncOAuth2Client", _TestOAuth2Client)
    return calls


class _Touch:
    """One touch in progress: the request, the session, the client and the Keycloak query."""

    def __init__(self, *, level: str = "dangerous", sign_in_age: int = 0) -> None:
        _seed_tenant(_TENANT_A, "tenant-a")
        self.key = make_rsa_keypair("test-kid")
        self.rid = _seed_touch_request(level)
        self.session_id = _seed_session_sync(tenant_id=_TENANT_A, operator_sub=_REVIEWER_SUB)
        self.csrf = _csrf_token(self.session_id)
        self.operator = _admin(sign_in_age=sign_in_age)
        self.client = _client(self.session_id)
        self.resume = AsyncMock(return_value=_dispatch_result())
        self.query: dict[str, list[str]] = {}

    @contextmanager
    def signed_in(self) -> Iterator[None]:
        """Sign the console session in as ``self.operator``, also for the role check."""

        async def _verify(decrypted: Any, **_kwargs: Any) -> tuple[Any, Operator]:
            return decrypted, self.operator

        with (
            patch(_RESOLVE_OPERATOR, new_callable=AsyncMock, return_value=self.operator),
            patch(_VERIFY_TOKEN, new=_verify),
        ):
            yield

    def card(self, reason: str = "") -> Any:
        with (
            respx.mock(assert_all_called=False),
            self.signed_in(),
        ):
            return self.client.get(
                f"/ui/approvals/{self.rid}/touch", params={"reason": reason}, headers=_HX_HEADERS
            )

    def start(self, challenge_id: object, reason: str = "checked", *, csrf: bool = True) -> Any:
        headers = dict(_HX_HEADERS)
        if csrf:
            headers[CSRF_HEADER_NAME] = self.csrf
        with (
            respx.mock(assert_all_called=False) as router,
            self.signed_in(),
        ):
            _mock_oidc_metadata(router, jwks=public_jwks(self.key))
            response = self.client.post(
                f"/ui/approvals/{self.rid}/touch/start",
                data={"challenge_id": str(challenge_id), "reason": reason},
                headers=headers,
            )
        location = response.headers.get("HX-Redirect")
        if location:
            self.query = parse_qs(urlparse(location).query)
        return response

    def begin(self, reason: str = "checked") -> ApprovalPresenceChallenge:
        """Open the card and click "Touch to approve"; return the challenge row."""
        assert self.card(reason).status_code == 200
        challenge = _challenges()[-1]
        started = self.start(challenge.id, reason)
        assert started.status_code == 204, started.text
        assert started.headers["HX-Redirect"].startswith(_AUTHORIZATION_ENDPOINT)
        return challenge

    def id_token(self, challenge: ApprovalPresenceChallenge, **changes: Any) -> str:
        """The ID token a good touch gets; *changes* replace or (``None``) drop claims."""
        claims: dict[str, Any] = {
            "nonce": challenge.binding_hash,
            "acr": "meho-touch",
            "amr": ["hwk"],
            "auth_time": int(time.time()),
            "azp": "meho-web",
        }
        key = changes.pop("key", self.key)
        mint: dict[str, Any] = {
            "sub": changes.pop("sub", _REVIEWER_SUB),
            "audience": changes.pop("audience", "meho-web"),
            "expires_in": changes.pop("expires_in", 300),
        }
        claims.update(changes)
        claims = {name: value for name, value in claims.items() if value is not None}
        return mint_token(key, extra_claims=claims, **mint)

    def callback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        answer: dict[str, Any] | httpx2.Response | Exception,
        *,
        query: str | None = None,
        session_cookie: uuid.UUID | None = None,
    ) -> Any:
        """Come back from Keycloak. The session cookie is left out, as a browser does."""
        self.calls = _patch_token_endpoint(monkeypatch, answer)
        self.client.cookies.delete(SESSION_COOKIE_NAME)
        if session_cookie is not None:
            self.client.cookies.set(SESSION_COOKIE_NAME, str(session_cookie))
        state = self.query["state"][0]
        with (
            respx.mock(assert_all_called=False) as router,
            self.signed_in(),
            patch(_RESUME_DISPATCH, self.resume),
        ):
            _mock_oidc_metadata(router, jwks=public_jwks(self.key))
            return self.client.get(f"/ui/auth/callback?{query or f'code=touch-code&state={state}'}")

    def answer(self, id_token: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "access_token": "touch-access-token",
            "refresh_token": "touch-refresh-token",
            "expires_in": 60,
            "token_type": "Bearer",
        }
        if id_token is not None:
            body["id_token"] = id_token
        return body

    def recorded(self) -> object:
        auth = _decision_approval_auth(self.rid)
        assert isinstance(auth, dict)
        return auth.get("presence_observe")


def _match_code(html: str) -> str:
    found = re.search(r'data-testid="approval-touch-match-code">([^<]+)<', html)
    assert found is not None, html
    return found.group(1)


# ---------------------------------------------------------------------------
# The approval window and the touch card
# ---------------------------------------------------------------------------


def _modal(touch: _Touch) -> str:
    with (
        respx.mock(assert_all_called=False),
        touch.signed_in(),
    ):
        response = touch.client.get(f"/ui/approvals/{touch.rid}", headers=_HX_HEADERS)
    assert response.status_code == 200, response.text
    return str(response.text)


@pytest.mark.parametrize("level", ["dangerous", "destructive"])
def test_the_approval_window_sends_these_two_levels_to_the_touch_card(level: str) -> None:
    touch = _Touch(level=level)
    html = _modal(touch)
    assert "You will confirm with your passkey" in html
    assert f'hx-get="/ui/approvals/{touch.rid}/touch"' in html
    assert f'hx-post="/ui/approvals/{touch.rid}/approve"' not in html


@pytest.mark.parametrize("level", ["safe", "caution"])
def test_safe_and_caution_approvals_do_not_change(level: str) -> None:
    touch = _Touch(level=level)
    html = _modal(touch)
    assert "passkey" not in html
    assert f'hx-post="/ui/approvals/{touch.rid}/approve"' in html
    # The card address gives the normal window and makes no challenge.
    card = touch.card()
    assert 'data-testid="approval-touch-card"' not in card.text
    assert f'hx-post="/ui/approvals/{touch.rid}/approve"' in card.text
    assert _challenges() == []


def test_with_the_switch_off_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", "off")
    get_settings.cache_clear()
    touch = _Touch()
    html = _modal(touch)
    assert "passkey touch" not in html
    assert f'hx-post="/ui/approvals/{touch.rid}/approve"' in html
    card = touch.card()
    assert 'data-testid="approval-touch-card"' not in card.text
    assert _challenges() == []


def test_the_card_shows_the_request_and_the_match_code_of_a_new_challenge() -> None:
    touch = _Touch()
    card = touch.card(reason="window agreed")
    assert card.status_code == 200, card.text
    (challenge,) = _challenges()
    assert _match_code(card.text) == challenge.match_code
    assert challenge.approver_sub == _REVIEWER_SUB
    assert challenge.tenant_id == _TENANT_A
    assert challenge.request_ids == [str(touch.rid)]
    assert challenge.channel == "web"
    assert "vsphere.vm.destroy" in card.text
    assert 'data-testid="approval-touch-risk">dangerous<' in card.text
    assert "Touch to approve" in card.text
    assert 'name="reason" value="window agreed"' in card.text


def test_a_person_with_no_passkey_reads_how_to_add_one_and_approves_as_today() -> None:
    touch = _Touch()
    card = touch.card()
    assert "No passkey yet? Add one on" in card.text
    assert 'href="https://keycloak.test/realms/meho/account/"' in card.text
    assert "Approve without a passkey" in card.text
    with (
        respx.mock(assert_all_called=False),
        touch.signed_in(),
        patch(_RESUME_DISPATCH, touch.resume),
    ):
        response = touch.client.post(
            f"/ui/approvals/{touch.rid}/approve",
            data={"reason": "no passkey yet"},
            headers={CSRF_HEADER_NAME: touch.csrf},
        )
    assert response.status_code == 200, response.text
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() is None


def test_the_card_of_a_person_who_may_not_approve_is_the_normal_window() -> None:
    """The requester opens the card address of their own change: no challenge is made."""
    touch = _Touch()
    touch.operator = _operator(tenant_id=_TENANT_A, sub=_REQUESTER_SUB)
    card = touch.card()
    assert 'data-testid="approval-touch-card"' not in card.text
    assert _challenges() == []


def test_the_card_of_an_old_sign_in_is_the_normal_window_with_the_sign_in_link() -> None:
    touch = _Touch(sign_in_age=3600)
    card = touch.card()
    assert 'data-testid="approval-touch-card"' not in card.text
    assert "Sign in to approve" in card.text
    assert _challenges() == []


def test_the_card_of_another_tenants_request_is_404() -> None:
    touch = _Touch()
    _seed_tenant(_TENANT_B, "tenant-b")
    touch.rid = _seed_touch_request(tenant_id=_TENANT_B)
    assert touch.card().status_code == 404
    assert _challenges() == []


def test_the_card_of_a_decided_request_is_the_normal_window() -> None:
    touch = _Touch()
    touch.rid = _seed_request(
        tenant_id=_TENANT_A,
        status_value=_APPROVED,
        proposed_effect={"op_id": "x", "connector_id": "y", "safety_level": "dangerous"},
    )
    card = touch.card()
    assert 'data-testid="approval-touch-card"' not in card.text
    assert _challenges() == []


# ---------------------------------------------------------------------------
# A read-only session: refused on every touch route
# ---------------------------------------------------------------------------


def _reader() -> Operator:
    return _operator(tenant_id=_TENANT_A, sub=_REVIEWER_SUB, role=TenantRole.READ_ONLY)


def test_a_read_only_session_is_refused_on_the_card_and_the_result_page() -> None:
    touch = _Touch()
    touch.operator = _reader()
    card = touch.card()
    assert card.status_code == 403, card.text
    assert card.json() == {"detail": "operator_required"}
    with respx.mock(assert_all_called=False), touch.signed_in():
        page = touch.client.get(f"/ui/approvals/{touch.rid}/touch?touch=ok")
    assert page.status_code == 403, page.text
    assert page.json() == {"detail": "operator_required"}
    assert _challenges() == []


def test_a_read_only_session_is_refused_on_the_touch_routes_of_an_unknown_request() -> None:
    """The role is checked before the request is read: 403, not 404."""
    touch = _Touch()
    touch.operator = _reader()
    touch.rid = uuid.uuid4()
    assert touch.card().status_code == 403
    assert touch.start(uuid.uuid4()).status_code == 403


def test_a_read_only_session_cannot_start_the_touch() -> None:
    touch = _Touch()
    touch.card()
    (challenge,) = _challenges()
    touch.operator = _reader()
    response = touch.start(challenge.id)
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "insufficient_role"
    assert "HX-Redirect" not in response.headers
    assert "set-cookie" not in response.headers


def test_a_callback_of_a_session_that_is_read_only_now_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person lost the operator role after the start: nothing is checked or approved."""
    touch = _Touch()
    challenge = touch.begin()
    touch.operator = _reader()
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert response.status_code == 403, response.text
    assert response.json() == {"detail": "operator_required"}
    assert touch.calls == []
    assert _request_status(touch.rid) == _PENDING
    touch.resume.assert_not_awaited()
    (row,) = _challenges()
    assert row.used_at is None


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.TENANT_ADMIN])
def test_an_operator_and_an_admin_pass_the_role_check_of_the_touch_routes(
    role: TenantRole,
) -> None:
    touch = _Touch()
    touch.operator = _operator(tenant_id=_TENANT_A, sub=_REVIEWER_SUB, role=role)
    assert touch.card().status_code == 200
    with respx.mock(assert_all_called=False), touch.signed_in():
        assert touch.client.get(f"/ui/approvals/{touch.rid}/touch").status_code == 200


# ---------------------------------------------------------------------------
# The start: the request to Keycloak
# ---------------------------------------------------------------------------


def test_the_start_asks_keycloak_for_the_touch_level_with_the_binding_hash_as_nonce() -> None:
    touch = _Touch()
    challenge = touch.begin()
    query = touch.query
    assert query["client_id"] == ["meho-web"]
    assert query["redirect_uri"] == [_CALLBACK_URI]
    assert query["acr_values"] == ["meho-touch"]
    assert query["nonce"] == [challenge.binding_hash]
    assert query["code_challenge_method"] == ["S256"]
    # max_age=0 would ask for the password again, not for the passkey.
    assert "max_age" not in query
    assert "prompt" not in query


def test_the_start_needs_the_csrf_token() -> None:
    touch = _Touch()
    touch.card()
    (challenge,) = _challenges()
    response = touch.start(challenge.id, csrf=False)
    assert response.status_code == 403
    assert "HX-Redirect" not in response.headers


def test_the_start_without_htmx_answers_with_a_redirect() -> None:
    touch = _Touch()
    touch.card()
    (challenge,) = _challenges()
    with (
        respx.mock(assert_all_called=False) as router,
        touch.signed_in(),
    ):
        _mock_oidc_metadata(router, jwks=public_jwks(touch.key))
        response = touch.client.post(
            f"/ui/approvals/{touch.rid}/touch/start",
            data={
                "challenge_id": str(challenge.id),
                "csrf_token": touch.csrf,
                "meho_tenant": str(_TENANT_A),
            },
        )
    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith(_AUTHORIZATION_ENDPOINT)


def _set_challenge(challenge_id: uuid.UUID, **values: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalPresenceChallenge, challenge_id)
            assert row is not None
            for name, value in values.items():
                setattr(row, name, value)

    _run(_do())


@pytest.mark.parametrize(
    "change",
    [
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        {"used_at": datetime.now(UTC)},
        {"approver_sub": "someone-else"},
        {"tenant_id": _TENANT_B},
        {"request_ids": [str(uuid.uuid4())]},
    ],
    ids=["ended", "used", "other-person", "other-tenant", "other-request"],
)
def test_the_start_with_a_challenge_that_cannot_be_used_shows_a_new_card(
    change: dict[str, Any],
) -> None:
    touch = _Touch()
    _seed_tenant(_TENANT_B, "tenant-b")
    first = touch.card()
    (challenge,) = _challenges()
    _set_challenge(challenge.id, **change)
    response = touch.start(challenge.id)
    assert response.status_code == 200, response.text
    assert "HX-Redirect" not in response.headers
    assert "That took too long. Here is a new match code." in response.text
    assert _match_code(response.text) != _match_code(first.text)


def test_the_start_with_an_unknown_challenge_shows_a_new_card() -> None:
    touch = _Touch()
    response = touch.start(uuid.uuid4())
    assert response.status_code == 200
    assert 'data-testid="approval-touch-card"' in response.text


def test_the_start_when_keycloak_cannot_be_reached_keeps_the_way_to_approve() -> None:
    touch = _Touch()
    touch.card()
    (challenge,) = _challenges()
    with (
        respx.mock(assert_all_called=False) as router,
        touch.signed_in(),
    ):
        router.get(url__regex=r".*openid-configuration").respond(503)
        response = touch.client.post(
            f"/ui/approvals/{touch.rid}/touch/start",
            data={"challenge_id": str(challenge.id)},
            headers={**_HX_HEADERS, CSRF_HEADER_NAME: touch.csrf},
        )
    assert response.status_code == 200, response.text
    assert "MEHO could not reach Keycloak for the passkey touch." in response.text
    assert "Approve without a passkey" in response.text
    assert _request_status(touch.rid) == _PENDING


# ---------------------------------------------------------------------------
# The way back: a good touch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["dangerous", "destructive"])
def test_a_good_touch_approves_and_is_recorded_ok(
    monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    touch = _Touch(level=level)
    challenge = touch.begin(reason="window agreed")
    sessions_before = _session_rows()
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))

    assert response.status_code == 302, response.text
    assert response.headers["location"] == f"/ui/approvals/{touch.rid}/touch?touch=ok"
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "ok", "challenge_id": str(challenge.id)}
    touch.resume.assert_awaited_once()
    # The code was swapped with the console client and its one return address.
    (call,) = touch.calls
    assert parse_qs(call.content.decode())["redirect_uri"] == [_CALLBACK_URI]
    # The challenge is used.
    (row,) = _challenges()
    assert row.used_at is not None
    # The sign-in check of today still made the proof.
    auth = _decision_approval_auth(touch.rid)
    assert isinstance(auth, dict)
    assert auth["channel"] == "web"
    assert auth["method"] == "fresh_sign_in"
    assert "presence" not in auth
    assert "binding" not in auth
    # The callback made no session, replaced none, and stored no token.
    assert _session_rows() == sessions_before
    assert SESSION_COOKIE_NAME not in response.headers.get("set-cookie", "")


def test_the_typed_reason_reaches_the_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    touch = _Touch()
    challenge = touch.begin(reason="window agreed")
    touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))

    async def _reason() -> object:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog.payload).where(AuditLog.path == "approval.decision")
            )
            (payload,) = list(rows.scalars())
            return payload.get("reason")

    assert _run(_reason()) == "window agreed"


def test_the_callback_works_when_the_browser_still_sends_the_same_session_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    response = touch.callback(
        monkeypatch, touch.answer(touch.id_token(challenge)), session_cookie=touch.session_id
    )
    assert response.status_code == 302
    assert _request_status(touch.rid) == _APPROVED


# ---------------------------------------------------------------------------
# The way back: each check fails alone, with its own reason, and never blocks
# ---------------------------------------------------------------------------

_OTHER_KEY = make_rsa_keypair("test-kid")

_FAILED_CLAIMS: list[tuple[str, dict[str, Any]]] = [
    ("other_person", {"sub": "someone-else"}),
    ("nonce_mismatch", {"nonce": "0" * 64}),
    ("nonce_mismatch", {"nonce": None}),
    ("auth_time_before_challenge", {"auth_time": int(time.time()) - 3600}),
    ("auth_time_before_challenge", {"auth_time": None}),
    ("auth_time_before_challenge", {"auth_time": "now"}),
    ("acr_not_touch_level", {"acr": "1"}),
    ("acr_not_touch_level", {"acr": "meho-approve"}),
    ("acr_not_touch_level", {"acr": "MEHO-TOUCH"}),
    ("acr_not_touch_level", {"acr": None}),
    ("amr_without_passkey", {"amr": ["pwd"]}),
    ("amr_without_passkey", {"amr": []}),
    ("amr_without_passkey", {"amr": "hwk"}),
    ("amr_without_passkey", {"amr": None}),
    ("id_token_invalid", {"key": _OTHER_KEY}),
    ("id_token_invalid", {"audience": "meho-cli"}),
    ("id_token_invalid", {"expires_in": -3600}),
]


@pytest.mark.parametrize(
    ("reason", "changes"),
    _FAILED_CLAIMS,
    ids=[
        f"{reason}-{'-'.join(changes)}-{index}"
        for index, (reason, changes) in enumerate(_FAILED_CLAIMS)
    ],
)
def test_each_failed_check_is_recorded_with_its_reason_and_does_not_block(
    monkeypatch: pytest.MonkeyPatch, reason: str, changes: dict[str, Any]
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge, **changes)))

    assert response.status_code == 302, response.text
    assert response.headers["location"] == f"/ui/approvals/{touch.rid}/touch?touch={reason}"
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": reason, "challenge_id": str(challenge.id)}
    touch.resume.assert_awaited_once()
    # A touch that failed leaves its challenge unused.
    (row,) = _challenges()
    assert row.used_at is None


def test_a_passkey_in_amr_alone_is_not_a_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    """``amr`` can still name the passkey on a normal login shortly after a touch."""
    touch = _Touch()
    challenge = touch.begin()
    token = touch.id_token(challenge, acr="1", amr=["hwk"])
    touch.callback(monkeypatch, touch.answer(token))
    assert touch.recorded() == {"result": "acr_not_touch_level", "challenge_id": str(challenge.id)}


@pytest.mark.parametrize(
    ("reason", "answer"),
    [
        ("id_token_missing", {"access_token": "a", "refresh_token": "r", "expires_in": 60}),
        ("id_token_missing", {"access_token": "a", "id_token": ""}),
        ("code_exchange_failed", httpx2.Response(400, json={"error": "invalid_grant"})),
        ("keycloak_unreachable", httpx2.ConnectError("no route")),
    ],
    ids=["no-id-token", "empty-id-token", "keycloak-says-no", "keycloak-not-reachable"],
)
def test_a_failed_token_request_is_recorded_and_does_not_block(
    monkeypatch: pytest.MonkeyPatch, reason: str, answer: Any
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    response = touch.callback(monkeypatch, answer)
    assert response.status_code == 302, response.text
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": reason, "challenge_id": str(challenge.id)}


def test_a_touch_keycloak_refused_is_recorded_and_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    state = touch.query["state"][0]
    response = touch.callback(
        monkeypatch,
        touch.answer(None),
        query=f"error=access_denied&error_description=cancelled&state={state}",
    )
    assert response.status_code == 302, response.text
    assert touch.calls == []
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "keycloak_refused", "challenge_id": str(challenge.id)}


def test_realm_keys_that_cannot_be_loaded_are_recorded_and_do_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    touch.calls = _patch_token_endpoint(monkeypatch, touch.answer(touch.id_token(challenge)))
    touch.client.cookies.delete(SESSION_COOKIE_NAME)
    state = touch.query["state"][0]
    with (
        respx.mock(assert_all_called=False) as router,
        touch.signed_in(),
        patch(_RESUME_DISPATCH, touch.resume),
    ):
        _mock_oidc_metadata(router)
        router.get(url__regex=r".*/certs").respond(503)
        response = touch.client.get(f"/ui/auth/callback?code=c&state={state}")
    assert response.status_code == 302, response.text
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "keys_unavailable", "challenge_id": str(challenge.id)}


def _change_request(request_id: uuid.UUID) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, request_id)
            assert row is not None
            row.params_hash = "f" * 64

    _run(_do())


def test_a_used_challenge_is_recorded_and_does_not_block(monkeypatch: pytest.MonkeyPatch) -> None:
    touch = _Touch()
    challenge = touch.begin()
    _set_challenge(challenge.id, used_at=datetime.now(UTC))
    touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "used", "challenge_id": str(challenge.id)}


def test_an_ended_challenge_is_recorded_and_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    _set_challenge(challenge.id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "expired", "challenge_id": str(challenge.id)}


def test_a_request_that_changed_after_the_card_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    touch = _Touch()
    challenge = touch.begin()
    _change_request(touch.rid)
    touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert touch.recorded() == {"result": "request_changed", "challenge_id": str(challenge.id)}
    (row,) = _challenges()
    assert row.used_at is None


def test_a_challenge_that_is_gone_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    touch = _Touch()
    challenge = touch.begin()

    async def _delete() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.delete(await session.get(ApprovalPresenceChallenge, challenge.id))

    _run(_delete())
    touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert _request_status(touch.rid) == _APPROVED
    assert touch.recorded() == {"result": "not_found", "challenge_id": str(challenge.id)}


# ---------------------------------------------------------------------------
# The way back: what is refused, and the sign-in check that still decides
# ---------------------------------------------------------------------------


def test_a_callback_with_another_persons_console_session_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    other_session = _seed_session_sync(tenant_id=_TENANT_A, operator_sub="op-other")
    response = touch.callback(
        monkeypatch, touch.answer(touch.id_token(challenge)), session_cookie=other_session
    )
    assert response.status_code == 403, response.text
    assert "approval_touch_other_session" in response.text
    assert touch.calls == []
    assert _request_status(touch.rid) == _PENDING
    touch.resume.assert_not_awaited()
    (row,) = _challenges()
    assert row.used_at is None


def test_a_callback_for_an_ended_console_session_goes_to_the_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()

    async def _revoke() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await revoke_session(session, touch.session_id)

    _run(_revoke())
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")
    assert touch.calls == []
    assert _request_status(touch.rid) == _PENDING


def test_a_callback_from_a_browser_that_did_not_start_the_touch_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    touch.calls = _patch_token_endpoint(monkeypatch, touch.answer(touch.id_token(challenge)))
    other_browser = TestClient(console_app(), base_url="https://testserver", follow_redirects=False)
    state = touch.query["state"][0]
    with respx.mock(assert_all_called=False) as router:
        _mock_oidc_metadata(router, jwks=public_jwks(touch.key))
        response = other_browser.get(f"/ui/auth/callback?code=c&state={state}")
    assert response.status_code == 400
    assert touch.calls == []
    assert _request_status(touch.rid) == _PENDING


def test_a_second_callback_with_the_same_state_approves_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    answer = touch.answer(touch.id_token(challenge))
    assert touch.callback(monkeypatch, answer).status_code == 302
    again = touch.callback(monkeypatch, answer)
    assert again.status_code == 400
    assert touch.calls == []
    touch.resume.assert_awaited_once()


def test_the_approval_sign_in_callback_refuses_the_state_of_a_touch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()
    touch.calls = _patch_token_endpoint(monkeypatch, touch.answer(touch.id_token(challenge)))
    state = touch.query["state"][0]
    with respx.mock(assert_all_called=False) as router:
        _mock_oidc_metadata(router, jwks=public_jwks(touch.key))
        response = touch.client.get(f"/ui/auth/approval-callback?code=c&state={state}")
    assert response.status_code == 400
    assert touch.calls == []
    assert _request_status(touch.rid) == _PENDING


def test_the_sign_in_check_of_today_still_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """A good touch does not approve when the console sign-in is too old."""
    touch = _Touch()
    challenge = touch.begin()
    touch.operator = _admin(sign_in_age=3600)
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert response.status_code == 302
    assert response.headers["location"] == f"/ui/approvals/{touch.rid}/touch?refused=401&touch=ok"
    assert _request_status(touch.rid) == _PENDING
    touch.resume.assert_not_awaited()
    # Nothing was approved, so the challenge is not used.
    (row,) = _challenges()
    assert row.used_at is None


def test_a_request_decided_in_the_meantime_is_not_approved_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touch = _Touch()
    challenge = touch.begin()

    async def _reject() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.status = ApprovalRequestStatus.REJECTED.value

    _run(_reject())
    response = touch.callback(monkeypatch, touch.answer(touch.id_token(challenge)))
    assert response.status_code == 302
    assert "refused=409" in response.headers["location"]
    assert _request_status(touch.rid) == ApprovalRequestStatus.REJECTED.value
    touch.resume.assert_not_awaited()


def test_a_normal_console_login_still_makes_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The login callback is unchanged for a ``state`` that is not a touch."""
    _seed_tenant(_TENANT_A, "tenant-a")
    key = make_rsa_keypair("test-kid")
    access = mint_token(key, sub=_REVIEWER_SUB, tenant_id=str(_TENANT_A))
    _patch_token_endpoint(
        monkeypatch, {"access_token": access, "refresh_token": "r", "expires_in": 900}
    )
    client = TestClient(console_app(), base_url="https://testserver", follow_redirects=False)
    with respx.mock(assert_all_called=False) as router:
        _mock_oidc_metadata(router, jwks=public_jwks(key))
        login = client.get("/ui/auth/login?return_to=/ui/approvals")
        query = parse_qs(urlparse(login.headers["location"]).query)
        assert "nonce" not in query
        assert "acr_values" not in query
        response = client.get(f"/ui/auth/callback?code=c&state={query['state'][0]}")
    assert response.status_code == 302, response.text
    assert SESSION_COOKIE_NAME in response.headers["set-cookie"]


# ---------------------------------------------------------------------------
# The result page
# ---------------------------------------------------------------------------


def _page(touch: _Touch, query: str) -> str:
    with respx.mock(assert_all_called=False), touch.signed_in():
        response = touch.client.get(f"/ui/approvals/{touch.rid}/touch{query}")
    assert response.status_code == 200, response.text
    return str(response.text)


def test_the_result_page_says_how_the_touch_went_and_makes_no_challenge() -> None:
    touch = _Touch()
    ok = _page(touch, "?touch=ok")
    assert "Keycloak confirmed your passkey touch." in ok
    assert "as before" not in ok
    failed = _page(touch, "?touch=expired")
    assert "The passkey touch took too long." in failed
    assert "MEHO approved the request with your sign-in, as before." in failed
    refused = _page(touch, "?refused=401&touch=ok")
    assert "your sign-in is too old for an approval" in refused
    unknown = _page(touch, "?touch=%3Cb%3Enot-a-result&refused=999")
    assert 'data-testid="approval-touch-outcome"' not in unknown
    assert "not-a-result" not in unknown
    assert "MEHO did not approve the request." in unknown
    assert _challenges() == []


def test_the_result_page_of_another_tenants_request_is_404() -> None:
    touch = _Touch()
    _seed_tenant(_TENANT_B, "tenant-b")
    touch.rid = _seed_touch_request(tenant_id=_TENANT_B)
    with respx.mock(assert_all_called=False), touch.signed_in():
        assert touch.client.get(f"/ui/approvals/{touch.rid}/touch").status_code == 404


def test_every_result_has_a_sentence() -> None:
    reasons = {reason for reason, _changes in _FAILED_CLAIMS} | {
        TOUCH_OK,
        "keycloak_refused",
        "code_exchange_failed",
        "keycloak_unreachable",
        "id_token_missing",
        "keys_unavailable",
        "not_found",
        "used",
        "expired",
        "request_changed",
    }
    assert reasons == set(TOUCH_RESULT_TEXT)


# ---------------------------------------------------------------------------
# The claim checks alone, and the setting
# ---------------------------------------------------------------------------

_CREATED = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
_GOOD_CLAIMS: dict[str, Any] = {
    "sub": "op-42",
    "nonce": "a" * 64,
    "auth_time": int(_CREATED.timestamp()) + 5,
    "acr": "meho-touch",
    "amr": ["hwk"],
}


def _check(**changes: Any) -> str:
    claims = {**_GOOD_CLAIMS, **changes}
    return check_touch_claims(
        claims, sub="op-42", binding_hash="a" * 64, challenge_created_at=_CREATED, leeway_seconds=30
    )


def test_the_claim_checks_pass_a_good_token_and_name_each_failure() -> None:
    assert _check() == TOUCH_OK
    assert _check(sub="op-43") == "other_person"
    assert _check(nonce="b" * 64) == "nonce_mismatch"
    assert _check(nonce=7) == "nonce_mismatch"
    assert _check(acr="2") == "acr_not_touch_level"
    assert _check(amr=["otp", "pwd"]) == "amr_without_passkey"
    assert _check(amr=["pwd", "hwk"]) == TOUCH_OK


def test_the_touch_time_allows_only_the_clock_leeway() -> None:
    created = int(_CREATED.timestamp())
    assert _check(auth_time=created) == TOUCH_OK
    assert _check(auth_time=created - 30) == TOUCH_OK
    assert _check(auth_time=created - 31) == "auth_time_before_challenge"
    assert _check(auth_time=True) == "auth_time_before_challenge"
    assert _check(auth_time=float(created + 5)) == "auth_time_before_challenge"


@pytest.mark.parametrize("value", ["on", "required", "observ", "1"])
def test_an_unknown_value_of_the_switch_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", value)
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="APPROVAL_PRESENCE_TOUCH must be one of: off, observe"):
        get_settings()


def test_the_switch_is_off_by_default_and_reads_any_case(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APPROVAL_PRESENCE_TOUCH")
    get_settings.cache_clear()
    assert get_settings().approval_presence_touch == "off"
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", " Observe ")
    get_settings.cache_clear()
    settings: Settings = get_settings()
    assert settings.approval_presence_touch == "observe"
    assert build_features_block(settings)["approval_queue"]["presence_touch"] == "observe"


def test_no_touch_challenge_is_left_for_a_tenant_that_only_looked() -> None:
    """Opening the approval window alone makes no challenge row."""
    touch = _Touch()
    _modal(touch)

    async def _count() -> int:
        async with get_sessionmaker()() as session:
            return int(
                (
                    await session.execute(select(func.count(ApprovalPresenceChallenge.id)))
                ).scalar_one()
            )

    assert _run(_count()) == 0
