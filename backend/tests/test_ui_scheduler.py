# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the scheduler UI surface (Task #1826, G10.8-T6).

Initiative #1824 (G10.8 Autonomous execution control plane). Acceptance
criteria on issue #1826:

* List / detail are operator-readable; create / cancel are tenant_admin
  (soft-hide affordance + hard 403 via the connectors role gates).
* The cron field has live validation + a ``next_fire_at`` preview -- no
  free-text cron with no feedback.
* Cancel is a terminal confirm dialog (permanent; row kept for audit;
  the schedule will never fire again); 409 ``trigger_already_fired`` +
  404 ``trigger_not_found`` handled gracefully in the HTMX response.
* Timestamps coerce to UTC-aware so the SQLite test path does not
  ``TypeError`` on the relative-time arithmetic.

Harness shape mirrors :mod:`backend.tests.test_ui_connectors_forms`: a
minimal FastAPI app wired with the UI session + CSRF middlewares, a
``web_session`` row carrying a real Keycloak-minted access token so the
``resolve_role_probe`` / ``resolve_operator_or_403`` deps re-verify the
role end-to-end (no patching of the JWT lift), and seeded ``tenant`` /
``agent_definition`` / ``scheduled_trigger`` rows in the autouse SQLite
engine.
"""

from __future__ import annotations

import asyncio
import re
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import (
    AgentDefinition,
    ScheduledTrigger,
    ScheduledTriggerInFlightPolicy,
    ScheduledTriggerKind,
    ScheduledTriggerStatus,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import (
    clear_discovery_cache,
    reset_verifier_store_for_testing,
)
from meho_backplane.ui.auth.session_store import (
    create_session,
    reset_fernet_cache_for_testing,
)
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware, mint_csrf_token
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.work_ref_form import WORK_REF_REFUSED_HEADER
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import AUDIENCE as _DEFAULT_AUDIENCE
from tests._oidc_jwt_helpers import ISSUER as _DEFAULT_ISSUER
from tests._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from tests._oidc_jwt_helpers import mint_token as _mint_token
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from tests._oidc_jwt_helpers import public_jwks as _public_jwks

_BACKPLANE_URL = "https://meho.test"

_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

_OP_OPERATOR = "op-operator"
_OP_ADMIN = "op-admin"

_AGENT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test (mirrors the connectors suite)."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", _BACKPLANE_URL)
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
    yield
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    app.mount(
        "/ui/static",
        StaticFiles(directory=str(static_root_dir()), check_dir=False),
        name="ui_static",
    )
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


def _seed_tenant(tenant_id: uuid.UUID, slug: str) -> None:
    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_agent(
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID = _AGENT_ID,
    name: str = "nightly-summariser",
) -> uuid.UUID:
    now = datetime.now(UTC)

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                AgentDefinition(
                    id=agent_id,
                    tenant_id=tenant_id,
                    name=name,
                    identity_ref="__scheduler__",
                    model_tier="standard",
                    system_prompt="be helpful",
                    toolset={},
                    turn_budget=10,
                    output_schema=None,
                    enabled=True,
                    created_by_sub=_OP_ADMIN,
                    created_at=now,
                    updated_at=now,
                ),
            )

    asyncio.run(_do())
    return agent_id


def _seed_trigger(
    *,
    tenant_id: uuid.UUID,
    trigger_id: uuid.UUID | None = None,
    agent_id: uuid.UUID = _AGENT_ID,
    kind: str = ScheduledTriggerKind.CRON.value,
    cron_expr: str | None = "*/15 * * * *",
    fire_at: datetime | None = None,
    status_value: str = ScheduledTriggerStatus.ACTIVE.value,
    next_fire_at: datetime | None = None,
    work_ref: str | None = None,
    last_fired_at: datetime | None = None,
    skip_count: int = 0,
    last_skip_reason: str | None = None,
    last_skipped_at: datetime | None = None,
) -> uuid.UUID:
    tid = trigger_id or uuid.uuid4()
    now = datetime.now(UTC)

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                ScheduledTrigger(
                    id=tid,
                    tenant_id=tenant_id,
                    agent_definition_id=agent_id,
                    kind=kind,
                    cron_expr=cron_expr,
                    timezone="UTC",
                    fire_at=fire_at,
                    event_filter=None,
                    status=status_value,
                    in_flight_policy=ScheduledTriggerInFlightPolicy.FAIL_INTO_AUDIT.value,
                    next_fire_at=next_fire_at or (now + timedelta(hours=1)),
                    last_fired_at=last_fired_at,
                    skip_count=skip_count,
                    last_skip_reason=last_skip_reason,
                    last_skipped_at=last_skipped_at,
                    inputs={"prompt": "summarise"},
                    identity_sub="__scheduler__",
                    created_by_sub=_OP_ADMIN,
                    work_ref=work_ref,
                    created_at=now,
                    updated_at=now,
                ),
            )
        return tid

    return asyncio.run(_do())


def _load_trigger_status(tenant_id: uuid.UUID, trigger_id: uuid.UUID) -> str | None:
    from sqlalchemy import select

    async def _do() -> str | None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            stmt = select(ScheduledTrigger.status).where(
                ScheduledTrigger.tenant_id == tenant_id,
                ScheduledTrigger.id == trigger_id,
            )
            return (await session.execute(stmt)).scalar_one_or_none()

    return asyncio.run(_do())


def _load_trigger_fire_at(tenant_id: uuid.UUID) -> datetime | None:
    from sqlalchemy import select

    async def _do() -> datetime | None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            stmt = select(ScheduledTrigger.fire_at).where(
                ScheduledTrigger.tenant_id == tenant_id,
            )
            return (await session.execute(stmt)).scalars().first()

    return asyncio.run(_do())


def _trigger_count(tenant_id: uuid.UUID) -> int:
    from sqlalchemy import func, select

    async def _do() -> int:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            stmt = (
                select(func.count())
                .select_from(ScheduledTrigger)
                .where(ScheduledTrigger.tenant_id == tenant_id)
            )
            return int((await session.execute(stmt)).scalar_one())

    return asyncio.run(_do())


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    access_token: str = "unused",
    operator_sub: str = _OP_OPERATOR,
) -> uuid.UUID:
    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token=access_token,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            return decrypted.id

    return asyncio.run(_do())


def _make_keypair_and_jwks() -> tuple[Any, dict[str, Any]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        keypair = _make_rsa_keypair("ui-scheduler-test-kid")
    return keypair, _public_jwks(keypair)


def _client_with_role(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str,
    role: TenantRole,
) -> tuple[TestClient, respx.MockRouter, str]:
    """Return a TestClient + respx mock + csrf token for the role-gated routes."""
    # Each call mints a new key pair, so drop the JWKS cached by an earlier client.
    clear_jwks_cache()
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=operator_sub,
        tenant_id=str(tenant_id),
        tenant_role=role.value,
    )
    session_id = _seed_session_sync(
        tenant_id=tenant_id,
        access_token=access_token,
        operator_sub=operator_sub,
    )
    mock = respx.mock(assert_all_called=False)
    mock.start()
    _mock_discovery_and_jwks(mock, jwks)
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    csrf_token = mint_csrf_token(str(session_id))
    client.cookies.set(CSRF_COOKIE_NAME, csrf_token)
    return client, mock, csrf_token


def _form_headers(token: str) -> dict[str, str]:
    """Headers for an HTMX form submit -- CSRF + HX-Request."""
    return {"X-CSRF-Token": token, "HX-Request": "true"}


# ---------------------------------------------------------------------------
# Authentication boundary
# ---------------------------------------------------------------------------


def test_list_unauthenticated_redirects_to_login() -> None:
    """``GET /ui/scheduler`` without a session 302s to the BFF login."""
    with respx.mock(assert_all_called=False):
        client = TestClient(_build_app(), follow_redirects=False)
        response = client.get("/ui/scheduler")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


def test_create_submit_unauthenticated_is_blocked() -> None:
    """``POST /ui/scheduler/create`` without a session never reaches the handler."""
    with respx.mock(assert_all_called=False):
        client = TestClient(_build_app(), follow_redirects=False)
        response = client.post("/ui/scheduler/create")
    assert response.status_code in (302, 403)


# ---------------------------------------------------------------------------
# GET /ui/scheduler -- list (operator-readable)
# ---------------------------------------------------------------------------


def test_list_renders_for_operator() -> None:
    """An operator can read the list; the row + relative next-fire render."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    _seed_trigger(tenant_id=_TENANT_A)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert "Schedules &amp; Triggers" in body
    # The schedule summary + resolved agent name render.
    assert "*/15 * * * *" in body
    assert "nightly-summariser" in body


