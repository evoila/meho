# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the audit-query forensic console UI surface.

Initiative #1841 (G10.15 Audit-query forensic console), Task #1944 (T1).
The query page is the entry surface: a filter form over unbounded
``audit_log`` history, forward-cursor "Load more" paging, and one-click
pivots (who-touched / by-work-ref / replay).

Acceptance criteria on issue #1944 covered here:

* AC2(a): ``GET /ui/audit`` renders the filter form + first page for a
  session operator.
* AC2(b): ``GET /ui/audit/results?cursor=<next>`` returns the next page and
  the "Load more" link carries the new ``next_cursor``.
* AC2(c): a foreign-tenant row never appears (the substrate WHERE clause is
  ``tenant_id=session.tenant_id``).
* AC2(d): a tampered ``cursor`` resets to page 1, not a 500.
* AC2(e): a bad ``since`` shorthand renders an inline field error, not a 500.
* AC3: the replay pivot is ``TENANT_ADMIN``-only -- an operator-role lift
  renders it disabled; a ``tenant_admin`` lift renders it enabled and
  deep-linking to ``/ui/audit/sessions/{agent_session_id}/replay``.

Suite shape mirrors :mod:`backend.tests.test_ui_broadcast_feed` (the
session-cookie HTTP edge) and :mod:`backend.tests.test_ui_runbook_driver_opacity`
(the JWT-role-lift reconstruction for the admin/operator paths): a minimal
FastAPI app with the BFF middlewares + the UI router, SQLite-backed seeding,
and a pre-set session cookie.

The test module is named ``test_ui_audit_query`` (not ``test_ui_audit``):
``test_ui_audit.py`` is already taken by the unrelated BFF audit-thread
suite (#1216) that asserts every ``/ui/*`` GET writes an ``audit_log`` row.
This module follows the same flat ``test_ui_*.py`` convention.
"""

from __future__ import annotations

import asyncio
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditLog, Tenant
from meho_backplane.operations._audit import SESSION_FROM_CLIENT_KEY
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
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.work_ref_form import WORK_REF_REFUSED_HEADER
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from tests._oidc_jwt_helpers import mint_token as _mint_token
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from tests._oidc_jwt_helpers import public_jwks as _public_jwks

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_BACKPLANE_URL = "https://meho.test"
_DEFAULT_ISSUER = "https://keycloak.test/realms/meho"
_DEFAULT_AUDIENCE = "meho-backplane"

# Two stable tenant ids -- distinct values so the cross-tenant isolation
# assertion has concrete state.
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

#: The session's operator -- the JWT ``sub`` for the role-lift paths (must
#: match the seeded session's ``operator_sub`` or the lift fails the identity
#: check and degrades to operator).
_OPERATOR_SUB = "op-self"

#: A fixed base timestamp so the ``occurred_at`` ordering is deterministic.
_BASE = datetime(2026, 5, 14, 12, 0, 0, tzinfo=UTC)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test (read-surface baseline).

    Mirrors :func:`backend.tests.test_ui_runbook_driver_opacity._bff_env`.
    Cache + global-state resets run on setup and teardown so a failing test
    cannot leak ``_TEMPLATES`` / session-engine state into the next case.
    """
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
# Builders / seeding
# ---------------------------------------------------------------------------


def _build_app() -> FastAPI:
    """Construct a minimal FastAPI app wired for the audit UI tests."""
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
    """Insert one ``tenant`` row so FK + target-name joins resolve."""

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_audit_row(
    *,
    tenant_id: uuid.UUID,
    second: int,
    op_id: str = "vsphere.vm.list",
    op_class: str = "read",
    operator_sub: str = "op-actor",
    status_code: int = 200,
    work_ref: str | None = None,
    agent_session_id: uuid.UUID | None = None,
    row_id: uuid.UUID | None = None,
    event_class: str = "legacy_request",
    payload_extra: dict[str, object] | None = None,
) -> uuid.UUID:
    """Insert one ``audit_log`` row at ``_BASE + second``; return its id."""
    resolved_id = row_id or uuid.uuid4()

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                AuditLog(
                    id=resolved_id,
                    occurred_at=_BASE + timedelta(seconds=second),
                    operator_sub=operator_sub,
                    tenant_id=tenant_id,
                    method="POST",
                    path="/mcp",
                    status_code=status_code,
                    duration_ms=Decimal("1.0"),
                    payload={"op_id": op_id, "op_class": op_class, **(payload_extra or {})},
                    work_ref=work_ref,
                    agent_session_id=agent_session_id,
                    event_class=event_class,
                )
            )
        return resolved_id

    return asyncio.run(_do())


