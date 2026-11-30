# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the Memory UI create modal + scope-promotion flow.

Initiative #341 (G10.4 Memory UI), Task #878 (G10.4-T2). The
acceptance criteria on issue #878 are:

* "+" opens the create modal; the scope selector shows only writable
  scopes (RBAC); submit POSTs ``/api/v1/memory``; modal closes + list
  updates; the debounced server-side Markdown preview works.
* Scope-promotion modal: operator promotes own user-scoped ->
  user x tenant; ``tenant_admin`` -> tenant; calls G5.2 promote; the
  promotion writes an audit row (assert).
* Promotion is idempotent (re-promote to the same scope is a no-op,
  per G5.2).
* CSRF enforced; cross-user/cross-tenant isolation holds.

The suite mirrors :mod:`backend.tests.test_ui_memory_list`'s fixture
shape: ``_build_app`` wires a minimal FastAPI app with the chassis
middlewares (incl. :class:`AuditMiddleware` for the audit-row
assertion) + the BFF auth router + the UI router; ``_seed_session_sync``
writes a ``web_session`` row carrying a real Keycloak-minted access
token; ``_authenticated_client`` returns a TestClient + a respx mock
+ the CSRF token. Helpers diverge from the T1 suite in two ways:

1. The audit-row assertion (only in the promote tests) queries the
   ``audit_log`` table directly after the request commits so the
   "promotion writes an audit row" AC is provable, not implied.
2. The embedding service is mocked for every create + promote test
   because :meth:`MemoryService.remember` (called by the create
   handler) and :meth:`MemoryService.promote` (called by the
   promote handler -- which inserts the target row via
   :func:`index_document`) both trigger an embedding pass on the
   new body.
"""

from __future__ import annotations

import asyncio
import re
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch as _patch
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException

from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditLog, Document, Tenant
from meho_backplane.memory._internal import (
    MEMORY_SOURCE,
    build_metadata,
    encode_source_id,
)
from meho_backplane.memory.schemas import MemoryScope, kind_for_scope
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import (
    SESSION_COOKIE_NAME,
    UISessionMiddleware,
    ui_session_expired_exception_handler,
)
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth import flow as oauth_flow
from meho_backplane.ui.auth.flow import (
    clear_discovery_cache,
    reset_verifier_store_for_testing,
)
from meho_backplane.ui.auth.session_store import (
    create_session,
    load_session,
    reset_fernet_cache_for_testing,
)
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware, mint_csrf_token
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import (
    AUDIENCE as _DEFAULT_AUDIENCE,
)
from tests._oidc_jwt_helpers import (
    ISSUER as _DEFAULT_ISSUER,
)
from tests._oidc_jwt_helpers import (
    make_rsa_keypair as _make_rsa_keypair,
)
from tests._oidc_jwt_helpers import (
    mint_token as _mint_token,
)
from tests._oidc_jwt_helpers import (
    mock_discovery_and_jwks as _mock_discovery_and_jwks,
)
from tests._oidc_jwt_helpers import (
    public_jwks as _public_jwks,
)
from tests.conftest import mint_token as _mint_token_with_ttl

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_BACKPLANE_URL = "https://meho.test"

#: Two stable tenant ids for the cross-tenant isolation assertion.
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

#: Two stable operator subs for the cross-user isolation assertion.
_OP_A = "op-alice"
_OP_B = "op-bob"


class _TokenEndpointStub:
    """Mutable transport double for Authlib 1.8's httpx2 token client."""

    def __init__(self) -> None:
        self.response: httpx2.Response | Exception | None = None
        self.calls: list[httpx2.Request] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)