def test_list_hides_create_button_from_operator() -> None:
    """The "New schedule or trigger" button surfaces only for tenant_admin."""
    _seed_tenant(_TENANT_A, "tenant-a")
    admin_client, admin_mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        admin_resp = admin_client.get("/ui/scheduler")
    finally:
        admin_mock.stop()
    assert admin_resp.status_code == 200, admin_resp.text
    assert 'hx-get="/ui/scheduler/create"' in admin_resp.text

    op_client, op_mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        op_resp = op_client.get("/ui/scheduler")
    finally:
        op_mock.stop()
    assert op_resp.status_code == 200, op_resp.text
    assert 'hx-get="/ui/scheduler/create"' not in op_resp.text


def test_list_status_filter_narrows_rows() -> None:
    """A status filter only renders triggers in that status."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    active = _seed_trigger(tenant_id=_TENANT_A, status_value=ScheduledTriggerStatus.ACTIVE.value)
    cancelled = _seed_trigger(
        tenant_id=_TENANT_A,
        cron_expr="0 0 * * *",
        status_value=ScheduledTriggerStatus.CANCELLED.value,
    )
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler?status=active")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert str(active) in response.text
    assert str(cancelled) not in response.text


def test_list_htmx_request_returns_fragment_not_full_page() -> None:
    """An ``HX-Request`` GET returns the table-rows fragment (no chrome)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    _seed_trigger(tenant_id=_TENANT_A)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert 'id="scheduler-list"' in response.text
    # No full-page chrome in the fragment.
    assert "<!doctype html>" not in response.text.lower()