def _seed_rows(*, tenant_id: uuid.UUID, count: int, op_id: str = "vsphere.vm.list") -> None:
    """Seed *count* audit rows so paging has more than one page."""
    for i in range(count):
        _seed_audit_row(tenant_id=tenant_id, second=i, op_id=f"{op_id}.{i}")


# One keypair for the whole module. Every seeded session carries a real
# ``operator`` JWT signed with it (unless a test passes its own token), and
# the autouse fixture below serves its JWKS, so the console's operator gate
# can lift the role on every request.
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    _KEYPAIR = _make_rsa_keypair("ui-audit-test-kid")
_JWKS = _public_jwks(_KEYPAIR)


@pytest.fixture(autouse=True)
def _jwks_mock(_bff_env: None) -> Iterator[None]:
    """Serve the module keypair's JWKS so the operator role lift succeeds."""
    with respx.mock(assert_all_called=False) as mock:
        _mock_discovery_and_jwks(mock, _JWKS)
        yield


def _operator_token(operator_sub: str, tenant_id: uuid.UUID) -> str:
    """A real ``operator`` JWT for *operator_sub* signed with the module keypair."""
    return _mint_token(
        _KEYPAIR,
        sub=operator_sub,
        tenant_id=str(tenant_id),
        tenant_role=TenantRole.OPERATOR.value,
    )


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str = _OPERATOR_SUB,
    access_token: str | None = None,
    lifetime: timedelta = timedelta(hours=1),
) -> uuid.UUID:
    """Create a ``web_session`` row carrying *access_token*; return its UUID.

    Without *access_token* the row carries a real ``operator`` JWT, so the
    session passes the console's operator gate.
    """

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token=access_token or _operator_token(operator_sub, tenant_id),
                refresh_token="refresh-token-plaintext",
                lifetime=lifetime,
            )
            return decrypted.id

    return asyncio.run(_do())


def _authenticated_client(session_id: uuid.UUID) -> TestClient:
    """Return a TestClient with the session cookie pre-set."""
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client


def _role_session(
    role: TenantRole,
    *,
    operator_sub: str = _OPERATOR_SUB,
    tenant_id: uuid.UUID = _TENANT_A,
) -> tuple[uuid.UUID, dict[str, Any]]:
    """Seed a session whose access token is a real JWT carrying *role*.

    Returns the session id and the JWKS the role lift must reach. A
    ``TENANT_ADMIN`` token lifts to admin; an ``OPERATOR`` token decodes
    cleanly but is not admin.
    """
    access_token = _mint_token(
        _KEYPAIR,
        sub=operator_sub,
        tenant_id=str(tenant_id),
        tenant_role=role.value,
    )
    session_id = _seed_session_sync(
        tenant_id=tenant_id, operator_sub=operator_sub, access_token=access_token
    )
    return session_id, _JWKS


def _tampered_cursor() -> str:
    """A syntactically-valid-base64 but undecodable cursor token."""
    return "this-is-not-a-valid-cursor"


# ===========================================================================
# Authentication boundary
# ===========================================================================


def test_audit_page_unauthenticated_redirects_to_login() -> None:
    """``GET /ui/audit`` without a session 302s to the BFF login."""
    with respx.mock(assert_all_called=False):
        client = TestClient(_build_app(), follow_redirects=False)
        response = client.get("/ui/audit")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


# ===========================================================================
# AC2(a): page renders the filter form + first result page
# ===========================================================================


