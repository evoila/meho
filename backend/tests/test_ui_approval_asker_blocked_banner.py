# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the blocked-requester banner in the approval modal (#7428).

Covers:
* Blocked person -> modal shows the exact warning line, Approve stays enabled,
  Deny still works, and clicking Approve keeps its 409 refusal.
* Blocked agent (by ``sub``, by ``agent:<name>`` in the requester record, and
  by ``principal_act`` for a hosted agent acting for a person) -> modal shows
  the exact warning line.
* Unblocked login -> modal does not show the banner.
* Decided request of a blocked login -> modal does not show the banner and
  does not query the block list.
* Exactly one ``is_principal_blocked`` read per modal open.
* List rows on ``GET /ui/approvals`` do not show the banner and waiting
  requests of a blocked login remain in the pending list.
* Cross-tenant isolation: a block in Tenant B does not trigger the banner on
  Tenant A's modal (and vice versa); a global ``*`` block shows in both.
* Failed block-list read (with a made-up secret canary in the raised error):
  modal renders cleanly with no banner and zero secret leak in HTML or logs.
* ``PRINCIPAL_BLOCKED_MESSAGE`` pins ``"This login is blocked in MEHO. Ask an admin."``
  with unchanged ``principal_blocked`` error code.
"""

from __future__ import annotations

import asyncio
import html
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import respx
import structlog.testing
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.caller_record import CALLER_KIND_KEY
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.principal_block import (
    BLOCK_SCOPE_ALL,
    PRINCIPAL_BLOCKED_MESSAGE,
    PrincipalBlockUnavailableError,
    is_principal_blocked,
    reset_block_cache,
)
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    PrincipalBlock,
    Tenant,
)
from meho_backplane.operations._preview import AGENT_REQUESTER_RECORD_KEY
from meho_backplane.operations._principal_block_gate import (
    BLOCKED_ERROR_CODE,
    refuse_if_principal_blocked,
)
from meho_backplane.operations.approved_step_check import requester_record
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.flow import (
    clear_discovery_cache,
    reset_verifier_store_for_testing,
)
from meho_backplane.ui.auth.session_store import (
    create_session,
    reset_fernet_cache_for_testing,
)
from meho_backplane.ui.csrf import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    mint_csrf_token,
)
from meho_backplane.ui.routes.approvals import routes as approvals_routes
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._console_app import (  # noqa: F401 -- autouse guard
    console_app,
    console_app_guard,
)
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER

_TENANT_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

_PERSON_SUB = "person-asker-1"
_AGENT_SUB = "service-account-agent-9"
_AGENT_NAME = "agent:deploy-bot"
_REVIEWER_SUB = "reviewer-op-42"

_RESOLVE_OPERATOR = "meho_backplane.ui.roles.lift_ui_operator"
_BANNER_TEXT = "The login that asked is blocked in MEHO. If you approve, the request will not run."
_SECRET_CANARY = "CANARY_BLOCK_LOOKUP_SECRET_9948172"


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()
    reset_block_cache()
    yield
    reset_block_cache()
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


@pytest.fixture(autouse=True)
def _checked_operator() -> Iterator[None]:
    with patch(
        _RESOLVE_OPERATOR,
        new_callable=AsyncMock,
        side_effect=lambda session: _operator(tenant_id=session.tenant_id),
    ):
        yield


def _operator(
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    sub: str = _REVIEWER_SUB,
) -> Operator:
    return Operator(
        sub=sub,
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        web_session=True,
        auth_time=int(time.time()),
        acr="1",
        sid="kc-sid-1",
    )


def _seed_tenant(tenant_id: uuid.UUID, slug: str) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_session(tenant_id: uuid.UUID, operator_sub: str = _REVIEWER_SUB) -> uuid.UUID:
    async def _do() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token="access-token-plaintext",
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            from meho_backplane.ui.auth.revalidation import mark_session_validated

            mark_session_validated(
                decrypted.id,
                tenant_id=tenant_id,
                access_token="access-token-plaintext",
                client_block={
                    "channel": "console",
                    "principal_kind": "user",
                    "azp": None,
                    "sid_hash": None,
                },
            )
            return decrypted.id

    return asyncio.run(_do())


def _seed_request(
    *,
    tenant_id: uuid.UUID,
    principal_sub: str,
    principal_act: str | None = None,
    status_value: str = ApprovalRequestStatus.PENDING.value,
    proposed_effect: dict[str, object] | None = None,
) -> uuid.UUID:
    req_id = uuid.uuid4()
    now = datetime.now(UTC)
    effect: dict[str, object] = (
        dict(proposed_effect)
        if proposed_effect is not None
        else {
            "op_id": "vsphere.vm.create",
            "connector_id": "vsphere-1.x",
            "safety_level": "caution",
            "registered_level": "caution",
        }
    )

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ApprovalRequest(
                    id=req_id,
                    tenant_id=tenant_id,
                    principal_sub=principal_sub,
                    principal_act=principal_act,
                    connector_id="vsphere-1.x",
                    op_id="vsphere.vm.create",
                    params_hash="deadbeef" * 8,
                    proposed_effect=effect,
                    status=status_value,
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                    reviewed_by=(
                        _REVIEWER_SUB
                        if status_value != ApprovalRequestStatus.PENDING.value
                        else None
                    ),
                    decided_at=(
                        now if status_value != ApprovalRequestStatus.PENDING.value else None
                    ),
                )
            )

    asyncio.run(_do())
    return req_id


def _block(sub: str, scope: str = BLOCK_SCOPE_ALL) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                PrincipalBlock(
                    sub=sub,
                    scope=scope,
                    reason="blocked for test",
                    blocked_by_sub="admin-1",
                    blocked_at=datetime.now(UTC),
                )
            )

    asyncio.run(_do())
    reset_block_cache()


def _request_status(request_id: uuid.UUID) -> str:
    async def _do() -> str:
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(ApprovalRequest.status).where(ApprovalRequest.id == request_id)
                )
            ).one()
            return str(row[0])

    return asyncio.run(_do())


def _client(session_id: uuid.UUID) -> TestClient:
    client = TestClient(console_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client


def test_modal_shows_banner_for_blocked_person_and_keeps_approve_and_deny() -> None:
    """Blocked person's pending request shows the exact line; Approve stays, Deny works."""
    _seed_tenant(_TENANT_A, "tenant-a")
    rid = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    _block(_PERSON_SUB, scope=str(_TENANT_A))
    session_id = _seed_session(_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _client(session_id)
        response = client.get(f"/ui/approvals/{rid}")

    assert response.status_code == 200, response.text
    body = html.unescape(response.text)
    assert 'data-testid="approval-asker-blocked"' in body
    assert _BANNER_TEXT in body
    # Approve button stays present and enabled; Deny button stays present.
    assert 'data-action="approve"' in body
    assert 'data-action="reject"' in body
    assert 'aria-label="Approve disabled:' not in body

    # Clicking Approve still gets the unchanged 409 refusal and leaves request pending.
    csrf = mint_csrf_token(str(session_id))
    with respx.mock(assert_all_called=False):
        client = _client(session_id)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        approve_resp = client.post(
            f"/ui/approvals/{rid}/approve",
            headers={CSRF_HEADER_NAME: csrf},
        )
    assert approve_resp.status_code == 200, approve_resp.text
    approve_body = html.unescape(approve_resp.text)
    assert "409" in approve_body
    assert "The login that asked is blocked, so this request is not approved." in approve_body
    assert _request_status(rid) == ApprovalRequestStatus.PENDING.value

    # Approver can still reject the request cleanly.
    csrf = mint_csrf_token(str(session_id))
    with respx.mock(assert_all_called=False):
        client = _client(session_id)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        reject_resp = client.post(
            f"/ui/approvals/{rid}/reject",
            data={"reason": "requester is blocked"},
            headers={CSRF_HEADER_NAME: csrf},
        )
    assert reject_resp.status_code == 200, reject_resp.text
    assert _request_status(rid) == ApprovalRequestStatus.REJECTED.value


def test_modal_shows_banner_for_blocked_agent_by_sub_and_by_agent_name() -> None:
    """Blocked agent (by sub, by agent:<name> in requester record, or principal_act) shows line."""
    _seed_tenant(_TENANT_A, "tenant-a")
    # Case 1: agent blocked by its sub.
    rid_by_sub = _seed_request(tenant_id=_TENANT_A, principal_sub=_AGENT_SUB)
    # Case 2: agent blocked by its agent:<name> (azp in MEHO's stored requester record).
    agent_op = Operator(
        sub="other-agent-sub",
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT,
        client_id=_AGENT_NAME,
    )
    record = requester_record(agent_op)
    assert record is not None
    rid_by_name = _seed_request(
        tenant_id=_TENANT_A,
        principal_sub="other-agent-sub",
        proposed_effect={
            "op_id": "vsphere.vm.create",
            "connector_id": "vsphere-1.x",
            "safety_level": "caution",
            "registered_level": "caution",
            CALLER_KIND_KEY: "service_agent",
            AGENT_REQUESTER_RECORD_KEY: record,
        },
    )
    # Case 3: hosted agent acting for a person (principal_act = agent:<name>).
    rid_hosted = _seed_request(
        tenant_id=_TENANT_A,
        principal_sub="unblocked-human-sub",
        principal_act=_AGENT_NAME,
    )
    _block(_AGENT_SUB, scope=str(_TENANT_A))
    _block(_AGENT_NAME, scope=str(_TENANT_A))
    session_id = _seed_session(_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _client(session_id)
        for rid in (rid_by_sub, rid_by_name, rid_hosted):
            response = client.get(f"/ui/approvals/{rid}")
            assert response.status_code == 200, response.text
            body = html.unescape(response.text)
            assert 'data-testid="approval-asker-blocked"' in body
            assert _BANNER_TEXT in body
            assert 'data-action="approve"' in body


def test_modal_omits_banner_for_unblocked_login_and_reads_block_list_once() -> None:
    """Unblocked requester shows no banner; modal does exactly one is_principal_blocked read."""
    _seed_tenant(_TENANT_A, "tenant-a")
    rid = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    session_id = _seed_session(_TENANT_A)

    spy = AsyncMock(side_effect=is_principal_blocked)

    with (
        respx.mock(assert_all_called=False),
        patch.object(approvals_routes, "is_principal_blocked", spy),
    ):
        client = _client(session_id)
        response = client.get(f"/ui/approvals/{rid}")

    assert response.status_code == 200, response.text
    body = html.unescape(response.text)
    assert 'data-testid="approval-asker-blocked"' not in body
    assert _BANNER_TEXT not in body
    assert spy.await_count == 1
    spy.assert_awaited_once_with(_PERSON_SUB, _TENANT_A, agent_name=None)


def test_modal_omits_banner_for_decided_request_without_reading_block_list() -> None:
    """A decided request does not show the pending-only banner or query the block list."""
    _seed_tenant(_TENANT_A, "tenant-a")
    rid = _seed_request(
        tenant_id=_TENANT_A,
        principal_sub=_PERSON_SUB,
        status_value=ApprovalRequestStatus.REJECTED.value,
    )
    _block(_PERSON_SUB, scope=BLOCK_SCOPE_ALL)
    session_id = _seed_session(_TENANT_A)

    spy = AsyncMock(return_value=True)
    with (
        respx.mock(assert_all_called=False),
        patch.object(approvals_routes, "is_principal_blocked", spy),
    ):
        client = _client(session_id)
        response = client.get(f"/ui/approvals/{rid}")

    assert response.status_code == 200, response.text
    body = html.unescape(response.text)
    assert 'data-testid="approval-asker-blocked"' not in body
    assert _BANNER_TEXT not in body
    spy.assert_not_awaited()


def test_list_rows_stay_unchanged_and_blocked_askers_request_stays_listed() -> None:
    """Out-of-scope guard: no sign on list rows, and waiting requests stay in the list."""
    _seed_tenant(_TENANT_A, "tenant-a")
    rid = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    _block(_PERSON_SUB, scope=str(_TENANT_A))
    session_id = _seed_session(_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _client(session_id)
        page = client.get("/ui/approvals")
        panel = client.get("/ui/approvals", headers={"HX-Request": "true"})

    for resp in (page, panel):
        assert resp.status_code == 200, resp.text
        body = html.unescape(resp.text)
        assert str(rid) in body
        assert 'data-testid="approval-asker-blocked"' not in body
        assert _BANNER_TEXT not in body


def test_tenant_isolation_block_in_tenant_b_does_not_show_in_tenant_a() -> None:
    """A block scoped to Tenant B triggers the banner in Tenant B only, not in Tenant A."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    rid_a = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    rid_b = _seed_request(tenant_id=_TENANT_B, principal_sub=_PERSON_SUB)
    _block(_PERSON_SUB, scope=str(_TENANT_B))

    session_a = _seed_session(_TENANT_A)
    session_b = _seed_session(_TENANT_B)

    with respx.mock(assert_all_called=False):
        resp_a = _client(session_a).get(f"/ui/approvals/{rid_a}")
        resp_b = _client(session_b).get(f"/ui/approvals/{rid_b}")

    assert resp_a.status_code == 200, resp_a.text
    assert 'data-testid="approval-asker-blocked"' not in resp_a.text
    assert _BANNER_TEXT not in html.unescape(resp_a.text)

    assert resp_b.status_code == 200, resp_b.text
    assert 'data-testid="approval-asker-blocked"' in resp_b.text
    assert _BANNER_TEXT in html.unescape(resp_b.text)


def test_global_block_shows_banner_across_tenants_and_open_link_loads_modal() -> None:
    """A global ``*`` block triggers the banner in every tenant, including via ``?open=<id>``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    rid_a = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    rid_b = _seed_request(tenant_id=_TENANT_B, principal_sub=_PERSON_SUB)
    _block(_PERSON_SUB, scope=BLOCK_SCOPE_ALL)

    session_a = _seed_session(_TENANT_A)
    session_b = _seed_session(_TENANT_B)

    with respx.mock(assert_all_called=False):
        page_a = _client(session_a).get(f"/ui/approvals?open={rid_a}")
        assert page_a.status_code == 200, page_a.text
        assert f'hx-get="/ui/approvals/{rid_a}"' in page_a.text
        assert _BANNER_TEXT not in html.unescape(page_a.text)

        modal_a = _client(session_a).get(f"/ui/approvals/{rid_a}")
        modal_b = _client(session_b).get(f"/ui/approvals/{rid_b}")

    for resp in (modal_a, modal_b):
        assert resp.status_code == 200, resp.text
        assert 'data-testid="approval-asker-blocked"' in resp.text
        assert _BANNER_TEXT in html.unescape(resp.text)


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: PrincipalBlockUnavailableError(f"OperationalError {_SECRET_CANARY}"),
        lambda: RuntimeError(f"db connection failed: secret={_SECRET_CANARY}"),
    ],
)
def test_failed_block_list_read_shows_nothing_new_and_leaks_no_secret(
    exc_factory: object,
) -> None:
    """Rule 2 + secret canary: lookup failure renders cleanly with zero secret in HTML or logs."""
    _seed_tenant(_TENANT_A, "tenant-a")
    rid = _seed_request(tenant_id=_TENANT_A, principal_sub=_PERSON_SUB)
    session_id = _seed_session(_TENANT_A)
    exc = exc_factory()  # type: ignore[operator]

    with (
        respx.mock(assert_all_called=False),
        patch.object(
            approvals_routes,
            "is_principal_blocked",
            new_callable=AsyncMock,
            side_effect=exc,
        ),
        structlog.testing.capture_logs() as captured,
    ):
        response = _client(session_id).get(f"/ui/approvals/{rid}")

    assert response.status_code == 200, response.text
    body = html.unescape(response.text)
    assert 'data-testid="approval-asker-blocked"' not in body
    assert _BANNER_TEXT not in body
    assert _SECRET_CANARY not in body
    assert 'data-action="approve"' in body
    assert 'data-action="reject"' in body

    warning_events = [
        entry
        for entry in captured
        if entry.get("event") == "approval_modal_asker_block_check_failed"
    ]
    assert len(warning_events) == 1
    assert warning_events[0]["request_id"] == str(rid)
    assert warning_events[0]["error_type"] == type(exc).__name__
    assert _SECRET_CANARY not in repr(captured)


def test_principal_blocked_message_names_login_and_keeps_error_code() -> None:
    """PRINCIPAL_BLOCKED_MESSAGE names a login (not a person) and keeps principal_blocked code."""
    assert PRINCIPAL_BLOCKED_MESSAGE == "This login is blocked in MEHO. Ask an admin."
    assert "This person" not in PRINCIPAL_BLOCKED_MESSAGE
    assert BLOCKED_ERROR_CODE == "principal_blocked"

    _seed_tenant(_TENANT_A, "tenant-a")
    _block(_AGENT_SUB, scope=str(_TENANT_A))
    refusal = asyncio.run(refuse_if_principal_blocked("vsphere.vm.create", _AGENT_SUB, _TENANT_A))
    assert refusal is not None
    assert refusal.status == "denied"
    assert refusal.error == "principal_blocked: This login is blocked in MEHO. Ask an admin."
    assert refusal.extras is not None
    assert refusal.extras["error_code"] == "principal_blocked"
    assert refusal.extras["reason"] == "This login is blocked in MEHO. Ask an admin."