def test_list_going_back_gets_the_whole_page() -> None:
    """htmx without its own copy of the page asks for all of it, not for the rows."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        back = client.get(
            "/ui/scheduler",
            headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
        )
    finally:
        mock.stop()
    assert back.status_code == 200, back.text
    assert "<!doctype html>" in back.text.lower()


def test_list_invalid_kind_filter_is_422() -> None:
    """An out-of-enum ``kind`` query value is rejected at the boundary."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler?kind=bogus")
    finally:
        mock.stop()
    assert response.status_code == 422, response.text


def test_list_invalid_status_filter_is_422() -> None:
    """An out-of-enum ``status`` query value is rejected at the boundary."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler?status=bogus")
    finally:
        mock.stop()
    assert response.status_code == 422, response.text


def test_list_empty_kind_and_status_filters_are_200_unfiltered() -> None:
    """Empty ``?kind=&status=`` (both "All" options) return the unfiltered list at 200.

    Both filter ``<select>``s carry an "All" ``<option value="">``; selecting
    either submits an empty value for that param, and ``hx-include`` resubmits
    the sibling's empty value too. Without the empty-string coercion those empty
    values fail the ``KindFilterValue`` / ``StatusFilterValue`` enum validation
    and 422, so HTMX never swaps. The unfiltered row must come back at 200.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler?status=&kind=")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert str(tid) in response.text


# A ticket id that is valid only after cleaning: 256 characters with
# spaces around it, and 130 decomposed letters (260 before NFC, 130 after).
_PADDED_LONG_REF = "  " + "x" * 256 + "  "
_DECOMPOSED_REF = "A\u0308" * 130


def _list_with_work_ref(work_ref: str) -> Any:
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        return client.get("/ui/scheduler", params={"work_ref": work_ref})
    finally:
        mock.stop()


@pytest.mark.parametrize(
    ("typed", "stored"),
    [(_PADDED_LONG_REF, "x" * 256), (_DECOMPOSED_REF, "\u00c4" * 130)],
    ids=["padded-256", "decomposed-130"],
)
def test_list_work_ref_filter_counts_length_after_cleaning(typed: str, stored: str) -> None:
    """The search box cleans first, then checks the length, like the REST filter."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    matching = _seed_trigger(tenant_id=_TENANT_A, work_ref=stored)
    other = _seed_trigger(tenant_id=_TENANT_A, work_ref="gh:evoila/meho#99")
    response = _list_with_work_ref(typed)
    assert response.status_code == 200, response.text
    assert str(matching) in response.text
    assert str(other) not in response.text


@pytest.mark.parametrize(
    ("typed", "message"),
    [("CHG\u200b1", "control or invisible characters"), ("x" * 257, "at most 256 characters")],
    ids=["invisible", "too-long"],
)
def test_list_work_ref_filter_refuses_a_bad_ticket_id(typed: str, message: str) -> None:
    """A refused value is a 422 page that shows the rule and lists no trigger."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    trigger_id = _seed_trigger(tenant_id=_TENANT_A)
    response = _list_with_work_ref(typed)
    assert response.status_code == 422, response.text
    assert response.headers[WORK_REF_REFUSED_HEADER] == "1"
    assert "data-work-ref-refused" in response.text
    assert message in response.text
    assert str(trigger_id) not in response.text


def test_list_is_tenant_isolated() -> None:
    """A trigger in tenant B never appears in tenant A's list."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_agent(tenant_id=_TENANT_B)
    other = _seed_trigger(tenant_id=_TENANT_B)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert str(other) not in response.text


# ---------------------------------------------------------------------------
# GET /ui/scheduler/{id} -- detail
# ---------------------------------------------------------------------------


def test_detail_renders_full_row_for_operator() -> None:
    """The detail page renders the governance + schedule fields."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A, work_ref="gh:evoila/meho#1826")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get(f"/ui/scheduler/{tid}")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert "*/15 * * * *" in body
    assert "__scheduler__" in body  # identity_sub
    assert "fail_into_audit" in body  # in_flight_policy
    assert "gh:evoila/meho#1826" in body  # work_ref chip + recent-fires link
    # #336: timestamps follow the console `<time>` convention -- a
    # machine-readable ISO instant in the attribute, a human-readable
    # `YYYY-MM-DD HH:MM UTC` string as the visible text. The raw
    # microsecond isoformat must no longer be the element's text, which a
    # bare `+00:00</` (isoformat immediately followed by a closing tag)
    # would betray.
    assert "<time datetime=" in body
    assert re.search(r"UTC(</span>)?</time>", body)
    assert "+00:00</" not in body
    # The never-fired fallback survives the humanisation.
    assert "(never)" in body