def test_audit_page_renders_form_and_first_page() -> None:
    """AC2(a): the page extends base.html, renders the filter form + rows."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="vsphere.vm.poweron")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit")

    assert response.status_code == 200, response.text
    body = response.text
    assert "<title>Audit" in body
    # Sidebar active-state on the Audit link.
    assert 'aria-current="page"' in body
    assert "menu-active" in body
    # The filter form + its fields.
    assert 'id="audit-filter-form"' in body
    assert 'name="target"' in body
    assert 'name="op_class"' in body
    assert 'name="since"' in body
    assert 'name="work_ref"' in body
    # The first result page rendered the seeded row.
    assert "vsphere.vm.poweron" in body
    # The form ``hx-get``s, so the page pairs the CSRF cookie (chassis
    # convention) -- mirrors broadcast/topology.
    assert CSRF_COOKIE_NAME in response.cookies


def test_audit_page_renders_empty_state_when_no_rows() -> None:
    """The empty-state copy renders when no audit rows match."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit")
    assert response.status_code == 200, response.text
    assert "No audit rows match these filters" in response.text


def test_audit_results_fragment_omits_page_chrome() -> None:
    """``GET /ui/audit/results`` returns the fragment, not the full page."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="k8s.pods.list")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    assert response.status_code == 200, response.text
    body = response.text
    assert "k8s.pods.list" in body
    # Fragment: no full-page chrome (<title>) / no filter form.
    assert "<title>" not in body
    assert 'id="audit-filter-form"' not in body


def test_audit_rows_name_their_tenant() -> None:
    """Every row in the list shows the tenant name from the tenant table (#5238)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="k8s.pods.list")
    _seed_audit_row(tenant_id=_TENANT_A, second=1, op_id="vsphere.vm.list")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    assert response.status_code == 200, response.text
    # The fragment has no sidebar, so each hit is one row's tenant label.
    assert response.text.count('data-tenant title="Tenant">Tenant tenant-a<') == 2


@pytest.mark.parametrize(
    ("name", "tenant_id", "expected"),
    [
        ("Team A", _TENANT_A, "Team A"),
        (None, _TENANT_A, str(_TENANT_A)),
        ("", _TENANT_A, str(_TENANT_A)),
        (None, None, "-"),
    ],
)
def test_tenant_label_falls_back_to_the_id(
    name: str | None, tenant_id: uuid.UUID | None, expected: str
) -> None:
    """The label is the tenant name, else the tenant id (#5238)."""
    from meho_backplane.ui.routes.audit.routes import _tenant_label

    assert _tenant_label(name, tenant_id) == expected


# ===========================================================================
# AC2(b): forward-cursor paging -- next page + advanced Load-more cursor
# ===========================================================================


# A ticket id that is valid only after cleaning: 256 characters with
# spaces around it, and 130 decomposed letters (260 before NFC, 130 after).
_PADDED_LONG_REF = "  " + "x" * 256 + "  "
_DECOMPOSED_REF = "A\u0308" * 130


@pytest.mark.parametrize("path", ["/ui/audit", "/ui/audit/results"])
@pytest.mark.parametrize(
    ("typed", "stored"),
    [(_PADDED_LONG_REF, "x" * 256), (_DECOMPOSED_REF, "\u00c4" * 130)],
    ids=["padded-256", "decomposed-130"],
)
def test_audit_work_ref_filter_counts_length_after_cleaning(
    path: str, typed: str, stored: str
) -> None:
    """The search box cleans first, then checks the length, like the REST filter."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="vsphere.vm.matching", work_ref=stored)
    _seed_audit_row(
        tenant_id=_TENANT_A, second=1, op_id="vsphere.vm.other", work_ref="gh:evoila/meho#99"
    )
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(path, params={"work_ref": typed})
    assert response.status_code == 200, response.text
    assert "vsphere.vm.matching" in response.text
    assert "vsphere.vm.other" not in response.text


@pytest.mark.parametrize("path", ["/ui/audit", "/ui/audit/results"])
@pytest.mark.parametrize(
    ("typed", "message"),
    [("CHG\u200b1", "control or invisible characters"), ("x" * 257, "at most 256 characters")],
    ids=["invisible", "too-long"],
)
def test_audit_work_ref_filter_refuses_a_bad_ticket_id(path: str, typed: str, message: str) -> None:
    """A refused value is a 422 page or fragment that shows the rule and lists no row."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_rows(tenant_id=_TENANT_A, count=1, op_id="vsphere.vm.seen")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(path, params={"work_ref": typed})
    assert response.status_code == 422, response.text
    assert response.headers[WORK_REF_REFUSED_HEADER] == "1"
    assert message in response.text
    assert "vsphere.vm.seen" not in response.text


def test_audit_load_more_refusal_replaces_the_results() -> None:
    """A refused value during "Load more" replaces the results, not the rows list.

    The pager appends its answer into the rows list. The refused answer is the
    whole results block, so the htmx headers send it to the results area.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_rows(tenant_id=_TENANT_A, count=1, op_id="vsphere.vm.seen")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        paged = client.get(
            "/ui/audit/results", params={"partial": "rows", "work_ref": "CHG\u200b1"}
        )
        searched = client.get("/ui/audit/results", params={"work_ref": "CHG\u200b1"})
    assert paged.status_code == 422, paged.text
    assert paged.headers[WORK_REF_REFUSED_HEADER] == "1"
    assert paged.headers["HX-Retarget"] == "#audit-results"
    assert paged.headers["HX-Reswap"] == "innerHTML"
    assert paged.text.count('id="audit-results-inner"') == 1
    assert "control or invisible characters" in paged.text
    assert "vsphere.vm.seen" not in paged.text
    # The search form already swaps the results; its answer needs no new target.
    assert searched.status_code == 422, searched.text
    assert "HX-Retarget" not in searched.headers
    assert "HX-Reswap" not in searched.headers


def test_audit_first_page_renders_load_more_when_more_rows() -> None:
    """A result set larger than one page renders a "Load more" with a cursor."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_rows(tenant_id=_TENANT_A, count=60)  # > _PAGE_SIZE (50)
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    assert response.status_code == 200, response.text
    body = response.text
    assert "Load more" in body
    assert "cursor=" in body
    assert "No more rows" not in body


def test_audit_cursor_returns_next_page_with_advanced_cursor() -> None:
    """AC2(b): ``?cursor=<next>`` returns the next page; Load-more advances.

    Page 1's "Load more" carries cursor C1. Re-fetching with that cursor
    returns the next page's rows (distinct from page 1) and the OOB pager
    re-render carries a NEW cursor C2 (strictly older), proving the forward
    cursor threads correctly.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    # 60 rows: second i -> occurred_at = base + i. Newest-first ordering means
    # page 1 is seconds 59..10 and page 2 starts at second 9.
    _seed_rows(tenant_id=_TENANT_A, count=60)
    session_id = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        page1 = client.get("/ui/audit/results")
        body1 = page1.text
        assert "vsphere.vm.list.59" in body1  # newest row on page 1
        assert "vsphere.vm.list.9" not in body1  # first row of page 2

        cursor1 = _extract_cursor(body1)
        page2 = client.get(f"/ui/audit/results?cursor={cursor1}&partial=rows")

    assert page2.status_code == 200, page2.text
    body2 = page2.text
    # Page 2 carries the next rows, not page 1's newest.
    assert "vsphere.vm.list.9" in body2
    assert "vsphere.vm.list.59" not in body2
    # The OOB pager re-render advanced the cursor (or collapsed to "No more").
    cursor2 = _extract_cursor(body2) if "Load more" in body2 else None
    assert cursor2 != cursor1


def _extract_cursor(body: str) -> str:
    """Pull the ``cursor=`` value out of a rendered "Load more" hx-get URL."""
    import re

    match = re.search(r"cursor=([^&\"]+)&partial=rows", body)
    assert match, f"no Load-more cursor found in body: {body[:500]!r}"
    return match.group(1)


def test_audit_last_page_shows_no_more_rows() -> None:
    """A single-page result set renders "No more rows", no "Load more"."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_rows(tenant_id=_TENANT_A, count=3)  # < _PAGE_SIZE
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    assert response.status_code == 200, response.text
    assert "No more rows" in response.text
    assert "Load more" not in response.text


# ===========================================================================
# AC2(c): tenant isolation -- a foreign-tenant row never appears
# ===========================================================================


def test_audit_never_surfaces_foreign_tenant_rows() -> None:
    """AC2(c): a tenant-B row never appears on a tenant-A session's results."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="tenant.a.only.op")
    _seed_audit_row(tenant_id=_TENANT_B, second=1, op_id="tenant.b.secret.op")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")

    assert response.status_code == 200, response.text
    body = response.text
    assert "tenant.a.only.op" in body
    assert "tenant.b.secret.op" not in body


# ===========================================================================
# AC2(d): a tampered cursor resets to page 1, not a 500
# ===========================================================================


def test_audit_tampered_cursor_resets_to_page_one() -> None:
    """AC2(d): a tampered ``cursor`` resets to page 1 (200), never a 500."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="audit.reset.probe")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/audit/results?cursor={_tampered_cursor()}")
    assert response.status_code == 200, response.text
    # Page 1 rows rendered despite the bad cursor (treated as "start over").
    assert "audit.reset.probe" in response.text