_token_endpoint_stub = _TokenEndpointStub()


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test.

    Mirrors :func:`backend.tests.test_ui_memory_list._bff_env`.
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
    _token_endpoint_stub.response = None
    _token_endpoint_stub.calls.clear()

    async def _handle(request: httpx2.Request) -> httpx2.Response:
        _token_endpoint_stub.calls.append(request)
        assert request.method == "POST"
        assert str(request.url) == _TOKEN_ENDPOINT
        response = _token_endpoint_stub.response
        assert response is not None, "configure the Authlib token transport in this test"
        if isinstance(response, Exception):
            raise response
        return response

    class _TestOAuth2Client(oauth_flow.AsyncOAuth2Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx2.MockTransport(_handle)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(oauth_flow, "AsyncOAuth2Client", _TestOAuth2Client)
    yield
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


def _build_app() -> FastAPI:
    """Construct a minimal FastAPI app wired for the create / promote tests.

    Mirrors :func:`backend.tests.test_ui_memory_list._build_app` with
    one addition: :class:`AuditMiddleware` is wired so the promote
    audit-row assertion can read back the row the chassis middleware
    commits. The other UI tests don't need it because their handlers
    don't bind ``operator_sub`` -- T1 routes are pre-G10.4 audit
    wiring -- but T2's promote handler explicitly binds contextvars
    so the chassis middleware writes the row.
    """
    app = FastAPI()
    # Order is outer-to-inner via add_middleware: the LAST add_middleware
    # call is the OUTERMOST. The chassis production stack puts
    # AuditMiddleware closest to the app (writes after handler runs)
    # and the CSRF + UISession middlewares outside that. We mirror
    # that ordering here.
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    # The #1694 app-level handler maps a `401 session_expired` on a
    # `/ui/*` path to a `302 -> /ui/auth/login` for HTML requests (and
    # keeps the structured JSON body for fetch callers), exactly as
    # `meho_backplane.main` registers it. Wiring it here lets the
    # refresh-failure tests below assert the real login-redirect
    # contract the memory write path inherits through the seam. It is
    # inert for every other test: only `session_expired` on `/ui/*`
    # matches; all other HTTPExceptions delegate to FastAPI's stock
    # handler byte-for-byte.
    app.add_exception_handler(StarletteHTTPException, ui_session_expired_exception_handler)
    app.mount(
        "/ui/static",
        StaticFiles(directory=str(static_root_dir()), check_dir=False),
        name="ui_static",
    )
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


def _seed_tenant(tenant_id: uuid.UUID, slug: str) -> None:
    """Insert one ``tenant`` row so the document tenant FK resolves."""

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_memory(
    *,
    tenant_id: uuid.UUID,
    scope: MemoryScope,
    slug: str,
    body: str,
    user_sub: str | None = None,
    target_name: str | None = None,
    tags: list[str] | None = None,
) -> uuid.UUID:
    """Persist one memory row directly via the documents table.

    Bypasses :class:`MemoryService.remember` so the test doesn't need
    to mock the embedding service for the seeded body. Returns the
    seeded :class:`Document.id`.
    """
    metadata = build_metadata(
        caller_metadata={"tags": list(tags)} if tags else None,
        scope=scope,
        user_sub=user_sub or "",
        target_name=target_name,
        expires_at=None,
    )
    source_id = encode_source_id(
        scope=scope,
        user_sub=user_sub or "",
        target_name=target_name,
        slug=slug,
    )
    doc_id = uuid.uuid4()

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                Document(
                    id=doc_id,
                    tenant_id=tenant_id,
                    source=MEMORY_SOURCE,
                    source_id=source_id,
                    kind=kind_for_scope(scope),
                    body=body,
                    body_hash=f"sha256:test:{doc_id}",
                    embedding=[0.0] * 384,
                    doc_metadata=metadata,
                    tokens=len(body.split()),
                ),
            )

    asyncio.run(_do())
    return doc_id


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    access_token: str,
    operator_sub: str,
) -> uuid.UUID:
    """Create a ``web_session`` row carrying *access_token* and return its UUID."""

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
    """Mint a stable RSA-2048 keypair + the matching JWKS document."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        keypair = _make_rsa_keypair("ui-memory-create-promote-test-kid")
    return keypair, _public_jwks(keypair)


def _authenticated_client(
    *,
    session_id: uuid.UUID,
    jwks: dict[str, Any],
    with_csrf: bool = False,
) -> tuple[TestClient, respx.MockRouter, str]:
    """Return a TestClient + a respx mock + a CSRF token."""
    mock = respx.mock(assert_all_called=False)
    mock.start()
    _mock_discovery_and_jwks(mock, jwks)
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    csrf_token = mint_csrf_token(str(session_id))
    if with_csrf:
        client.cookies.set(CSRF_COOKIE_NAME, csrf_token)
    return client, mock, csrf_token


def _csrf_headers(token: str) -> dict[str, str]:
    """Return the headers a state-changing HTMX request carries."""
    return {"X-CSRF-Token": token, "HX-Request": "true"}


#: The Keycloak token endpoint the BFF refresh grant POSTs to. Derived
#: from the same fixture issuer the JWKS stub uses so a discovery lookup
#: routes here. Absent from `_mock_discovery_and_jwks` (which only stubs
#: discovery + JWKS), so the refresh-path tests below stub it explicitly.
_TOKEN_ENDPOINT = f"{_DEFAULT_ISSUER}/protocol/openid-connect/token"


def _mint_expired_access_token(keypair: Any, *, sub: str, tenant_id: uuid.UUID) -> str:
    """Mint an access token whose ``exp`` is 120 s in the past.

    The offset clears the chassis JWT chain's default ``exp`` leeway
    (30 s), so ``verify_jwt_for_audience`` classifies it as
    ``token_expired`` -- the exact 401 the reactive refresh leg
    (:func:`verify_access_token_with_refresh`) catches. Uses the
    ``conftest`` minter (aliased ``_mint_token_with_ttl``) because the
    ``_oidc_jwt_helpers`` minter hard-codes ``exp = now + 3600`` with no
    knob; both share the same fixture issuer + audience, so the token is
    otherwise identical to the happy-path one.
    """
    return _mint_token_with_ttl(
        keypair,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=TenantRole.OPERATOR.value,
        expires_in=-120,
    )


def _refresh_grant_response(access_token: str) -> httpx2.Response:
    """Build a well-formed RFC 6749 § 6 refresh-grant token response."""
    return httpx2.Response(
        200,
        json={
            "access_token": access_token,
            "refresh_token": "refresh-token-rotated",
            "expires_in": 300,
            "token_type": "Bearer",
        },
    )


def _mock_token_endpoint(
    mock: respx.MockRouter,
    *,
    response: httpx2.Response | Exception,
) -> _TokenEndpointStub:
    """Stub discovery and configure the Authlib 1.8 token transport.

    ``respx`` continues to serve discovery/JWKS via ``httpx``. Authlib 1.8
    sends the refresh grant via a separate ``httpx2`` client, configured by
    the autouse fixture. The returned stub retains the one-call assertion.
    """
    # `_fetch_discovery_doc` requires BOTH `authorization_endpoint` and
    # `token_endpoint`; the base `_mock_discovery_and_jwks` stub carries
    # neither, so override the discovery route with a complete doc. respx
    # resolves the most-recently-registered matching route, so this wins.
    mock.get(f"{_DEFAULT_ISSUER}/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": _DEFAULT_ISSUER,
                "authorization_endpoint": f"{_DEFAULT_ISSUER}/protocol/openid-connect/auth",
                "token_endpoint": _TOKEN_ENDPOINT,
                "jwks_uri": f"{_DEFAULT_ISSUER}/protocol/openid-connect/certs",
            },
        ),
    )
    _token_endpoint_stub.response = response
    return _token_endpoint_stub


def _load_session_tokens(session_id: uuid.UUID) -> tuple[str, str]:
    """Return the ``(access_token, refresh_token)`` currently on the row.

    Reads the decrypted pair back through :func:`load_session` so the
    refresh-and-retry test can prove the tokens rotated (RFC 9700 § 4.14
    one-time-use) -- not merely that the request succeeded.
    """

    async def _do() -> tuple[str, str]:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await load_session(session, session_id)
            assert decrypted is not None, "session row vanished under the refresh test"
            return decrypted.access_token, decrypted.refresh_token

    return asyncio.run(_do())


def _stub_embedding_service() -> Any:
    """Return a context manager that stubs the embedding service.

    :func:`index_document` calls :func:`get_embedding_service` and
    invokes ``.encode_one(body)`` to compute the new row's
    embedding. The create + promote tests don't depend on the
    embedding model wheel; stubbing the factory to return a fixed
    384-dim vector keeps the tests fast and deterministic.
    """
    return _patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=type("_Stub", (), {"encode_one": AsyncMock(return_value=[0.0] * 384)})(),
    )


def _count_documents(tenant_id: uuid.UUID, scope: MemoryScope) -> int:
    """Return how many ``documents`` rows exist for ``(tenant, scope)``."""

    async def _do() -> int:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            result = await session.execute(
                select(Document).where(
                    Document.tenant_id == tenant_id,
                    Document.source == MEMORY_SOURCE,
                    Document.kind == kind_for_scope(scope),
                )
            )
            return len(list(result.scalars().all()))

    return asyncio.run(_do())


def _document_expires_at(tenant_id: uuid.UUID, scope: MemoryScope) -> str | None:
    """Return ``doc_metadata['expires_at']`` of the single ``(tenant, scope)`` row.

    The create-submit default-TTL tests (#1697) assert what actually
    landed on the persisted row -- not what the handler passed
    downstream -- because the UI suite runs the real
    :meth:`MemoryService.remember` (only the embedding service is
    stubbed). Asserts exactly one row exists so a silently-failed
    persist can't masquerade as "no expiry was set".
    """

    async def _do() -> str | None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            result = await session.execute(
                select(Document).where(
                    Document.tenant_id == tenant_id,
                    Document.source == MEMORY_SOURCE,
                    Document.kind == kind_for_scope(scope),
                )
            )
            rows = list(result.scalars().all())
            assert len(rows) == 1, (
                f"expected exactly one ({tenant_id}, {scope}) row, got {len(rows)}"
            )
            value = rows[0].doc_metadata.get("expires_at")
            assert value is None or isinstance(value, str)
            return value

    return asyncio.run(_do())


def _audit_rows_for_op(operator_sub: str, op_id: str) -> list[dict[str, Any]]:
    """Return audit rows the chassis middleware committed for ``(operator_sub, op_id)``.

    Used by the promote tests to assert "the promotion writes an
    audit row" -- the chassis :class:`AuditMiddleware` writes one
    row per request that binds ``operator_sub`` to contextvars; the
    promote handler explicitly binds ``operator_sub`` + ``tenant_id``
    + ``audit_op_id`` so the row exists in the table after the
    request commits.

    The chassis :func:`_resolve_audit_payload` strips the ``audit_``
    prefix from every contextvar before writing the payload dict, so
    a contextvar bound as ``audit_op_id="memory.promote"`` lands on
    the row as ``payload["op_id"] == "memory.promote"``. This helper
    filters on that stripped shape.
    """

    async def _do() -> list[dict[str, Any]]:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            result = await session.execute(
                select(AuditLog).where(AuditLog.operator_sub == operator_sub)
            )
            return [
                {
                    "id": row.id,
                    "operator_sub": row.operator_sub,
                    "tenant_id": row.tenant_id,
                    "method": row.method,
                    "path": row.path,
                    "status_code": row.status_code,
                    "payload": dict(row.payload) if row.payload else {},
                }
                for row in result.scalars().all()
                if row.payload and row.payload.get("op_id") == op_id
            ]

    return asyncio.run(_do())


# ---------------------------------------------------------------------------
# Create modal -- GET (renders RBAC-filtered scope selector)
# ---------------------------------------------------------------------------


def test_create_modal_renders_writable_scopes_only_for_operator() -> None:
    """Operator role: scope selector lists only the scopes ``can_write`` allows."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/create", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    # The modal carries a <dialog> with the modal-open class.
    assert 'id="memory-create-modal"' in body
    # Operator role: USER + USER_TENANT + USER_TARGET + TARGET are
    # writable; TENANT requires tenant_admin and must NOT appear.
    assert 'value="user"' in body
    assert 'value="user-tenant"' in body
    assert 'value="user-target"' in body
    assert 'value="target"' in body
    assert 'value="tenant"' not in body
    # Form posts to the right route + carries the markdown-preview
    # debounce wiring.
    assert 'hx-post="/ui/memory/create"' in body
    assert 'hx-post="/ui/memory/preview"' in body
    assert "delay:300ms" in body
    # #218: the create form is migrated off dead daisyUI-v4 classes
    # (removed in v5 — zero compiled rules — which collapsed the
    # label-over-input column).
    assert "form-control" not in body
    assert "label-text" not in body


def test_create_modal_renders_tenant_for_tenant_admin() -> None:
    """``tenant_admin`` sees the ``TENANT`` scope in the selector."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/create", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert 'value="tenant"' in body


def test_create_modal_renders_empty_state_for_read_only_role() -> None:
    """Read-only operator sees the empty-state alert, not the form."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.READ_ONLY.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/create", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert response.status_code == 200
    body = response.text
    # No form element rendered; the empty-state alert is.
    assert 'id="memory-create-form"' not in body
    assert "does not allow writing any memory scope" in body


# ---------------------------------------------------------------------------
# Create submit -- POST persists + HX-Redirect
# ---------------------------------------------------------------------------


def test_create_submit_persists_user_scoped_memory_and_redirects() -> None:
    """POST /ui/memory/create persists the row + returns HX-Redirect."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={
                    "scope": "user",
                    "body": "# new memory\n\nbody text",
                    "slug": "wine-pref",
                    "tags": "wine, preference",
                },
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory"
    # The row landed in the documents table.
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1


def test_create_submit_with_blank_slug_generates_one() -> None:
    """Blank slug -> auto-generated; the redirect still fires."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "auto-slugged", "slug": ""},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1


def test_create_submit_tenant_scope_as_operator_returns_403() -> None:
    """An operator (non-admin) cannot create a tenant-scoped memory."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "tenant", "body": "shared rule"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


def test_create_submit_empty_body_returns_422() -> None:
    """Empty body fails the 'must not be empty' guard."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        response = client.post(
            "/ui/memory/create",
            data={"scope": "user", "body": "   "},
            headers=_csrf_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 422, response.text


def test_create_submit_target_scoped_without_target_name_returns_422() -> None:
    """target_name required for user-target / target scopes."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user-target", "body": "needs target"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 422, response.text


def test_create_submit_missing_csrf_token_returns_403() -> None:
    """A POST without the CSRF token is rejected by the chassis middleware."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    # NOTE: with_csrf=False -- no cookie + no header.
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.post(
            "/ui/memory/create",
            data={"scope": "user", "body": "x"},
        )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


#: Pull the ``meho_csrf`` value out of the raw ``Set-Cookie`` header. Read the
#: raw header (not the TestClient cookie jar): ``set_csrf_cookie`` marks the
#: cookie ``Secure``, which the http-scheme TestClient jar refuses to store.
_CSRF_SETCOOKIE_RE = re.compile(rf"{CSRF_COOKIE_NAME}=([^;]+)")

#: Pull the ``X-CSRF-Token`` the create form echoes via its ``hx-headers``
#: attribute out of the rendered modal fragment -- the header half of the
#: double-submit pair the create POST will present.
_FORM_HX_HEADERS_RE = re.compile(r'hx-headers=\'\{"X-CSRF-Token": "([^"]+)"\}\'')


def test_create_submit_real_modal_cookie_header_pair_returns_204() -> None:
    """Create POST through the REAL modal cookie/header CSRF pair -> 204.

    Regression for #1693: the create form used to rely on the page-level
    ``hx-headers`` directive on ``index.html``, but ``GET /ui/memory/create``
    re-mints + re-sets the ``meho_csrf`` cookie, so the inherited header
    still carried the stale list-render token and the chassis middleware
    403'd every modal create. The sibling submit tests hand-mint one token
    into both cookie and header, which is exactly why they missed the
    desync. This test drives the genuine flow instead: GET the modal,
    capture the ``Set-Cookie`` token AND the token the form echoes via its
    own ``hx-headers`` attribute, assert they are the same minted value,
    then POST presenting that captured pair verbatim.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        modal = client.get("/ui/memory/create", headers={"HX-Request": "true"})
        assert modal.status_code == 200, modal.text

        cookie_match = _CSRF_SETCOOKIE_RE.search(modal.headers.get("set-cookie", ""))
        assert cookie_match, "modal render set no meho_csrf cookie"
        cookie_token = cookie_match.group(1)

        header_tokens = _FORM_HX_HEADERS_RE.findall(modal.text)
        assert len(header_tokens) == 1, (
            "expected exactly one hx-headers X-CSRF-Token echo in the create "
            f"modal (the form's own), found {len(header_tokens)}"
        )
        assert cookie_token == header_tokens[0], (
            "modal CSRF cookie does not match the form's hx-headers token -- the #1693 desync"
        )

        # Echo the captured pair back verbatim -- the browser round-trip.
        client.cookies.set(CSRF_COOKIE_NAME, cookie_token)
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "# pair test\n\nbody text"},
                headers=_csrf_headers(header_tokens[0]),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory"
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1


def test_create_after_background_poll_keeps_modal_token_valid_returns_204() -> None:
    """Modal render -> 60s poll -> create POST with the modal pair -> 204 (#1754).

    Headline regression. The reproduction the hand-minted sibling tests
    miss: open the create modal (which mints + Set-Cookies a token and
    echoes the same value in the form's ``hx-headers``), then fire the
    cards fragment's ``hx-trigger="every 60s"`` poll
    (``GET /ui/memory`` with ``HX-Request: true``) *before* submitting.
    Pre-fix, the poll re-minted + Set-Cookied a fresh ``meho_csrf``,
    rotating the cookie out from under the modal's captured token, so
    the create POST presented a header that no longer matched the cookie
    and the chassis middleware returned ``403 csrf_token_invalid``.
    Post-fix the poll leaves the cookie untouched, so the modal's
    captured pair still validates -> 204.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        # 1. Open the modal: capture the cookie + the form's echoed token.
        modal = client.get("/ui/memory/create", headers={"HX-Request": "true"})
        assert modal.status_code == 200, modal.text
        cookie_match = _CSRF_SETCOOKIE_RE.search(modal.headers.get("set-cookie", ""))
        assert cookie_match, "modal render set no meho_csrf cookie"
        modal_token = cookie_match.group(1)
        header_tokens = _FORM_HX_HEADERS_RE.findall(modal.text)
        assert header_tokens == [modal_token], (
            "modal cookie + form hx-headers token must be the same minted value"
        )
        # The chassis cookie is ``Secure``, which the http-scheme
        # TestClient jar drops, so seed it explicitly -- the browser
        # round-trip that holds it across the poll + the create POST.
        client.cookies.set(CSRF_COOKIE_NAME, modal_token, path="/ui")

        # 2. The cards fragment's every-60s poll fires while the modal is
        #    open. This must NOT rotate the cookie.
        poll = client.get("/ui/memory?scope=all", headers={"HX-Request": "true"})
        assert poll.status_code == 200, poll.text
        poll_set_cookie = poll.headers.get_list("set-cookie")
        assert not any(f"{CSRF_COOKIE_NAME}=" in h for h in poll_set_cookie), (
            "the background poll rotated meho_csrf -- the #1754 root cause"
        )

        # 3. Submit the create using the modal's captured pair, exactly as
        #    the browser would after the poll.
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "# survives the poll\n\nbody"},
                headers=_csrf_headers(modal_token),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory"
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1


def test_create_modal_renders_visible_error_handler() -> None:
    """The create form wires a visible-error path for a failed submit (#1754).

    The form posts with ``hx-swap="none"``, so a non-2xx response (the
    CSRF middleware's silent 403, chiefly) is dropped unless the form
    handles it. Assert the form carries an ``hx-on::response-error``
    handler and the modal renders the error-banner element + the
    ``window.memoryCreateShowError`` handler it calls, so a rejection
    surfaces in the modal instead of failing silently.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        modal = client.get("/ui/memory/create", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert modal.status_code == 200, modal.text
    body = modal.text
    # The form handles the htmx error event (the chassis 403 included).
    assert "hx-on::response-error" in body
    # The banner the handler reveals + the handler it calls are present.
    assert "data-create-error" in body
    assert "window.memoryCreateShowError" in body


def test_create_forged_header_still_rejected_after_poll_returns_403() -> None:
    """No CSRF regression: a forged double-submit is still 403, poll or not (#1754).

    Stopping the gratuitous cookie rotation must not weaken the
    middleware: a create POST whose ``X-CSRF-Token`` header does not
    match the cookie (the same-site forgery vector the double-submit
    defends) is still rejected. Driven through the real modal + poll
    sequence so the assertion lands on the post-fix code path.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        modal = client.get("/ui/memory/create", headers={"HX-Request": "true"})
        cookie_match = _CSRF_SETCOOKIE_RE.search(modal.headers.get("set-cookie", ""))
        assert cookie_match
        modal_token = cookie_match.group(1)
        client.cookies.set(CSRF_COOKIE_NAME, modal_token)
        client.get("/ui/memory?scope=all", headers={"HX-Request": "true"})
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "forged attempt"},
                # Cookie holds the real token; header presents a foreign one.
                headers=_csrf_headers("forged-token-not-matching-cookie"),
            )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "csrf_token_invalid"
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 0


# ---------------------------------------------------------------------------
# Create submit -- expired-token refresh / redirect seam (#2088)
# ---------------------------------------------------------------------------
#
# The memory write path resolves the operator through
# `resolve_ui_operator`, which routes the stored access token through
# the shared `load_fresh_session` + `verify_access_token_with_refresh`
# refresh-on-401 seam (G0.25 #1694, adopted memory-wide by #2056). The
# root-cause triage on #2088 confirmed the code fix already shipped in
# #2056; the residual the ticket's acceptance criteria pin is the
# memory-router-specific behavioural coverage the #2056 sweep left to a
# single agents-console probe. These tests supply it against the real
# `POST /ui/memory/create` write path (and one sibling write handler),
# so a future regression on the memory router -- a resolver reverting to
# a bare `verify_jwt_for_audience` -- fails here instead of silently
# 401-ing the operator's browser.
#
# The scenario the reporter hit: a session whose row outlives the
# access token (the sliding-extension window) presents an expired token.
# Pre-#2056 the resolver 401-ed with the raw `token_expired` detail,
# which `errors.py` deliberately does NOT intercept, so it leaked to the
# browser as `{"detail":"token_expired"}` -- a silent HTMX no-op. Post-
# fix the seam either refreshes-and-retries (live refresh token) or
# fails closed to `session_expired`, which `errors.py` maps to a login
# redirect (HTML) or the structured body (fetch) -- never the raw
# `token_expired`, never a silent no-op.


def test_create_submit_expired_token_refreshes_and_persists() -> None:
    """AC #2: expired access token + live refresh -> refresh-and-retry -> 204.

    The session row holds an access token whose ``exp`` is 120 s in the
    past (beyond the JWT chain's leeway), but a valid refresh token. The
    create POST must silently refresh once through Keycloak, retry the
    verification against the rotated token, and persist the memory --
    with the row's token pair rotated per RFC 9700 § 4.14, and exactly
    one token-endpoint POST (no retry storm).
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    fresh_access = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    expired_access = _mint_expired_access_token(keypair, sub=_OP_A, tenant_id=_TENANT_A)
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=expired_access, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    token_route = _mock_token_endpoint(mock, response=_refresh_grant_response(fresh_access))
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "survives an expired token", "slug": "post-idle"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory"
    # The write landed despite the expired token at request start.
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1
    # Exactly one refresh grant -- single attempt, no retry.
    assert token_route.call_count == 1
    # The row rotated in place (one-time-use refresh-token semantics).
    access, refresh = _load_session_tokens(session_id)
    assert access == fresh_access
    assert refresh == "refresh-token-rotated"


def test_create_submit_refresh_unavailable_redirects_htmx_to_login() -> None:
    """AC #3 (htmx): refresh fails -> 204 + HX-Redirect to login, never raw token_expired.

    The refresh token is expired / revoked, so Keycloak answers the
    grant with ``invalid_grant``. The seam fails closed to
    ``session_expired``, which the app-level handler maps to a login
    redirect. The submit is an htmx request, so the redirect is the
    ``HX-Redirect`` header (#5518), and ``return_to`` is the page the
    person was on (``HX-Current-URL``). Not a silent no-op and not the
    raw ``token_expired`` body the reporter saw. The dead session
    cookie is cleared on the way out.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    expired_access = _mint_expired_access_token(keypair, sub=_OP_A, tenant_id=_TENANT_A)
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=expired_access, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    token_route = _mock_token_endpoint(
        mock,
        response=httpx2.Response(400, json={"error": "invalid_grant"}),
    )
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "lost to an expired session"},
                headers={
                    **_csrf_headers(csrf),
                    "HX-Current-URL": "https://console.example/ui/memory/create",
                },
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    location = response.headers["hx-redirect"]
    assert location.startswith("/ui/auth/login?return_to=")
    # The return_to is the page (percent-encoded) so the operator lands
    # back where they were after re-auth.
    return_to = parse_qs(urlparse(location).query)["return_to"][0]
    assert return_to == "/ui/memory/create"
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert token_route.call_count == 1
    # The write never happened.
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 0


def test_create_submit_refresh_unavailable_keeps_json_shape_for_fetch() -> None:
    """AC #3 (fetch): refresh fails -> 401 session_expired, never raw token_expired.

    A fetch caller (not htmx) without an HTML ``Accept`` gets the structured
    ``session_expired`` body (with the dead cookie cleared), not the raw
    ``token_expired`` the upstream API emitted -- so the client can key a
    re-login on the stable ``session_expired`` code. Asserts the raw
    ``token_expired`` never reaches the browser on this path.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    expired_access = _mint_expired_access_token(keypair, sub=_OP_A, tenant_id=_TENANT_A)
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=expired_access, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    _mock_token_endpoint(mock, response=httpx2.Response(400, json={"error": "invalid_grant"}))
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "fetch caller"},
                headers={"X-CSRF-Token": csrf, "accept": "application/json"},
            )
    finally:
        mock.stop()
    assert response.status_code == 401, response.text
    assert response.json() == {"detail": "session_expired"}
    # The contract the ticket pins: the raw upstream code is never leaked.
    assert response.json()["detail"] != "token_expired"
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 0


def test_delete_handler_expired_token_refreshes_and_serves() -> None:
    """AC #4: the sibling DELETE write handler inherits the refresh seam.

    Every memory write handler shares ``_resolve_operator_dep`` ->
    ``resolve_ui_operator``, so the fix repairs them all at once. This
    pins the ``_delete_handler`` path (``DELETE /ui/memory/<scope>/<slug>``)
    against the expired-but-refreshable scenario: it must refresh once
    and complete the delete, not 401 mid-session. Regression guard for
    the "same fix covers the siblings" acceptance criterion.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="stale-note",
        body="delete me",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    fresh_access = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    expired_access = _mint_expired_access_token(keypair, sub=_OP_A, tenant_id=_TENANT_A)
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=expired_access, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    token_route = _mock_token_endpoint(mock, response=_refresh_grant_response(fresh_access))
    try:
        response = client.delete(
            "/ui/memory/user/stale-note",
            headers=_csrf_headers(csrf),
        )
    finally:
        mock.stop()
    # The delete handler returns 204 + HX-Redirect on success.
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory"
    assert token_route.call_count == 1
    # The delete completed: the row is gone.
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 0


def test_create_submit_wrong_audience_401_is_not_swallowed_by_login_bounce() -> None:
    """AC #5: a non-expiry 401 keeps its raw detail -- no login redirect.

    The seam refreshes only on ``token_expired``; every other 401 code
    (signature, audience, identity mismatch) propagates untouched so a
    genuine misconfiguration stays diagnosable and is not masked behind
    a login bounce. Here the stored token is validly signed but carries
    the wrong ``aud`` claim, so the JWT chain reports ``invalid_audience``
    (deterministic, unlike a kid-not-found which classifies as
    ``invalid_token``). The response must carry that detail verbatim
    (401 JSON) even for an HTML ``Accept`` -- NOT a 302 login redirect
    and NOT ``session_expired`` -- and no refresh is attempted.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    # Correctly signed (kid is in the JWKS, exp far in the future) but the
    # audience does not match `KEYCLOAK_AUDIENCE` -- a clean, non-expiry
    # validation failure the refresh leg must NOT intercept.
    wrong_audience_access = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
        audience="some-other-client",
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=wrong_audience_access, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    # Stub the token endpoint to a hard failure so a spurious refresh
    # attempt (the regression this guards) would surface as a call here;
    # the assertion below proves it stays at zero.
    token_route = _mock_token_endpoint(mock, response=httpx2.Response(400, json={"error": "nope"}))
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "user", "body": "misconfig probe"},
                headers={**_csrf_headers(csrf), "accept": "text/html,application/xhtml+xml"},
            )
    finally:
        mock.stop()
    # A wrong-audience failure is a 401 with its own detail -- not a
    # redirect, not session_expired, and no refresh was attempted.
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "invalid_audience"
    assert token_route.call_count == 0
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 0


# ---------------------------------------------------------------------------
# Create submit -- default-TTL injection (#1697, policy from G5.2-T2 #624)
# ---------------------------------------------------------------------------
#
# The create form promises "Leave blank to use the scope's default
# TTL", and the submit handler routes the parsed ``expires_at`` form
# value through the shared ``resolve_default_expires_at`` seam the
# REST + MCP write paths consume. A blank ``<input
# type="datetime-local">`` submits ``expires_at=`` (empty string),
# which FastAPI coerces to ``None`` exactly like an absent field --
# both shapes mean "unset" on this surface, so the tests below cover
# one of each. Unlike the REST suite (which mocks ``remember`` and
# asserts the kwarg), these tests read ``doc_metadata.expires_at``
# back off the persisted row: the UI suite runs the real service with
# only the embedding stubbed, so the row is the cheapest honest
# assertion target.


def test_create_submit_user_scope_blank_expires_at_injects_default_ttl() -> None:
    """USER scope + blank picker -> row expires at ``now(UTC) + 7d`` (#1697).

    Regression: the UI handler used to pass the raw ``None`` straight
    to :meth:`MemoryService.remember`, so user-scope rows created via
    the form persisted ``metadata.expires_at = null`` and the expiry
    sweeper (G5.2-T1 #623, null rows skipped) never reaped them --
    the template's default-TTL promise was a no-op on this surface.
    The POST carries ``expires_at=""`` -- the exact shape a browser
    submits for a blank ``datetime-local`` input.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    before = datetime.now(UTC)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={
                    "scope": "user",
                    "body": "session-scoped hint",
                    "expires_at": "",
                },
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    after = datetime.now(UTC)
    assert response.status_code == 204, response.text
    raw = _document_expires_at(_TENANT_A, MemoryScope.USER)
    assert raw is not None, "user-scope row persisted without the default TTL"
    expires_at = datetime.fromisoformat(raw)
    # The resolver returns ``now(UTC) + memory_user_default_ttl_days``
    # (Settings default: 7). Bounding by [before+7d, after+7d] proves
    # the 7-day window without coupling to a fixed-second cutoff --
    # same clock-drift-tolerant shape the REST suite pins.
    assert before + timedelta(days=7) <= expires_at <= after + timedelta(days=7)


def test_create_submit_tenant_scope_blank_expires_at_stays_null() -> None:
    """TENANT scope + blank picker -> ``expires_at`` stays ``null``.

    #624 narrows the default-TTL gate to :attr:`MemoryScope.USER`;
    a tenant admin's shared note must not silently expire in 7 days.
    The field is omitted entirely here (vs the empty string in the
    USER test) so the suite covers both "unset" arrival shapes.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={"scope": "tenant", "body": "team policy"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert _document_expires_at(_TENANT_A, MemoryScope.TENANT) is None


def test_create_submit_explicit_expires_at_honoured_verbatim() -> None:
    """USER scope + explicit timestamp -> persisted verbatim (override path).

    The picker's ``datetime-local`` value has no seconds and no
    offset; FastAPI parses it tz-naive and the resolver must not
    touch it (``expires_at_was_set=True``). The substrate's
    ``metadata_datetime`` reader normalises tz-naive ISO strings to
    UTC on the way out, so the naive persist shape stays sound for
    the expiry sweeper.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/create",
                data={
                    "scope": "user",
                    "body": "expires on jun 1",
                    "expires_at": "2027-06-01T12:00",
                },
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    raw = _document_expires_at(_TENANT_A, MemoryScope.USER)
    assert raw is not None
    assert datetime.fromisoformat(raw) == datetime(2027, 6, 1, 12, 0)


# ---------------------------------------------------------------------------
# Markdown preview -- debounced server-side render
# ---------------------------------------------------------------------------


def test_preview_renders_markdown_to_html() -> None:
    """POST /ui/memory/preview renders Markdown body -> HTML."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        response = client.post(
            "/ui/memory/preview",
            data={"body": "# Heading\n\n**bold**"},
            headers=_csrf_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    text = response.text
    assert "<h1>Heading</h1>" in text
    assert "<strong>bold</strong>" in text
    assert 'id="memory-create-preview"' in text


def test_preview_empty_body_renders_placeholder() -> None:
    """Empty body returns the placeholder pane (no error)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        response = client.post(
            "/ui/memory/preview",
            data={"body": ""},
            headers=_csrf_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200
    assert "Preview will render here" in response.text


def test_preview_escapes_raw_html_in_body() -> None:
    """A raw <script> in the previewed body renders as escaped text."""
    _seed_tenant(_TENANT_A, "tenant-a")
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        response = client.post(
            "/ui/memory/preview",
            data={"body": '<script>alert("x")</script>'},
            headers=_csrf_headers(csrf),
        )
    finally:
        mock.stop()
    assert response.status_code == 200
    # The body is escaped; no raw script tag survives the renderer.
    assert "&lt;script&gt;" in response.text


# ---------------------------------------------------------------------------
# Promote modal -- GET (renders legal target scopes)
# ---------------------------------------------------------------------------


def test_promote_modal_for_user_scope_lists_user_tenant_and_user_target() -> None:
    """Source scope 'user' -> two legal targets (user-tenant + user-target)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="r",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/user/wine-pref/promote", headers={"HX-Request": "true"})
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert 'id="memory-promote-modal"' in body
    assert 'value="user-tenant"' in body
    assert 'value="user-target"' in body
    # Terminal scopes (tenant + target) must NOT appear as a target
    # for a USER source -- the ladder forbids the cross-ladder leap.
    assert 'value="tenant"' not in body
    assert 'value="target"' not in body
    # #219: the promote form is migrated off dead daisyUI-v4 classes
    # (removed in v5 — zero compiled rules — which collapsed the
    # label-over-input column).
    assert "form-control" not in body
    assert "label-text" not in body
    # #219: the dialog is kept compact + centred (max-w-md) so the native
    # "Promote to" <select> sits high enough to open its option list
    # downward instead of upward over the heading.
    assert "max-w-md" in body


def test_promote_modal_for_tenant_scope_returns_400() -> None:
    """Terminal scope 'tenant' -> 400 (no legal target)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.TENANT,
        slug="team-rule",
        body="shared",
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/tenant/team-rule/promote")
    finally:
        mock.stop()
    assert response.status_code == 400, response.text


def test_promote_modal_cross_user_user_scoped_returns_404() -> None:
    """Operator B cannot open a promote modal for A's user-scoped memory."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="alice-secret",
        body="for-a",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_B,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_B
    )
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/user/alice-secret/promote")
    finally:
        mock.stop()
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Promote submit -- POST persists target + redirects + writes audit row
# ---------------------------------------------------------------------------


def test_promote_submit_user_to_user_tenant_persists_target_and_redirects() -> None:
    """An operator promotes own user-scoped to user-tenant; target row lands."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="riesling",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user/wine-pref/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers.get("HX-Redirect") == "/ui/memory/user-tenant/wine-pref"
    # The source row remains (move=False); the target row landed.
    assert _count_documents(_TENANT_A, MemoryScope.USER) == 1
    assert _count_documents(_TENANT_A, MemoryScope.USER_TENANT) == 1


def test_promote_submit_writes_audit_row() -> None:
    """The promotion writes an audit row classified as ``memory.promote``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="riesling",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user/wine-pref/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204
    rows = _audit_rows_for_op(_OP_A, "memory.promote")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["method"] == "POST"
    assert row["path"] == "/ui/memory/user/wine-pref/promote"
    assert row["status_code"] == 204
    assert row["tenant_id"] == _TENANT_A
    payload = row["payload"]
    # The chassis `_resolve_audit_payload` strips the ``audit_`` prefix
    # from every contextvar before writing the payload dict.
    assert payload["op_class"] == "write"
    assert payload["scope"] == "user"
    assert payload["slug"] == "wine-pref"
    assert payload["promotion_target_scope"] == "user-tenant"


def test_promote_submit_idempotent_re_promote_returns_same_redirect() -> None:
    """Re-running the same promotion is a no-op at the substrate level."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="riesling",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            first = client.post(
                "/ui/memory/user/wine-pref/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
            second = client.post(
                "/ui/memory/user/wine-pref/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert first.status_code == 204
    assert second.status_code == 204
    assert first.headers["HX-Redirect"] == second.headers["HX-Redirect"]
    # Idempotency: still ONE target row, not two.
    assert _count_documents(_TENANT_A, MemoryScope.USER_TENANT) == 1


def test_promote_submit_user_to_tenant_as_operator_returns_403() -> None:
    """An operator cannot promote to TENANT; G5.2 raises 403."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER_TENANT,
        slug="team-pref",
        body="ours",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user-tenant/team-pref/promote",
                data={"to": "tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 403, response.text


def test_promote_submit_user_tenant_to_tenant_as_admin_succeeds() -> None:
    """``tenant_admin`` can promote user-tenant -> tenant."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER_TENANT,
        slug="team-pref",
        body="ours",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user-tenant/team-pref/promote",
                data={"to": "tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert response.headers["HX-Redirect"] == "/ui/memory/tenant/team-pref"
    assert _count_documents(_TENANT_A, MemoryScope.TENANT) == 1


def test_promote_submit_invalid_ladder_step_returns_400() -> None:
    """user -> tenant directly is not a ladder step -> 400."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="r",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user/wine-pref/promote",
                data={"to": "tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 400, response.text


def test_promote_submit_cross_user_returns_404() -> None:
    """Operator B cannot promote A's user-scoped memory (404)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="alice-secret",
        body="for-a",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_B,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_A, access_token=access_token, operator_sub=_OP_B
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user/alice-secret/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 404, response.text


def test_promote_submit_cross_tenant_returns_404() -> None:
    """Operator in tenant B cannot promote tenant A's memory (404)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="a-mem",
        body="for-a",
        user_sub=_OP_A,
    )
    keypair, jwks = _make_keypair_and_jwks()
    access_token = _mint_token(
        keypair,
        sub=_OP_A,  # same sub, different tenant
        tenant_id=str(_TENANT_B),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = _seed_session_sync(
        tenant_id=_TENANT_B, access_token=access_token, operator_sub=_OP_A
    )
    client, mock, csrf = _authenticated_client(session_id=session_id, jwks=jwks, with_csrf=True)
    try:
        with _stub_embedding_service():
            response = client.post(
                "/ui/memory/user/a-mem/promote",
                data={"to": "user-tenant"},
                headers=_csrf_headers(csrf),
            )
    finally:
        mock.stop()
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# UI integration -- list page + detail page render the new buttons
# ---------------------------------------------------------------------------


def test_list_page_renders_create_button() -> None:
    """The list page now renders the '+' Create button + modal container."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _, jwks = _make_keypair_and_jwks()
    session_id = _seed_session_sync(tenant_id=_TENANT_A, access_token="unused", operator_sub=_OP_A)
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory")
    finally:
        mock.stop()
    assert response.status_code == 200
    body = response.text
    assert 'hx-get="/ui/memory/create"' in body
    assert 'id="memory-modal-container"' in body


def test_detail_page_renders_promote_button_for_user_scope() -> None:
    """Detail page on a user-scoped row renders the Promote button."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.USER,
        slug="wine-pref",
        body="riesling",
        user_sub=_OP_A,
    )
    _, jwks = _make_keypair_and_jwks()
    session_id = _seed_session_sync(tenant_id=_TENANT_A, access_token="unused", operator_sub=_OP_A)
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/user/wine-pref")
    finally:
        mock.stop()
    assert response.status_code == 200
    body = response.text
    assert 'hx-get="/ui/memory/user/wine-pref/promote"' in body


def test_detail_page_omits_promote_button_for_terminal_tenant_scope() -> None:
    """Detail page on a tenant-scoped row does NOT render the Promote button."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_memory(
        tenant_id=_TENANT_A,
        scope=MemoryScope.TENANT,
        slug="rule",
        body="shared",
    )
    _, jwks = _make_keypair_and_jwks()
    session_id = _seed_session_sync(tenant_id=_TENANT_A, access_token="unused", operator_sub=_OP_A)
    client, mock, _csrf = _authenticated_client(session_id=session_id, jwks=jwks)
    try:
        response = client.get("/ui/memory/tenant/rule")
    finally:
        mock.stop()
    assert response.status_code == 200
    body = response.text
    assert "tenant/rule/promote" not in body