def test_detail_humanises_one_off_and_skip_timestamps() -> None:
    """The one_off / last-fired / last-skipped instants humanise too (#336).

    The default cron fixture never populates ``fire_at``, ``last_fired_at``
    or ``last_skipped_at``, so those three of the page's six timestamps
    would go unexercised. Seeding a skipping one_off trigger renders every
    remaining branch and pins the exact ``YYYY-MM-DD HH:MM UTC`` shape.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    fire_at = datetime(2026, 6, 18, 9, 30, 12, 483920, tzinfo=UTC)
    last_fired = datetime(2026, 6, 17, 22, 5, 1, 12345, tzinfo=UTC)
    last_skipped = datetime(2026, 6, 18, 8, 0, 44, 900001, tzinfo=UTC)
    tid = _seed_trigger(
        tenant_id=_TENANT_A,
        kind=ScheduledTriggerKind.ONE_OFF.value,
        cron_expr=None,
        fire_at=fire_at,
        last_fired_at=last_fired,
        skip_count=2,
        last_skip_reason="previous run still in flight",
        last_skipped_at=last_skipped,
    )
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get(f"/ui/scheduler/{tid}")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    # The clock part has a span of its own, so a line never breaks inside it.
    times = re.sub(r"</?span[^>]*>", "", body)
    assert "2026-06-18 09:30 UTC</time>" in times  # fire_at
    assert "2026-06-17 22:05 UTC</time>" in times  # last_fired_at
    assert "2026-06-18 08:00 UTC</time>" in times  # last_skipped_at
    # The ISO instant stays machine-readable in the attribute.
    assert f'datetime="{fire_at.isoformat()}"' in body
    # Microsecond precision never reaches the visible text. The check reads
    # only the text between the tags: script and style blocks go with their
    # contents, and every tag goes with all its attributes, so a random
    # value in an attribute cannot match. The random trigger id is shown as
    # text, so it is taken out too.
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", "", body)
    visible = re.sub(r"(?s)<[^>]*>", " ", text).replace(str(tid), "")
    assert "483920" not in visible
    assert not re.search(r":\d{2}\.\d{6}", visible)
    assert "+00:00</" not in body


def test_detail_cross_tenant_is_404() -> None:
    """A trigger id belonging to another tenant is 404 (no existence leak)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_agent(tenant_id=_TENANT_B)
    other = _seed_trigger(tenant_id=_TENANT_B)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get(f"/ui/scheduler/{other}")
    finally:
        mock.stop()
    assert response.status_code == 404, response.text


def test_detail_hides_cancel_on_terminal_trigger() -> None:
    """A cancelled trigger's detail page does not render the cancel button."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A, status_value=ScheduledTriggerStatus.CANCELLED.value)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.get(f"/ui/scheduler/{tid}")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert f'hx-get="/ui/scheduler/{tid}/cancel"' not in response.text
    assert "terminal" in response.text.lower()


# ---------------------------------------------------------------------------
# Create modal -- RBAC gate
# ---------------------------------------------------------------------------


def test_create_modal_renders_for_tenant_admin() -> None:
    """A tenant_admin GET renders the create modal with the agent search field."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.get("/ui/scheduler/create")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert 'id="scheduler-create-modal"' in body
    assert 'hx-post="/ui/scheduler/create"' in body
    assert 'data-picker="agents" data-picker-writes="id"' in body
    assert "no agent definitions yet" not in body
    assert 'hx-post="/ui/scheduler/validate-cron"' in body  # live cron validation
    # #2340: the form's `find button[type=submit]` disabled-elt must be
    # disinherited so the descendant validate-cron POST does not inherit it
    # and log `... returned no matches!` on every debounced keystroke.
    assert 'hx-disinherit="hx-disabled-elt"' in body
    # #335: daisyUI v5 removed `form-control` / `label-text` /
    # `label-text-alt` (zero compiled rules) — the modal must use the
    # migrated flex-column label pattern instead.
    assert "form-control" not in body
    assert "label-text" not in body
    # One preview for the whole schedule part: a new day or time zone shows new runs.
    assert body.count('hx-post="/ui/scheduler/validate-cron"') == 1


def test_the_time_of_a_single_run_is_sent_in_utc() -> None:
    """The page loads the script that adds the UTC time to the form (#2339).

    The browser tests run the script (``tests/browser/automation_hub_browser.py``).
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        page = client.get("/ui/scheduler").text
        form = client.get("/ui/scheduler/create").text
    finally:
        mock.stop()
    assert "src/app/scheduler-create.js" in page
    assert 'name="fire_at_local"' in form
    # Without the script the server gets no time, and says so. It never guesses a zone.
    assert 'name="fire_at"' not in form


def test_create_modal_rejects_operator_with_403() -> None:
    """An operator (non-admin) GET on the create modal is 403'd server-side."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get("/ui/scheduler/create")
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# POST /ui/scheduler/validate-cron -- live validation + preview
# ---------------------------------------------------------------------------


def test_validate_cron_valid_renders_next_fire() -> None:
    """A valid cron expression renders a success line with a next-fire preview."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/validate-cron",
            data={"cron_expr": "*/15 * * * *", "timezone": "UTC"},
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert 'data-cron-valid="true"' in response.text


def test_validate_cron_invalid_renders_error() -> None:
    """An invalid (6-field) cron expression renders the typed error."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/validate-cron",
            data={"cron_expr": "* * * * * *", "timezone": "UTC"},
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert 'data-cron-valid="false"' in response.text