# ===========================================================================
# AC2(e): a bad ``since`` shorthand renders an inline field error, not a 500
# ===========================================================================


def test_audit_bad_since_renders_inline_error_not_500() -> None:
    """AC2(e): a bad ``since`` shorthand renders an inline error, not a 500."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0)
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results?since=not-a-duration")
    assert response.status_code == 200, response.text
    body = response.text
    assert "Could not parse the time window" in body


#: A ``since`` filter older than :data:`_BASE`, so the counters see every seeded row.
_SINCE_BEFORE_BASE = "2000-01-01T00:00:00Z"


def _seed_one_row_per_class() -> None:
    """Seed one execution, one decision and two legacy rows in tenant A."""
    _seed_audit_row(
        tenant_id=_TENANT_A, second=0, op_id="vsphere.vm.poweron", event_class="operation_execution"
    )
    _seed_audit_row(
        tenant_id=_TENANT_A, second=1, op_id="vault.kv.put", event_class="policy_decision"
    )
    _seed_audit_row(tenant_id=_TENANT_A, second=2, op_id="legacy.one")
    _seed_audit_row(tenant_id=_TENANT_A, second=3, op_id="legacy.two")


def _count_badge(body: str, event_class: str) -> str:
    """Return the text of the counter badge for *event_class*."""
    marker = f'data-event-class="{event_class}"'
    start = body.index(marker)
    return body[start : body.index("</li>", start)]


def test_audit_event_class_filter_and_counters() -> None:
    """The record type filter narrows rows; the counters show every class (#3747).

    Old rows stay ``legacy_request`` ("Legacy row"); nothing is guessed from
    their method or path.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_one_row_per_class()
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        page = client.get("/ui/audit")
        counted = client.get(f"/ui/audit/results?since={_SINCE_BEFORE_BASE}")
        filtered = client.get(
            f"/ui/audit/results?event_class=policy_decision&since={_SINCE_BEFORE_BASE}"
        )

    assert page.status_code == 200, page.text
    assert 'name="event_class"' in page.text
    assert "Legacy row" in page.text
    # With no since filter the counters cover only the last 24 hours, so
    # the seeded rows (older than that) are not counted, and the page says so.
    assert ">0<" in _count_badge(page.text, "legacy_request")
    assert "last 24 hours" in page.text

    assert counted.status_code == 200, counted.text
    assert ">1<" in _count_badge(counted.text, "operation_execution")
    assert ">1<" in _count_badge(counted.text, "policy_decision")
    assert ">0<" in _count_badge(counted.text, "security_event")
    assert ">2<" in _count_badge(counted.text, "legacy_request")
    assert "last 24 hours" not in counted.text

    assert filtered.status_code == 200, filtered.text
    assert "vault.kv.put" in filtered.text
    assert "vsphere.vm.poweron" not in filtered.text
    assert "legacy.one" not in filtered.text
    # The counters ignore the class filter, so the other classes stay visible.
    assert ">2<" in _count_badge(filtered.text, "legacy_request")


def test_audit_unknown_event_class_renders_inline_error_not_500() -> None:
    """An unknown record type is an inline filter error, never a 500."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results?event_class=bogus")
    assert response.status_code == 200, response.text
    assert "Unknown event class" in response.text


def test_audit_results_rejects_unknown_partial() -> None:
    """A foreign ``partial`` value is a 422, not a silently-coerced render."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results?partial=bogus")
    assert response.status_code == 422, response.text


# ===========================================================================
# AC3: the replay pivot is TENANT_ADMIN-only
# ===========================================================================


def test_replay_pivot_disabled_for_operator() -> None:
    """AC3: an operator-role lift renders the replay pivot disabled.

    The session carries an ``operator`` token, so the replay pivot renders
    disabled with a tooltip -- not an enabled deep-link.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    session_uuid = uuid.uuid4()
    _seed_audit_row(
        tenant_id=_TENANT_A, second=0, op_id="agent.session.op", agent_session_id=session_uuid
    )
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")

    assert response.status_code == 200, response.text
    body = response.text
    # The disabled pivot renders (btn-disabled + tooltip); no enabled
    # deep-link to the replay surface.
    assert "btn-disabled" in body
    assert "tenant_admin role" in body
    assert f"/ui/audit/sessions/{session_uuid}/replay" not in body


def test_replay_pivot_enabled_for_tenant_admin() -> None:
    """AC3: a tenant_admin lift renders the replay pivot enabled + deep-linked."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_uuid = uuid.uuid4()
    _seed_audit_row(
        tenant_id=_TENANT_A, second=0, op_id="agent.session.op", agent_session_id=session_uuid
    )
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)

    mock = respx.mock(assert_all_called=False)
    mock.start()
    try:
        _mock_discovery_and_jwks(mock, jwks)
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    finally:
        mock.stop()

    assert response.status_code == 200, response.text
    body = response.text
    # The enabled pivot deep-links to the T3 replay surface for this session.
    assert f"/ui/audit/sessions/{session_uuid}/replay" in body