def test_validate_cron_rejects_operator_with_403() -> None:
    """The validate-cron endpoint is part of the create flow -- tenant_admin only."""
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.post(
            "/ui/scheduler/validate-cron",
            data={"cron_expr": "*/15 * * * *", "timezone": "UTC"},
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# POST /ui/scheduler/create -- submit
# ---------------------------------------------------------------------------


def test_create_submit_persists_cron_trigger_and_redirects() -> None:
    """A valid cron create persists the trigger and HX-Redirects to the list."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers["HX-Redirect"] == "/ui/scheduler"
    assert _trigger_count(_TENANT_A) == 1


def test_create_submit_one_off_utc_fire_at_persists_instant() -> None:
    """A one_off create with the JS-converted UTC ``fire_at`` stores that instant (#2339).

    The submit handler's client-side conversion posts a UTC ISO-8601 string
    (``...Z``) rather than the naive datetime-local value; the server honours
    the offset as-is. A CEST operator picking 11:00 local -> 09:00Z must land
    exactly 09:00Z, not 11:00Z (the 2h-off defect).
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "one_off",
                "agent_definition_id": str(_AGENT_ID),
                "fire_at": "2026-07-01T09:00:00.000Z",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert _trigger_count(_TENANT_A) == 1
    stored = _load_trigger_fire_at(_TENANT_A)
    assert stored is not None
    # Normalise to an aware UTC instant (the column may hydrate naive-UTC).
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=UTC)
    assert stored == datetime(2026, 7, 1, 9, 0, tzinfo=UTC)


def _load_trigger_work_refs(tenant_id: uuid.UUID) -> list[str | None]:
    from sqlalchemy import select

    async def _do() -> list[str | None]:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            stmt = select(ScheduledTrigger.work_ref).where(ScheduledTrigger.tenant_id == tenant_id)
            return list((await session.execute(stmt)).scalars().all())

    return asyncio.run(_do())


def _post_create_with_work_ref(work_ref: str) -> Any:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        return client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
                "work_ref": work_ref,
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()


def test_create_submit_cleans_the_ticket_id_of_the_form() -> None:
    """The create form strips the ticket id like every other door."""
    response = _post_create_with_work_ref("  CHG1  ")
    assert response.status_code == 204, response.text
    assert _load_trigger_work_refs(_TENANT_A) == ["CHG1"]


def test_create_submit_refuses_a_bad_ticket_id_before_a_trigger_is_stored() -> None:
    """An invisible character in the ticket id re-renders the modal; nothing is stored."""
    response = _post_create_with_work_ref("CHG\u200b1")
    assert response.status_code == 200, response.text
    assert "alert-error" in response.text
    assert "control or invisible characters" in response.text
    assert _trigger_count(_TENANT_A) == 0


def test_create_submit_invalid_cron_rerenders_modal_with_error() -> None:
    """An invalid cron expression re-renders the modal with a typed banner."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "not a cron",
                "timezone": "UTC",
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    # Re-rendered modal (200, not 204) with the alert banner; nothing persisted.
    assert response.status_code == 200, response.text
    assert 'id="scheduler-create-modal"' in response.text
    assert "alert-error" in response.text
    assert _trigger_count(_TENANT_A) == 0


def test_create_submit_input_less_cron_rerenders_modal_with_error() -> None:
    """A cron create with no inputs surfaces the 422 as a form-error banner (#2244)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert "alert-error" in response.text
    assert "non-empty user prompt" in response.text
    assert _trigger_count(_TENANT_A) == 0


def test_create_submit_event_persists_and_redirects() -> None:
    """A kind=event create persists the trigger and HX-Redirects to the list (#2878).

    Event triggers carry no ``inputs`` (the matcher synthesises a prompt from
    the matched event), so the create omits the inputs field and still succeeds.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "event",
                "agent_definition_id": str(_AGENT_ID),
                "event_filter": '{"connector_id": "bind9", "op_class": "write"}',
                "timezone": "UTC",
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers["HX-Redirect"] == "/ui/scheduler"
    assert _trigger_count(_TENANT_A) == 1


def test_create_submit_rejects_operator_with_403() -> None:
    """An operator POST to create is 403'd server-side (the hidden button is UX only)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text
    assert _trigger_count(_TENANT_A) == 0


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        (str(_AGENT_ID), "No agent definition with that id exists"),
        ("a typed name", "Pick an agent from the list."),
        ("", "Pick an agent from the list."),
    ],
)
def test_create_submit_unknown_agent_rerenders_modal(sent: str, message: str) -> None:
    """A create that names no agent of the tenant re-renders with an error."""
    _seed_tenant(_TENANT_A, "tenant-a")
    # No agent seeded -- the FK pre-flight fails.
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": sent,
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert "alert-error" in response.text
    assert message in response.text
    assert _trigger_count(_TENANT_A) == 0


def test_create_submit_without_csrf_is_403() -> None:
    """A create POST without the double-submit token is rejected by the middleware."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    client, mock, _csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "cron",
                "agent_definition_id": str(_AGENT_ID),
                "cron_expr": "0 9 * * *",
                "timezone": "UTC",
                "inputs": '{"prompt": "scheduled run"}',
                "in_flight_policy": "fail_into_audit",
            },
            headers={"HX-Request": "true"},  # no X-CSRF-Token
        )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# Cancel -- confirm modal + terminal submit
# ---------------------------------------------------------------------------


def test_cancel_modal_renders_terminal_confirm() -> None:
    """The cancel modal spells out that the action is permanent."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A)
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.get(f"/ui/scheduler/{tid}/cancel")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert 'id="scheduler-cancel-modal"' in body
    assert "permanent" in body.lower()
    assert "never fire again" in body.lower()
    assert "data-close-dialog" in body
    assert "onclick" not in body


def test_cancel_submit_cancels_trigger_and_redirects() -> None:
    """A tenant_admin cancel transitions the trigger to cancelled + HX-Redirects."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(f"/ui/scheduler/{tid}/cancel", headers=_form_headers(csrf))
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers["HX-Redirect"] == "/ui/scheduler"
    assert _load_trigger_status(_TENANT_A, tid) == ScheduledTriggerStatus.CANCELLED.value


def test_cancel_submit_on_fired_trigger_is_409_banner() -> None:
    """Cancelling an already-fired trigger re-renders the modal with the 409 banner."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(
        tenant_id=_TENANT_A,
        kind=ScheduledTriggerKind.ONE_OFF.value,
        cron_expr=None,
        fire_at=datetime(2026, 1, 1, tzinfo=UTC),
        status_value=ScheduledTriggerStatus.FIRED.value,
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(f"/ui/scheduler/{tid}/cancel", headers=_form_headers(csrf))
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert "already fired" in response.text.lower()
    # Status unchanged -- a fired trigger is terminal.
    assert _load_trigger_status(_TENANT_A, tid) == ScheduledTriggerStatus.FIRED.value


def test_cancel_submit_rejects_operator_with_403() -> None:
    """An operator POST to cancel is 403'd server-side; the trigger survives."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    tid = _seed_trigger(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.post(f"/ui/scheduler/{tid}/cancel", headers=_form_headers(csrf))
    finally:
        mock.stop()
    assert response.status_code == 403, response.text
    assert _load_trigger_status(_TENANT_A, tid) == ScheduledTriggerStatus.ACTIVE.value


def test_cancel_submit_cross_tenant_is_404() -> None:
    """A cancel against another tenant's trigger id is 404 (no existence leak)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_agent(tenant_id=_TENANT_B)
    other = _seed_trigger(tenant_id=_TENANT_B)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(f"/ui/scheduler/{other}/cancel", headers=_form_headers(csrf))
    finally:
        mock.stop()
    assert response.status_code == 404, response.text
    assert _load_trigger_status(_TENANT_B, other) == ScheduledTriggerStatus.ACTIVE.value