def test_replay_pivot_absent_when_row_has_no_session() -> None:
    """A row with no ``agent_session_id`` renders no replay pivot at all."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="no.session.op")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)

    mock = respx.mock(assert_all_called=False)
    mock.start()
    try:
        _mock_discovery_and_jwks(mock, jwks)
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    finally:
        mock.stop()

    assert response.status_code == 200, response.text
    # No replay affordance (enabled or disabled) for a session-less row.
    assert "/replay" not in response.text


def test_replay_pivot_absent_for_cli_login_session_row() -> None:
    """A row whose session id came from the CLI renders no replay pivot.

    The link "Replay agent session" shows only on a row of an agent session.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    agent_session = uuid.uuid4()
    cli_session = uuid.uuid4()
    _seed_audit_row(
        tenant_id=_TENANT_A, second=0, op_id="agent.session.op", agent_session_id=agent_session
    )
    _seed_audit_row(
        tenant_id=_TENANT_A,
        second=1,
        op_id="cli.session.op",
        agent_session_id=cli_session,
        payload_extra={SESSION_FROM_CLIENT_KEY: True},
    )
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)

    mock = respx.mock(assert_all_called=False)
    mock.start()
    try:
        _mock_discovery_and_jwks(mock, jwks)
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")
    finally:
        mock.stop()

    assert response.status_code == 200, response.text
    body = response.text
    assert "cli.session.op" in body
    assert f"Replay agent session {agent_session}" in body
    assert f"/ui/audit/sessions/{cli_session}/replay" not in body
    assert f"Replay agent session {cli_session}" not in body


# ===========================================================================
# Pivots: who-touched / by-work-ref deep-links
# ===========================================================================


def test_who_touched_and_work_ref_pivots_render() -> None:
    """A row with a target + work_ref renders both filter-bound pivots."""
    _seed_tenant(_TENANT_A, "tenant-a")
    # A target name resolves via the LEFT JOIN; seed a target row + an audit
    # row referencing it so target_name is denormalized onto the entry.
    target_id = _seed_target(tenant_id=_TENANT_A, name="example-vcenter")
    _seed_audit_row_with_target(
        tenant_id=_TENANT_A,
        second=0,
        target_id=target_id,
        work_ref="gh:evoila/meho#1",
    )
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/audit/results")

    assert response.status_code == 200, response.text
    body = response.text
    # who-touched pivot binds the target; by-work-ref binds the ref.
    assert "/ui/audit?target=example-vcenter" in body
    assert "work_ref=gh" in body  # urlencoded; the gh: prefix survives