def test_create_submit_event_with_dashboard_pick_stores_filter() -> None:
    """The "Start on" pick makes the same stored filter as the API (#6182)."""
    from meho_backplane.db.models import CheckDashboard, ScheduledTrigger

    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    dashboard_id = uuid.uuid4()

    async def _seed_dashboard() -> None:
        async with get_sessionmaker()() as session:
            session.add(
                CheckDashboard(
                    id=dashboard_id,
                    tenant_id=_TENANT_A,
                    name="web",
                    description=None,
                    notify_email=None,
                    notify_min_state="critical",
                    created_by_sub="op-admin",
                )
            )
            await session.commit()

    async def _filters() -> list[dict[str, object] | None]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(ScheduledTrigger.event_filter))
            return list(rows.scalars().all())

    asyncio.run(_seed_dashboard())
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        form = client.get("/ui/scheduler/create")
        assert "Only when it gets worse" in form.text
        assert 'data-picker="dashboards" data-picker-writes="id"' in form.text
        assert "will not fire until an admin turns them on" not in form.text
        response = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "event",
                "agent_definition_id": str(_AGENT_ID),
                "start_on": "dashboard",
                "dashboard_ref": str(dashboard_id),
                "only_worsening": "true",
                "timezone": "UTC",
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
        missing = client.post(
            "/ui/scheduler/create",
            data={
                "kind": "event",
                "agent_definition_id": str(_AGENT_ID),
                "start_on": "dashboard",
                "dashboard_ref": str(uuid.uuid4()),
                "timezone": "UTC",
                "in_flight_policy": "fail_into_audit",
            },
            headers=_form_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert "does not exist in this tenant" in missing.text
    assert asyncio.run(_filters()) == [
        {"source": {"kind": "dashboard", "id": str(dashboard_id)}, "worsening": True}
    ]


# --- the schedule builder ------------------------------------------------------


def _admin_post(path: str, tenant_id: uuid.UUID = _TENANT_A, **fields: Any) -> Any:
    client, mock, csrf = _client_with_role(
        tenant_id=tenant_id, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        return client.post(path, data=fields, headers=_form_headers(csrf))
    finally:
        mock.stop()


def _create(tenant_id: uuid.UUID = _TENANT_A, **fields: Any) -> Any:
    base = {
        "kind": "cron",
        "agent_definition_id": str(_AGENT_ID),
        "prompt": "Check the backups.",
        "timezone": "UTC",
        "in_flight_policy": "fail_into_audit",
    }
    return _admin_post("/ui/scheduler/create", tenant_id, **base | fields)


def _stored() -> list[Any]:
    from meho_backplane.db.models import ScheduledTrigger

    async def _do() -> list[Any]:
        async with get_sessionmaker()() as session:
            return list((await session.scalars(select(ScheduledTrigger))).all())

    return asyncio.run(_do())


_WEEKLY = {"repeat": "weeks", "weekday": ["4", "1"], "at": "09:30", "timezone": "Europe/Vienna"}


def test_the_preview_and_the_saved_trigger_are_the_same_schedule() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    preview = _admin_post("/ui/scheduler/validate-cron", **_WEEKLY)
    assert "Every Monday and Thursday at 09:30" in preview.text
    assert "30 9 * * 1,4" in preview.text
    saved = _create(**_WEEKLY)
    assert saved.status_code == 204, saved.text
    [trigger] = _stored()
    assert (trigger.cron_expr, trigger.timezone) == ("30 9 * * 1,4", "Europe/Vienna")
    assert trigger.inputs == {"prompt": "Check the backups."}


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"repeat": "weeks", "at": "09:30"}, "Pick at least one day of the week."),
        ({"repeat": "weeks", "weekday": ["9"], "at": "09:30"}, "Pick the days from the list."),
        ({"repeat": "days", "at": "25:00"}, "Pick a time of day"),
        ({"repeat": "months", "at": "09:30", "month_day": "32"}, "from 1 to 31"),
        ({"repeat": "minutes", "every_minutes": "7"}, "Pick how many minutes"),
        ({"repeat": "never"}, "Pick how often it runs."),
        ({"repeat": "custom", "cron_expr": "0 0 31 2 *"}, "the date never comes"),
        ({"repeat": "days", "at": "09:30", "timezone": "Mars/Base"}, "does not know this time"),
        ({"repeat": "days", "at": "09:30", "timezone": "../../etc/passwd"}, "does not know this"),
    ],
)
def test_a_wrong_schedule_says_what_is_wrong_and_saves_nothing(
    fields: dict[str, Any], message: str
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    preview = _admin_post("/ui/scheduler/validate-cron", **fields)
    assert preview.status_code == 200, preview.text
    assert 'data-cron-valid="false"' in preview.text
    assert message in preview.text
    saved = _create(**fields)
    assert saved.status_code == 200, saved.text
    assert message in saved.text
    assert _stored() == []


def test_an_empty_cron_field_is_a_hint_in_the_preview_and_an_error_when_saved() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    preview = _admin_post("/ui/scheduler/validate-cron", repeat="custom", cron_expr=" ")
    assert "Enter 5 fields" in preview.text
    assert "text-error" not in preview.text
    assert "Enter a cron expression" in _create(repeat="custom", cron_expr=" ").text
    assert _stored() == []


def test_after_a_mistake_the_form_still_has_what_the_person_typed() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    page = _create(
        repeat="weeks",
        weekday=["2", "6"],
        at="",
        timezone="Asia/Tokyo",
        prompt="Look at <b>this</b>",
        in_flight_policy="resume",
        start_on="dashboard",
        work_ref="gh:example/ops#7",
    ).text
    assert "Look at &lt;b&gt;this&lt;/b&gt;" in page
    assert 'value="Asia/Tokyo"' in page
    assert 'value="gh:example/ops#7"' in page
    assert f'value="{_AGENT_ID}"' in page
    checked = re.findall(r'name="(\w+)" value="([^"]*)"[^>]*?checked', page)
    assert set(checked) == {
        ("kind", "cron"),
        ("repeat", "weeks"),
        ("weekday", "2"),
        ("weekday", "6"),
        ("in_flight_policy", "resume"),
        ("start_on", "dashboard"),
    }


_EVENT = {"kind": "event", "start_on": "custom"}
_DAILY = {"repeat": "days", "at": "09:00"}
_NOT_STORABLE = "has a character that MEHO cannot store"


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"prompt": "a\x00b"}, f"The prompt {_NOT_STORABLE}"),
        ({"inputs": r'{"site": "a\u0000b"}'}, f"More inputs {_NOT_STORABLE}"),
        ({"inputs": r'{"a\u0000b": 1}'}, f"More inputs {_NOT_STORABLE}"),
        ({"inputs": r'{"a": [1, {"b": ["\u0000"]}]}'}, f"More inputs {_NOT_STORABLE}"),
        ({"inputs": r'{"a": "\ud800"}'}, f"More inputs {_NOT_STORABLE}"),
        ({"inputs": '{"a": "b\x00"}'}, "More inputs must be valid JSON"),
        ({"inputs": '{"a": NaN}'}, "More inputs has a number that is not a real number"),
        ({"inputs": '{"a": [-1e999]}'}, "More inputs has a number that is not a real number"),
        ({"inputs": '{"a": ' + "9" * 5000 + "}"}, "More inputs must be valid JSON"),
        ({"inputs": '{"a": ' + "[" * 40 + "]" * 40 + "}"}, "More inputs has more than 32 levels"),
        ({"inputs": '{"a": ' + "[" * 8000 + "]" * 8000 + "}"}, "More inputs"),
        ({"inputs": '{"site": "north"'}, "More inputs must be valid JSON"),
        ({"inputs": '["north"]'}, "More inputs must be a JSON object"),
        ({"inputs": "null"}, "More inputs must be a JSON object"),
        ({"inputs": '{"prompt": "Another one."}'}, "The prompt is there twice"),
        ({"prompt": " ", "inputs": '{"prompt": " "}'}, "non-empty user prompt"),
        ({"prompt": "", "inputs": "{}"}, "non-empty user prompt"),
        (_EVENT | {"event_filter": r'{"type": "a\u0000"}'}, f"event_filter {_NOT_STORABLE}"),
        (_EVENT | {"event_filter": r'{"\u0000": "a"}'}, f"event_filter {_NOT_STORABLE}"),
        (_EVENT | {"event_filter": "[]"}, "event_filter must be a JSON object"),
        ({"work_ref": "CHG\x001"}, "control or invisible characters"),
        ({"timezone": "UTC\x00"}, "does not know this time zone"),
        ({"agent_definition_id": "\x00"}, "Pick an agent from the list."),
    ],
)
def test_text_that_cannot_be_stored_gives_the_form_back(
    fields: dict[str, Any], message: str
) -> None:
    """PostgreSQL has no NUL in JSONB, so without the check the save is a 500."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    answer = _create(**_DAILY | fields)
    assert answer.status_code == 200, answer.text
    assert 'id="scheduler-create-modal"' in answer.text
    alert = re.search(r'role="alert".*?<p>(.*?)</p>', answer.text, re.S)
    assert alert is not None
    assert message in alert[1]
    assert _stored() == []


@pytest.mark.parametrize(
    ("prompt", "inputs", "stored"),
    [
        (" Check it. ", "", {"prompt": "Check it."}),
        ("Check it.", " {} ", {"prompt": "Check it."}),
        ("Check it.", '{"site": "north"}', {"prompt": "Check it.", "site": "north"}),
        (
            "",
            '{"prompt": "From JSON.", "n": [1.5, null]}',
            {"prompt": "From JSON.", "n": [1.5, None]},
        ),
        ("Zeile 1\nZeile 2 \U0001f600", "", {"prompt": "Zeile 1\nZeile 2 \U0001f600"}),
        ("a", r'{"emoji": "\ud83d\ude00"}', {"prompt": "a", "emoji": "\U0001f600"}),
    ],
)
def test_the_prompt_and_more_inputs_are_saved_together(
    prompt: str, inputs: str, stored: dict[str, Any]
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    answer = _create(**_DAILY, prompt=prompt, inputs=inputs)
    assert answer.status_code == 204, answer.text
    [trigger] = _stored()
    assert trigger.inputs == stored


@pytest.mark.parametrize(
    "fields",
    [
        {"weekday": ["1", "2" * 17]},
        {"weekday": ["1"] * 17},
        {"work_ref": "x" * 257},
        {"prompt": "x" * 16385},
        {"inputs": "x" * 16385},
        {"event_filter": "x" * 16385},
        {"at": "0" * 17},
        {"cron_expr": "*" * 129},
        {"timezone": "x" * 65},
        {"agent_definition_id": "x" * 257},
    ],
)
def test_a_field_that_is_too_long_is_refused(fields: dict[str, Any]) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_agent(tenant_id=_TENANT_A)
    assert _create(**_WEEKLY | fields).status_code == 422
    assert _stored() == []


@pytest.mark.parametrize("kind", ["sensor", "dashboard"])
def test_an_event_on_a_check_of_another_tenant_is_refused(kind: str) -> None:
    """The id exists, but not in the tenant of the person."""
    from meho_backplane.db.models import CheckDashboard
    from tests.test_ui_health import _seed_sensor

    for tenant, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
        _seed_tenant(tenant, slug)
    _seed_agent(tenant_id=_TENANT_A)
    if kind == "sensor":
        theirs = _seed_sensor(tenant_id=_TENANT_B, name="cobalt-disk")
    else:
        theirs = uuid.uuid4()

        async def _do() -> None:
            async with get_sessionmaker()() as session, session.begin():
                session.add(
                    CheckDashboard(
                        id=theirs,
                        tenant_id=_TENANT_B,
                        name="cobalt-board",
                        notify_min_state="critical",
                        created_by_sub="op-admin",
                    )
                )

        asyncio.run(_do())
    fields = {"kind": "event", "start_on": kind}
    for bad in (str(theirs), "not-an-id"):
        answer = _create(**fields | {f"{kind}_ref": bad})
        assert answer.status_code == 200, answer.text
        assert "cobalt" not in answer.text
        assert 'role="alert"' in answer.text
    assert _stored() == []
    # An empty field means any check of the tenant.
    assert _create(**fields | {f"{kind}_ref": ""}).status_code == 204
    [trigger] = _stored()
    assert trigger.event_filter == {"source": {"kind": kind}}


# --- pages of the list ----------------------------------------------------------


def test_every_trigger_is_on_one_of_the_pages_and_no_other_tenant_is() -> None:
    for tenant, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
        _seed_tenant(tenant, slug)
    _seed_agent(tenant_id=_TENANT_A)
    ours = {str(_seed_trigger(tenant_id=_TENANT_A)) for _ in range(53)}
    client, mock, _ = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        first, second = (client.get(f"/ui/scheduler?offset={n}").text for n in (0, 50))
        gone = client.get("/ui/scheduler?offset=500")
        wrong = client.get("/ui/scheduler?offset=-1")
    finally:
        mock.stop()
    other, mock, _ = _client_with_role(
        tenant_id=_TENANT_B, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        theirs = other.get("/ui/scheduler").text
    finally:
        mock.stop()
    on = [{i for i in ours if i in page} for page in (first, second)]
    assert [len(part) for part in on] == [50, 3]
    assert on[0] | on[1] == ours
    assert "offset=50" in first
    assert "offset=50" not in second
    assert gone.status_code == 200
    assert wrong.status_code == 422
    assert not any(i in theirs for i in ours)