def _seed_target(*, tenant_id: uuid.UUID, name: str) -> uuid.UUID:
    """Insert one ``targets`` row so the audit-row LEFT JOIN resolves a name."""
    from meho_backplane.db.models import Target

    target_id = uuid.uuid4()

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                Target(
                    id=target_id,
                    tenant_id=tenant_id,
                    name=name,
                    product="vsphere",
                    host="vcenter.example.com",
                )
            )
        return target_id

    return asyncio.run(_do())


def _seed_audit_row_with_target(
    *,
    tenant_id: uuid.UUID,
    second: int,
    target_id: uuid.UUID,
    work_ref: str | None = None,
) -> uuid.UUID:
    """Insert one audit row bound to *target_id* (so target_name resolves)."""
    row_id = uuid.uuid4()

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                AuditLog(
                    id=row_id,
                    occurred_at=_BASE + timedelta(seconds=second),
                    operator_sub="op-actor",
                    tenant_id=tenant_id,
                    target_id=target_id,
                    method="POST",
                    path="/mcp",
                    status_code=200,
                    duration_ms=Decimal("1.0"),
                    payload={"op_id": "vsphere.vm.poweron", "op_class": "write"},
                    work_ref=work_ref,
                )
            )
        return row_id

    return asyncio.run(_do())


# ===========================================================================
# Role floor: read_only gets 403 on every audit page, and no row is read
# ===========================================================================


@pytest.mark.parametrize(
    "path",
    ["/ui/audit", "/ui/audit/results", "/ui/audit/my-recent", "/ui/audit/show/{audit_id}"],
)
def test_audit_pages_read_only_forbidden_403_no_rows(path: str) -> None:
    """A ``read_only`` session gets ``403 operator_required``; no audit row reaches the body.

    The console audit pages sit on the same ``operator`` floor as the REST
    audit routes (``require_role(TenantRole.OPERATOR)``), so a ``read_only``
    person reads no audit row through the console either.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    audit_id = _seed_audit_row(tenant_id=_TENANT_A, second=0, op_id="hidden.from.readers")
    session_id, jwks = _role_session(TenantRole.READ_ONLY)
    with respx.mock(assert_all_called=False) as mock:
        _mock_discovery_and_jwks(mock, jwks)
        client = _authenticated_client(session_id)
        response = client.get(path.format(audit_id=audit_id))
    assert response.status_code == 403, response.text
    assert response.json() == {"detail": "operator_required"}
    assert "hidden.from.readers" not in response.text


# ---------------------------------------------------------------------------
# The one-line summary of a row
# ---------------------------------------------------------------------------

_SUMMARY_P = '<p class="text-xs leading-snug [overflow-wrap:anywhere] '


def _results_body() -> str:
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        response = _authenticated_client(session_id).get("/ui/audit/results")
    assert response.status_code == 200, response.text
    return response.text


def _summary_lines(body: str) -> list[str]:
    """Each summary paragraph as ``<tone class>|<text>``."""
    lines = []
    for chunk in body.split(_SUMMARY_P)[1:]:
        tone, rest = chunk.split('">', 1)
        lines.append(f"{tone}|{rest.split('</p>', 1)[0].strip()}")
    return lines


def test_audit_list_shows_no_summary_for_a_row_the_drawer_withholds() -> None:
    """An ``audit.query`` row stored as ``read`` is still withheld, as in the drawer."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(
        tenant_id=_TENANT_A,
        second=0,
        op_id="audit.query",
        op_class="read",
        payload_extra={"reason": "looking for the operator of a change"},
    )
    body = _results_body()

    assert "audit.query" in body
    assert "looking for the operator of a change" not in body
    assert _summary_lines(body) == []


def test_audit_list_shows_the_stored_error_code_of_a_failed_row_in_red() -> None:
    """The dispatcher stores the error under ``payload["error"]``; the list reads it."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(
        tenant_id=_TENANT_A,
        second=0,
        op_id="vsphere.vm.poweron",
        op_class="write",
        status_code=502,
        payload_extra={"error": {"error_code": "upstream_unreachable"}},
    )
    body = _results_body()

    assert _summary_lines(body) == ["text-error|upstream_unreachable"]


def test_audit_list_shows_the_reason_of_an_approved_row_as_plain_text() -> None:
    """A ``reason`` on a successful decision row is not shown in red."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(
        tenant_id=_TENANT_A,
        second=0,
        op_id="vsphere.vm.poweron",
        op_class="write",
        status_code=200,
        payload_extra={"reason": "covered by a standing grant"},
    )
    body = _results_body()

    assert _summary_lines(body) == ["text-muted|covered by a standing grant"]
    assert "text-error" not in body


def _seed_denied_row(second: int, reason_code: str, reason: str) -> None:
    _seed_audit_row(
        tenant_id=_TENANT_A,
        second=second,
        op_id="vsphere.vm.poweron",
        op_class="write",
        status_code=403,
        payload_extra={
            "error": {"error_code": "denied", "reason_code": reason_code, "reason": reason}
        },
    )


def test_audit_list_tells_a_missing_role_from_a_refused_grant() -> None:
    """A denied row shows its reason code and reason, not only ``denied``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_denied_row(0, "role_insufficient", "the role Reader cannot change targets")
    _seed_denied_row(1, "agent_grant_denied", "no grant covers this target")
    body = _results_body()

    assert sorted(_summary_lines(body)) == [
        "text-error|denied (agent_grant_denied): no grant covers this target",
        "text-error|denied (role_insufficient): the role Reader cannot change targets",
    ]


def test_audit_presets_keep_the_full_page_address() -> None:
    """The results fragment pushes ``/ui/audit?...``, and that address opens the full page."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        fragment = client.get(
            "/ui/audit/results",
            params={"since": "24h", "target": "", "result_status": "error"},
        )
        pushed = fragment.headers["HX-Push-Url"]
        page = client.get(pushed)
        more = client.get("/ui/audit/results", params={"since": "24h", "partial": "rows"})

    assert fragment.status_code == 200, fragment.text
    assert pushed == "/ui/audit?result_status=error&since=24h"
    assert page.status_code == 200, page.text
    assert 'id="audit-filter-form"' in page.text
    assert 'value="24h"' in page.text.split('x-ref="sinceInput"', 1)[1].split("/>", 1)[0]
    # "Load more" appends rows and leaves the address as it is.
    assert "HX-Push-Url" not in more.headers


def test_audit_time_buttons_follow_the_since_value() -> None:
    """The highlighted time button is bound to the Since value, also after a manual edit."""
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        response = _authenticated_client(session_id).get("/ui/audit?since=24h")
    assert response.status_code == 200, response.text
    body = response.text

    form = body.split('id="audit-filter-form"', 1)[1].split(">", 1)[0]
    assert "this.since = this.$refs.sinceInput ? this.$refs.sinceInput.value : ''" in form
    assert "this.since = el.value;" in form
    for preset in ("1h", "24h", "7d", "30d"):
        button = body.split(f'data-since-preset="{preset}"', 1)[0].rsplit("<button", 1)[1]
        assert f":class=\"since === '{preset}' ? 'btn-primary'" in button
        # No server-side highlight that a click could leave behind.
        assert "btn-primary" not in button.split(":class=", 1)[0]
    since_input = body.split('x-ref="sinceInput"', 1)[1].split("/>", 1)[0]
    assert 'x-on:input="since = $event.target.value"' in since_input
    assert 'value="24h"' in since_input


def test_audit_address_keeps_a_filter_value_with_spaces() -> None:
    """A reload of the pushed address shows the same rows as the filter answer."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_audit_row(
        tenant_id=_TENANT_A, second=0, op_id="vsphere.vm.of.op.actor", operator_sub="op actor"
    )
    _seed_audit_row(
        tenant_id=_TENANT_A, second=1, op_id="vsphere.vm.of.actor", operator_sub="actor"
    )
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        fragment = client.get("/ui/audit/results", params={"principal": " actor"})
        pushed = fragment.headers["HX-Push-Url"]
        page = client.get(pushed)

    assert fragment.status_code == 200, fragment.text
    assert page.status_code == 200, page.text
    assert pushed == "/ui/audit?principal=+actor"
    for body in (fragment.text, page.text):
        assert "vsphere.vm.of.op.actor" in body
        assert "vsphere.vm.of.actor" not in body
