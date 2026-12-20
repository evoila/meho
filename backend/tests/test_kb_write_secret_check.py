# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for universal KB write secret-shape check and console KB audit fields."""

from __future__ import annotations

import ast
import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import structlog
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import meho_backplane
from meho_backplane.api.v1.kb import router as kb_api_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditEventClass, AuditLog, Document, Tenant
from meho_backplane.kb.revisions import write_entry
from meho_backplane.kb.secret_check import KbSecretDetectedError, check_entry_for_secrets
from meho_backplane.kb.service import KbService
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.server import router as mcp_router
from meho_backplane.mcp.session_binding import issue_session_id
from meho_backplane.middleware import RequestContextMiddleware, verify_jwt_and_bind
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    CSRFMiddleware,
    mint_csrf_token,
)
from meho_backplane.ui.routes.kb import build_kb_router
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._kb_embedding_stub import fake_embedding_service
from tests._ui_role_helpers import allow_ui_operator_role
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER

_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

# Synthetic test-only secret shapes — constructed at runtime so no scanner flags literals.
_GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
_PEM_KEY = (
    "-----BEGIN RSA "
    + "PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7fakeKeyMaterialForSecretCheckTestOnly123456\n"
    + "-----END RSA "
    + "PRIVATE KEY-----"
)
_JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    + "eyJzdWIiOiJ0ZXN0LXVzZXIiLCJyb2xlIjoiYWRtaW4ifQ."
    + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_BEARER_SECRET = "Bearer " + "tok_live_secret_value_998877665544332211"
_PASSWORD_SECRET = "CANARY_KB_SECRET_PASSWORD_774411"
_LABELLED_PASSWORD = f"password: {_PASSWORD_SECRET}"

_SECRET_SAMPLES: list[tuple[str, str, str]] = [
    ("vendor_token", f"Run curl with {_GITHUB_TOKEN}", _GITHUB_TOKEN),
    ("pem_private_key", f"Key:\n{_PEM_KEY}\n", "MIIEpAIBAAKCAQEA7fakeKeyMaterial"),
    ("jwt", f"Token is {_JWT_TOKEN}", _JWT_TOKEN),
    ("bearer", f"Header:\n{_BEARER_SECRET}", "tok_live_secret_value_998877665544332211"),
    ("labelled_password", f"Config:\n{_LABELLED_PASSWORD}", _PASSWORD_SECRET),
]

_PLACEHOLDER_BODIES: list[str] = [
    "Set `password: <password>` in config.yaml.",
    "Export `api_key=${TOKEN}` before starting.",
    "Use `Authorization: Bearer <token>` on requests.",
    "Redacted sample: `password: ********`.",
    "Audit sample: `password: [REDACTED:param_name]`.",
]


def _make_operator(
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    sub: str = "admin-kb-test",
    role: TenantRole = TenantRole.TENANT_ADMIN,
) -> Operator:
    return Operator(
        sub=sub,
        email=f"{sub}@example.test",
        name=sub,
        tenant_id=tenant_id,
        tenant_role=role,
        scopes=frozenset(),
        groups=frozenset(),
        raw_jwt="test-jwt",
    )


@pytest.fixture
async def kb_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Path]:
    db_path = tmp_path / "kb_secret_check.sqlite"
    ingest_root = tmp_path / "ingest-root"
    ingest_root.mkdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-ui-secret")
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    monkeypatch.setenv("KB_SIMILAR_CHECK", "true")
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "7")
    get_settings.cache_clear()
    reset_engine_for_testing()
    reset_fernet_cache_for_testing()
    reset_templating_for_testing()

    from meho_backplane.db.engine import get_engine
    from meho_backplane.db.models import Base

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with get_sessionmaker()() as session:
        session.add(Tenant(id=_TENANT_A, name="tenant-a", slug="tenant-a"))
        session.add(Tenant(id=_TENANT_B, name="tenant-b", slug="tenant-b"))
        await session.commit()

    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield ingest_root

    reset_engine_for_testing()
    get_settings.cache_clear()


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        res = await session.execute(select(AuditLog).order_by(AuditLog.occurred_at.asc()))
        return list(res.scalars().all())


async def _kb_docs(tenant_id: uuid.UUID) -> list[Document]:
    async with get_sessionmaker()() as session:
        res = await session.execute(
            select(Document).where(Document.tenant_id == tenant_id, Document.source == "kb")
        )
        return list(res.scalars().all())


def _build_api_app(operator: Operator) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(kb_api_router)
    app.include_router(mcp_router)
    app.dependency_overrides[verify_jwt_and_bind] = lambda: operator
    app.dependency_overrides[verify_mcp_jwt_and_bind] = lambda: operator
    return app


def _build_ui_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(build_kb_router())
    return app


# ---------------------------------------------------------------------------
# Unit tests for check_entry_for_secrets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("label", "body", "canary"), _SECRET_SAMPLES)
def test_check_entry_refuses_all_secret_kinds_without_echoing(
    label: str, body: str, canary: str
) -> None:
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(slug="clean-slug", body=body, metadata=None)
    assert exc_info.value.field == "body"
    assert canary not in str(exc_info.value)


def test_check_entry_refuses_metadata_secrets_and_deep_nesting() -> None:
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(
            slug="clean-slug",
            body="Clean body.",
            metadata={"password": _PASSWORD_SECRET},
        )
    assert exc_info.value.field == "metadata.password"
    assert _PASSWORD_SECRET not in str(exc_info.value)

    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(
            slug="clean-slug",
            body="Clean body.",
            metadata={"items": [{"name": "API_TOKEN", "value": _PASSWORD_SECRET}]},
        )
    assert _PASSWORD_SECRET not in str(exc_info.value)

    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(
            slug="clean-slug",
            body="Clean body.",
            metadata={"notes": f"Found token {_GITHUB_TOKEN}"},
        )
    assert _GITHUB_TOKEN not in str(exc_info.value)

    nested: dict[str, Any] = {"leaf": "ok"}
    for _ in range(20):
        nested = {"child": nested}
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(slug="clean-slug", body="Clean body.", metadata=nested)
    assert exc_info.value.secret_kind == "nesting_depth_exceeded"


@pytest.mark.parametrize("body", _PLACEHOLDER_BODIES)
def test_check_entry_accepts_placeholders(body: str) -> None:
    check_entry_for_secrets(
        slug="clean-placeholder-guide",
        body=body,
        metadata={"password": "<password>", "token": "${TOKEN}", "secret": "********"},
    )


# ---------------------------------------------------------------------------
# All KB write paths: REST, MCP, directory ingest, page import, console UI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cutover", ["false", "true"], ids=["cutover-off", "cutover-on"])
async def test_rest_create_and_update_refuse_secrets_and_write_audit_row(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    cutover: str,
) -> None:
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", cutover)
    get_settings.cache_clear()
    op = _make_operator()
    app = _build_api_app(op)

    with TestClient(app) as client:
        # Clean create succeeds
        ok = client.post(
            "/api/v1/kb",
            json={"slug": "rest-clean-entry", "body": "Safe operational guide."},
        )
        assert ok.status_code == 201, ok.text
        rev_id = ok.json()["revision_id"]

        # Secret create refused (422) + nothing stored
        bad = client.post(
            "/api/v1/kb",
            json={"slug": "rest-secret-entry", "body": f"Do not store: {_GITHUB_TOKEN}"},
        )
        assert bad.status_code == 422
        assert _GITHUB_TOKEN not in bad.text

        # Secret update refused (422) + existing entry unchanged
        bad_upd = client.post(
            "/api/v1/kb",
            json={
                "slug": "rest-clean-entry",
                "body": f"Updated with {_LABELLED_PASSWORD}",
                "expected_revision": rev_id,
            },
        )
        assert bad_upd.status_code == 422
        assert _PASSWORD_SECRET not in bad_upd.text

    docs = await _kb_docs(_TENANT_A)
    assert [d.source_id for d in docs] == ["rest-clean-entry"]
    assert docs[0].body == "Safe operational guide."

    rows = await _audit_rows()
    refusal_rows = [
        r
        for r in rows
        if r.event_class == AuditEventClass.POLICY_DECISION and r.policy_rule == "secret_check:kb"
    ]
    assert len(refusal_rows) == 2
    for r in refusal_rows:
        assert r.policy_decision == "deny"
        assert r.status_code == 422
        assert r.tenant_id == _TENANT_A
        assert r.payload["reason"] == "secret_detected"
        assert _GITHUB_TOKEN not in str(r.payload)
        assert _PASSWORD_SECRET not in str(r.payload)


@pytest.mark.parametrize("cutover", ["false", "true"], ids=["cutover-off", "cutover-on"])
async def test_mcp_add_to_knowledge_create_and_update_refuse_secrets(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    cutover: str,
) -> None:
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", cutover)
    get_settings.cache_clear()
    op = _make_operator(role=TenantRole.OPERATOR, sub="mcp-op-1")
    app = _build_api_app(op)

    with TestClient(app) as client:
        session_id = issue_session_id(op)
        mcp_headers = {"Mcp-Session-Id": str(session_id)}
        # Clean create
        ok_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "add_to_knowledge",
                    "arguments": {"slug": "mcp-clean-entry", "body": "Safe note."},
                },
            },
            headers=mcp_headers,
        ).json()
        assert "error" not in ok_resp, ok_resp
        rev_id = json.loads(ok_resp["result"]["content"][0]["text"])["revision_id"]

        # Secret create refused with -32602 and reason=secret_detected
        bad_create = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "add_to_knowledge",
                    "arguments": {
                        "slug": "mcp-secret-entry",
                        "body": f"Secret key:\n{_PEM_KEY}",
                    },
                },
            },
            headers=mcp_headers,
        ).json()
        assert bad_create["error"]["code"] == -32602
        assert bad_create["error"]["data"]["reason"] == "secret_detected"
        assert "MIIEpAIBAAKCAQEA7fakeKeyMaterial" not in str(bad_create)

        # Secret update refused and original entry untouched
        bad_update = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "add_to_knowledge",
                    "arguments": {
                        "slug": "mcp-clean-entry",
                        "body": "Clean text",
                        "metadata": {"password": _PASSWORD_SECRET},
                        "expected_revision": rev_id,
                    },
                },
            },
            headers=mcp_headers,
        ).json()
        assert bad_update["error"]["code"] == -32602
        assert bad_update["error"]["data"]["reason"] == "secret_detected"
        assert _PASSWORD_SECRET not in str(bad_update)

    docs = await _kb_docs(_TENANT_A)
    assert [d.source_id for d in docs] == ["mcp-clean-entry"]
    assert docs[0].body == "Safe note."

    rows = await _audit_rows()
    refusal_rows = [
        r
        for r in rows
        if r.event_class == AuditEventClass.POLICY_DECISION and r.policy_rule == "secret_check:kb"
    ]
    assert len(refusal_rows) == 2
    for r in refusal_rows:
        assert r.method == "MCP"
        assert _PASSWORD_SECRET not in str(r.payload)


async def test_directory_ingest_dry_run_and_real_refuse_secrets(kb_db: Path) -> None:
    tenant_dir = kb_db / str(_TENANT_A)
    tenant_dir.mkdir(parents=True, exist_ok=True)
    (tenant_dir / "clean-guide.md").write_text("# Clean\nSafe runbook.\n", encoding="utf-8")
    (tenant_dir / "leaky-guide.md").write_text(
        f"# Leaky\nHeader: {_BEARER_SECRET}\n", encoding="utf-8"
    )

    svc = KbService()
    dry = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=True, actor_sub="ingest-admin")
    assert dry.inserted_count == 1
    assert dry.error_count == 1
    assert "tok_live_secret_value_998877665544332211" not in " ".join(dry.errors)
    assert await _kb_docs(_TENANT_A) == []

    real = await svc.ingest_directory(
        tenant_dir, _TENANT_A, dry_run=False, actor_sub="ingest-admin"
    )
    assert real.inserted_count == 1
    assert real.error_count == 1
    assert "tok_live_secret_value_998877665544332211" not in " ".join(real.errors)

    docs = await _kb_docs(_TENANT_A)
    assert [d.source_id for d in docs] == ["clean-guide"]
    rows = await _audit_rows()
    refusal_rows = [r for r in rows if r.policy_rule == "secret_check:kb"]
    assert len(refusal_rows) == 1
    assert refusal_rows[0].payload["surface"] == "ingest"


async def test_console_new_and_upload_refuse_secrets_and_bind_audit_fields(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "false")
    get_settings.cache_clear()
    allow_ui_operator_role(monkeypatch)
    op = _make_operator(tenant_id=_TENANT_A, sub="console-admin-1")
    async with get_sessionmaker()() as db_sess:
        session_obj = await create_session(
            db_sess,
            operator_sub=op.sub,
            tenant_id=op.tenant_id,
            access_token="access-token-plaintext",
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
        await db_sess.commit()
    session_id_str = str(session_obj.id)
    csrf = mint_csrf_token(session_id_str)
    app = _build_ui_app()
    captured_ctx: list[dict[str, Any]] = []
    orig_bind = structlog.contextvars.bind_contextvars

    def _spy_bind(**kw: Any) -> Any:
        captured_ctx.append(dict(kw))
        return orig_bind(**kw)

    with (
        patch(
            "meho_backplane.ui.routes.kb.routes.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch(
            "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch("structlog.contextvars.bind_contextvars", side_effect=_spy_bind),
        TestClient(app) as client,
    ):
        cookies = {
            SESSION_COOKIE_NAME: session_id_str,
            CSRF_COOKIE_NAME: csrf,
        }
        headers = {CSRF_HEADER_NAME: csrf}

        # 1. Clean POST /ui/kb/new succeeds and binds audit_op_id/op_class/slug/created
        r_ok = client.post(
            "/ui/kb/new",
            data={"slug": "console-clean-entry", "body": "Safe console guide.", "tags": "ops"},
            cookies=cookies,
            headers=headers,
        )
        assert r_ok.status_code == 204
        assert any(
            c.get("audit_op_id") == "kb.create"
            and c.get("audit_op_class") == "write"
            and c.get("audit_slug") == "console-clean-entry"
            for c in captured_ctx
        )
        assert any(c.get("audit_created") is True for c in captured_ctx)

        # 2. Secret POST /ui/kb/new is refused, writes policy_decision row, never echoes secret
        csrf2 = mint_csrf_token(session_id_str)
        cookies[CSRF_COOKIE_NAME] = csrf2
        headers[CSRF_HEADER_NAME] = csrf2
        r_bad = client.post(
            "/ui/kb/new",
            data={
                "slug": f"slug-{_GITHUB_TOKEN}",
                "body": f"Secret: {_JWT_TOKEN}",
                "tags": f"ops,{_BEARER_SECRET}",
            },
            cookies=cookies,
            headers=headers,
        )
        assert r_bad.status_code == 200
        assert "looks like a secret" in r_bad.text
        assert _JWT_TOKEN not in r_bad.text
        assert _GITHUB_TOKEN not in r_bad.text
        assert "tok_live_secret_value_998877665544332211" not in r_bad.text

        # 3. Console single upload with secret in filename & body refused without echo
        csrf3 = mint_csrf_token(session_id_str)
        cookies[CSRF_COOKIE_NAME] = csrf3
        headers[CSRF_HEADER_NAME] = csrf3
        r_up = client.post(
            "/ui/kb/upload",
            files={
                "file": (
                    f"leak-{_GITHUB_TOKEN}.md",
                    f"Bad: {_GITHUB_TOKEN}".encode(),
                    "text/markdown",
                )
            },
            cookies=cookies,
            headers=headers,
        )
        assert r_up.status_code == 200
        assert "looks like a secret" in r_up.text
        assert _GITHUB_TOKEN not in r_up.text

        # 4. Console bulk upload: clean file succeeds, secret file fails
        csrf4 = mint_csrf_token(session_id_str)
        cookies[CSRF_COOKIE_NAME] = csrf4
        headers[CSRF_HEADER_NAME] = csrf4
        r_bulk = client.post(
            "/ui/kb/upload/bulk",
            files=[
                ("file", ("bulk-good.md", b"Safe bulk file.", "text/markdown")),
                (
                    "file",
                    ("bulk-bad.md", f"Bad: {_LABELLED_PASSWORD}".encode(), "text/markdown"),
                ),
            ],
            cookies=cookies,
            headers=headers,
        )
        assert r_bulk.status_code == 200
        assert "bulk-good" in r_bulk.text
        assert "looks like a secret" in r_bulk.text
        assert _PASSWORD_SECRET not in r_bulk.text

    docs = await _kb_docs(_TENANT_A)
    assert sorted(d.source_id for d in docs) == ["bulk-good", "console-clean-entry"]
    assert await _kb_docs(_TENANT_B) == []

    rows = await _audit_rows()
    refusal_rows = [r for r in rows if r.policy_rule == "secret_check:kb"]
    assert len(refusal_rows) == 3
    for r in refusal_rows:
        assert r.tenant_id == _TENANT_A
        assert _GITHUB_TOKEN not in str(r.payload)
        assert _JWT_TOKEN not in str(r.payload)
        assert _PASSWORD_SECRET not in str(r.payload)


async def test_write_entry_sink_enforces_secret_check_directly_and_isolates_tenants(
    kb_db: Path,
) -> None:
    """Direct calls to write_entry cannot bypass secret scanning; tenant B stays isolated."""
    svc = KbService()
    await svc.create_entry(_TENANT_B, "tenant-b-clean", "Tenant B safe entry.")

    with pytest.raises(KbSecretDetectedError) as exc_info:
        await write_entry(
            tenant_id=_TENANT_A,
            slug="direct-bypass-attempt",
            body=f"Direct write with {_GITHUB_TOKEN}",
            metadata_for=lambda _existing: {},
        )
    assert _GITHUB_TOKEN not in str(exc_info.value)
    assert await _kb_docs(_TENANT_A) == []
    assert [d.source_id for d in await _kb_docs(_TENANT_B)] == ["tenant-b-clean"]


def test_structural_guard_every_kb_write_routes_through_write_entry() -> None:
    """Every Document(...) write in kb/ must live inside revisions.py (which runs secret check)."""
    kb_root = Path(meho_backplane.__file__).resolve().parent / "kb"
    doc_writers: set[str] = set()
    for py_file in sorted(kb_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = (
                    fn.id
                    if isinstance(fn, ast.Name)
                    else (fn.attr if isinstance(fn, ast.Attribute) else "")
                )
                if name in {"Document", "prepare_index_batch"}:
                    doc_writers.add(py_file.name)
    assert doc_writers == {"revisions.py"}, (
        f"Unexpected KB Document write outside revisions.py: {sorted(doc_writers)}"
    )


def test_secret_named_metadata_rejects_numbers_and_containers_but_allows_placeholders() -> None:
    """Numeric and container values under secret-named keys or pairs are rejected."""
    for bad_meta in (
        {"password": 123456},
        {"password": ["test-only-example-value"]},
        {"password": {"raw": "test-only-example-value"}},
        {"items": [{"name": "password", "value": 123456}]},
        {"items": [{"name": "password", "value": ["test-only-example-value"]}]},
    ):
        with pytest.raises(KbSecretDetectedError):
            check_entry_for_secrets(slug="clean-slug", body="Safe body.", metadata=bad_meta)

    # Non-secret numeric settings, booleans, and placeholder containers stay allowed.
    check_entry_for_secrets(
        slug="clean-slug",
        body="Safe body.",
        metadata={
            "password_max_age_days": 90,
            "password_required": True,
            "password": ["<password>", "********"],
            "items": [{"name": "password", "value": ["<password>"]}],
        },
    )


@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
async def test_mcp_refusal_row_populates_agent_session_id_in_both_modes(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    """Refusal audit rows bind agent_session_id under both wrapper retirement modes."""
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true" if retired else "false")
    if retired:
        monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    get_settings.cache_clear()
    op = _make_operator(tenant_id=_TENANT_A, sub="mcp-session-admin")
    session_id = issue_session_id(op)
    app = _build_api_app(op)

    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "add_to_knowledge",
                    "arguments": {
                        "slug": "mcp-session-secret",
                        "body": f"Secret: {_GITHUB_TOKEN}",
                    },
                },
            },
            headers={"Mcp-Session-Id": str(session_id)},
        )
        assert resp.status_code == 200

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:kb"]
    assert len(refusals) == 1
    assert refusals[0].agent_session_id == session_id
    assert refusals[0].payload.get("agent_session_id") == str(session_id)


async def test_mixed_batch_upload_and_ingest_audit_both_clean_and_refused_when_retired(
    kb_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With AUDIT_WRAPPER_ROWS_RETIRED=true, mixed batches audit committed clean writes too."""
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true")
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    allow_ui_operator_role(monkeypatch)
    op = _make_operator(tenant_id=_TENANT_A, sub="mixed-batch-admin")

    # 1. Mixed directory ingest (1 clean file + 1 secret file)
    ingest_root = tmp_path / "ingest-mixed"
    tenant_dir = ingest_root / str(_TENANT_A)
    tenant_dir.mkdir(parents=True)
    (tenant_dir / "good-ingest.md").write_text("# Good\n\nNo secrets here.\n", encoding="utf-8")
    (tenant_dir / "bad-ingest.md").write_text(f"# Bad\n\n{_LABELLED_PASSWORD}\n", encoding="utf-8")
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    get_settings.cache_clear()

    svc = KbService()
    ingest_res = await svc.ingest_directory(
        tenant_dir,
        _TENANT_A,
        dry_run=False,
        actor_sub=op.sub,
    )
    assert ingest_res.inserted_count == 1
    assert ingest_res.error_count == 1
    assert all(_PASSWORD_SECRET not in err for err in ingest_res.errors)

    # 2. Mixed console bulk upload (1 clean file + 1 secret file)
    async with get_sessionmaker()() as db_sess:
        session_obj = await create_session(
            db_sess,
            operator_sub=op.sub,
            tenant_id=op.tenant_id,
            access_token="access-token-plaintext",
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
        await db_sess.commit()
    session_id_str = str(session_obj.id)
    csrf = mint_csrf_token(session_id_str)
    app = _build_ui_app()
    with (
        patch(
            "meho_backplane.ui.routes.kb.routes.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch(
            "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/ui/kb/upload/bulk",
            files=[
                ("file", ("mixed-clean-upload.md", b"Clean upload body.", "text/markdown")),
                (
                    "file",
                    ("mixed-bad-upload.md", f"Bad: {_JWT_TOKEN}".encode(), "text/markdown"),
                ),
            ],
            cookies={SESSION_COOKIE_NAME: session_id_str, CSRF_COOKIE_NAME: csrf},
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert resp.status_code == 200
        assert _JWT_TOKEN not in resp.text

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:kb"]
    executions = [r for r in rows if r.event_class == AuditEventClass.OPERATION_EXECUTION]
    assert len(refusals) == 2
    exec_slugs = {r.payload.get("slug") for r in executions}
    assert "good-ingest" in exec_slugs
    assert "mixed-clean-upload" in exec_slugs


def test_deep_nested_secret_key_under_secret_field_never_leaks_in_error() -> None:
    """Exceeding depth limit inside a secret-named mapping never exposes raw map keys."""
    deep: Any = {"leaf": "<password>"}
    for _ in range(18):
        deep = {"child": deep}
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(
            slug="clean-slug",
            body="Safe body.",
            metadata={"password": {_GITHUB_TOKEN: deep}},
        )
    assert exc_info.value.secret_kind == "nesting_depth_exceeded"
    assert _GITHUB_TOKEN not in str(exc_info.value)
    assert _GITHUB_TOKEN not in exc_info.value.field


@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
async def test_mixed_page_import_audits_clean_writes_and_sanitizes_secret_paths(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    """Mixed page import sanitizes secret paths in dry-run/real and audits clean writes."""
    from meho_backplane.kb.page_import import KbImportPage, KbImportRequest, import_pages

    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true" if retired else "false")
    if retired:
        monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    get_settings.cache_clear()

    clean_page = KbImportPage(
        path="products/demo/clean-page.md",
        content=(
            "---\n"
            "type: fact\n"
            "applies_to: tenant\n"
            "status: confirmed\n"
            "title: Clean Guide\n"
            "---\n\n"
            "No secrets here.\n"
        ),
    )
    secret_page = KbImportPage(
        path=f"products/demo/bad-{_GITHUB_TOKEN}.md",
        content=(
            "---\n"
            "type: fact\n"
            "applies_to: tenant\n"
            "status: confirmed\n"
            "title: Bad Guide\n"
            "---\n\n"
            f"Leaked: {_LABELLED_PASSWORD}\n"
        ),
    )

    dry_res = await import_pages(
        KbImportRequest(pages=[clean_page, secret_page], dry_run=True),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert dry_res.created_count == 1
    assert dry_res.skipped_count == 1
    assert all(_GITHUB_TOKEN not in p.path for p in dry_res.pages)

    real_res = await import_pages(
        KbImportRequest(pages=[clean_page, secret_page], dry_run=False),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert real_res.created_count == 1
    assert real_res.skipped_count == 1
    assert all(_GITHUB_TOKEN not in p.path for p in real_res.pages)

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:kb"]
    executions = [r for r in rows if r.event_class == AuditEventClass.OPERATION_EXECUTION]
    assert len(refusals) == 1
    assert _GITHUB_TOKEN not in str(refusals[0].payload)
    assert any(r.payload.get("op_id") == "kb.import" for r in executions)


async def test_page_import_audit_failure_propagates_instead_of_claiming_nothing_stored(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When write_entry commits and audit_kb_write_execution fails, raise loudly."""
    from meho_backplane.kb import page_import as page_import_mod
    from meho_backplane.kb.page_import import KbImportPage, KbImportRequest, import_pages

    async def _fail_audit(**_kwargs: Any) -> uuid.UUID:
        raise RuntimeError("audit-db-down")

    monkeypatch.setattr(page_import_mod, "audit_kb_write_execution", _fail_audit)
    clean_page = KbImportPage(
        path="products/demo/audit-fail.md",
        content=(
            "---\n"
            "type: fact\n"
            "applies_to: tenant\n"
            "status: confirmed\n"
            "title: Audit Fail Guide\n"
            "---\n\n"
            "Clean body.\n"
        ),
    )
    with pytest.raises(RuntimeError, match="audit-db-down"):
        await import_pages(
            KbImportRequest(pages=[clean_page], dry_run=False),
            tenant_id=_TENANT_A,
            actor_sub="import-admin",
        )


def test_snmp_metadata_and_json_or_command_body_secrets_are_refused() -> None:
    """Nested/sibling SNMP communities, JSON quoted credentials, and sshpass flags are refused."""
    canary = "CANARY_KB_AUDIT_" + "123456"  # gitleaks:allow -- synthetic

    # Nested and sibling SNMP community metadata.
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(
            slug="snmp-nested",
            body="Safe guide.",
            metadata={"snmp": {"community": canary}},
        )
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(
            slug="snmp-sibling",
            body="Safe guide.",
            metadata={"snmp_version": "2c", "community": canary},
        )
    # Non-SNMP community key and placeholder SNMP community stay allowed.
    check_entry_for_secrets(
        slug="non-snmp",
        body="Safe guide.",
        metadata={"forum": {"community": "public-operators"}},
    )
    check_entry_for_secrets(
        slug="snmp-placeholder",
        body="Safe guide.",
        metadata={"snmp": {"community": "<community>"}},
    )

    # Quoted JSON credential pair (including >512-char values) in body.
    # Note: command_line_secret stays excluded for KB prose per test_secret_shapes_table.
    long_secret = "L" * 1024
    for bad_body in (
        f'{{"password": "{canary}"}}',
        f'{{"password": "{long_secret}"}}',
    ):
        with pytest.raises(KbSecretDetectedError):
            check_entry_for_secrets(slug="json-body", body=bad_body)
    # Placeholder equivalents stay allowed.
    check_entry_for_secrets(
        slug="json-placeholder",
        body='{"password": "<password>"}',
    )


async def test_page_import_early_path_and_header_errors_never_echo_secret_paths(
    kb_db: Path,
) -> None:
    """Invalid-extension and missing-header page imports with secret paths refuse without echo."""
    from meho_backplane.kb.page_import import KbImportPage, KbImportRequest, import_pages

    bad_ext = KbImportPage(path=f"products/demo/bad-{_GITHUB_TOKEN}.txt", content="Clean text.")
    no_header = KbImportPage(path=f"products/demo/nohdr-{_GITHUB_TOKEN}.md", content="No header.")
    res = await import_pages(
        KbImportRequest(pages=[bad_ext, no_header], dry_run=True),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert res.skipped_count == 2
    assert _GITHUB_TOKEN not in res.model_dump_json()


async def test_mixed_directory_ingest_audits_metadata_only_write_when_retired(
    kb_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When wrapper rows are retired, a metadata-only ingest write still gets an execution audit."""
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true")
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    ingest_root = tmp_path / "ingest-meta-only"
    tenant_dir = ingest_root / str(_TENANT_A)
    tenant_dir.mkdir(parents=True)
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    get_settings.cache_clear()

    svc = KbService()
    # First ingest creates the clean document.
    (tenant_dir / "existing.md").write_text(
        "---\ntitle: Old\n---\n\nSame body.\n", encoding="utf-8"
    )
    first = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=False, actor_sub="admin-1")
    assert first.inserted_count == 1

    # Second mixed ingest: unchanged body + new title ("skipped") alongside a secret file.
    (tenant_dir / "existing.md").write_text(
        "---\ntitle: New\n---\n\nSame body.\n", encoding="utf-8"
    )
    (tenant_dir / "bad.md").write_text(f"# Bad\n\n{_LABELLED_PASSWORD}\n", encoding="utf-8")
    second = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=False, actor_sub="admin-1")
    assert second.skipped_count == 1
    assert second.error_count == 1

    rows = await _audit_rows()
    exec_rows = [
        r
        for r in rows
        if r.event_class == AuditEventClass.OPERATION_EXECUTION
        and r.payload.get("op_id") == "kb.ingest"
        and r.payload.get("slug") == "existing"
    ]
    assert len(exec_rows) == 2
    assert any(r.policy_rule == "secret_check:kb" for r in rows)


async def test_upload_secret_filename_refused_before_similarity_and_sanitized_on_early_errors(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A secret-bearing filename is checked before similarity match and never echoed."""
    from meho_backplane.kb import similar as similar_mod
    from meho_backplane.kb.similar import KbSimilarCheck, KbSimilarEntry

    allow_ui_operator_role(monkeypatch)
    op = _make_operator(tenant_id=_TENANT_A, sub="upload-filename-admin")
    async with get_sessionmaker()() as db_sess:
        session_obj = await create_session(
            db_sess,
            operator_sub=op.sub,
            tenant_id=op.tenant_id,
            access_token="access-token-plaintext",
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
        await db_sess.commit()
    session_id_str = str(session_obj.id)
    csrf = mint_csrf_token(session_id_str)
    app = _build_ui_app()
    orig_check = similar_mod.check_new_entry

    async def _always_similar(*args: Any, **kwargs: Any) -> KbSimilarCheck | None:
        # Must still invoke the real secret check before returning a similar match.
        await orig_check(*args, **kwargs)
        return KbSimilarCheck(
            similar=[
                KbSimilarEntry(
                    slug="existing-guide",
                    title="Existing",
                    excerpt="Existing guide",
                    score=0.95,
                )
            ]
        )

    monkeypatch.setattr("meho_backplane.ui.routes.kb.routes.check_new_entry", _always_similar)

    with (
        patch(
            "meho_backplane.ui.routes.kb.routes.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch(
            "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        TestClient(app) as client,
    ):
        cookies = {SESSION_COOKIE_NAME: session_id_str, CSRF_COOKIE_NAME: csrf}
        headers = {CSRF_HEADER_NAME: csrf}
        # 1. Secret filename with clean slug override must be refused before similarity echo.
        resp = client.post(
            "/ui/kb/upload",
            files={"file": (f"leak-{_GITHUB_TOKEN}.md", b"Clean guide body.", "text/markdown")},
            data={"slug": "clean-slug", "csrf_token": csrf},
            cookies=cookies,
            headers=headers,
        )
        assert resp.status_code == 200
        assert _GITHUB_TOKEN not in resp.text
        assert "[REDACTED:secret_detected]" in resp.text

        # 2. Early non-.md error must also sanitize a secret-bearing filename.
        resp_txt = client.post(
            "/ui/kb/upload",
            files={"file": (f"leak-{_GITHUB_TOKEN}.txt", b"Clean body.", "text/plain")},
            data={"slug": "clean-slug", "csrf_token": csrf},
            cookies=cookies,
            headers=headers,
        )
        assert resp_txt.status_code == 200
        assert _GITHUB_TOKEN not in resp_txt.text
        assert "[REDACTED:secret_detected]" in resp_txt.text


async def test_directory_ingest_checks_secrets_before_yaml_parse_and_slug_validation(
    kb_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret-bearing filenames and malformed YAML with secrets never leak into errors."""
    ingest_root = tmp_path / "ingest-early-secrets"
    tenant_dir = ingest_root / str(_TENANT_A)
    tenant_dir.mkdir(parents=True)
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    get_settings.cache_clear()

    bad_yaml_secret = "synthetic_yaml_pw_7766554433"
    (tenant_dir / f"BAD_{_GITHUB_TOKEN}.md").write_text("# Clean body\n", encoding="utf-8")
    (tenant_dir / "broken-yaml.md").write_text(
        f"---\ntitle: [unclosed\npassword: {bad_yaml_secret}\n---\nBody.\n",
        encoding="utf-8",
    )

    svc = KbService()
    dry = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=True, actor_sub="admin-1")
    assert dry.error_count == 2
    assert _GITHUB_TOKEN not in " ".join(dry.errors)
    assert bad_yaml_secret not in " ".join(dry.errors)

    real = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=False, actor_sub="admin-1")
    assert real.error_count == 2
    assert _GITHUB_TOKEN not in " ".join(real.errors)
    assert bad_yaml_secret not in " ".join(real.errors)
    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:kb"]
    assert len(refusals) >= 2
    for row in refusals:
        assert _GITHUB_TOKEN not in str(row.payload)
        assert bad_yaml_secret not in str(row.payload)


async def test_upload_audit_failure_aborts_single_and_bulk_uploads(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When execution audit fails after a console upload write, the upload aborts loudly."""
    allow_ui_operator_role(monkeypatch)
    op = _make_operator(tenant_id=_TENANT_A, sub="upload-audit-fail-admin")
    async with get_sessionmaker()() as db_sess:
        session_obj = await create_session(
            db_sess,
            operator_sub=op.sub,
            tenant_id=op.tenant_id,
            access_token="access-token-plaintext",
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
        await db_sess.commit()
    session_id_str = str(session_obj.id)
    csrf = mint_csrf_token(session_id_str)
    app = _build_ui_app()

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit-db-down")

    monkeypatch.setattr("meho_backplane.ui.routes.kb.routes.audit_kb_write_execution", _boom)

    with (
        patch(
            "meho_backplane.ui.routes.kb.routes.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch(
            "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        cookies = {SESSION_COOKIE_NAME: session_id_str, CSRF_COOKIE_NAME: csrf}
        headers = {CSRF_HEADER_NAME: csrf}
        resp_single = client.post(
            "/ui/kb/upload",
            files={"file": ("single-guide.md", b"Clean single body.", "text/markdown")},
            data={"slug": "single-guide", "csrf_token": csrf},
            cookies=cookies,
            headers=headers,
        )
        assert resp_single.status_code == 500

        resp_bulk = client.post(
            "/ui/kb/upload/bulk",
            files=[
                ("file", ("first-bulk.md", b"First clean body.", "text/markdown")),
                ("file", ("second-bulk.md", b"Second clean body.", "text/markdown")),
            ],
            data={"csrf_token": csrf},
            cookies=cookies,
            headers=headers,
        )
        assert resp_bulk.status_code == 500
    # Bulk upload aborted on the first file's failed audit; the second file must not be written.
    docs = await _kb_docs(_TENANT_A)
    slugs = {d.source_id for d in docs}
    assert "second-bulk" not in slugs


@pytest.mark.parametrize("body", ["password: 123456", "password: hunter2", "password: 'a b c'"])
def test_short_labelled_passwords_are_refused(body: str) -> None:
    """Short passwords after explicit password labels are rejected by the shared scanner."""
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(slug="short-pw-guide", body=body)
    assert "123456" not in str(exc_info.value)
    assert "hunter2" not in str(exc_info.value)


async def test_upload_refuses_underscore_joined_token_filename_even_with_clean_slug(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uploading backup_<token>.md with a clean slug override refuses and scrubs the filename."""
    allow_ui_operator_role(monkeypatch)
    op = _make_operator(tenant_id=_TENANT_A, sub="upload-underscore-admin")
    async with get_sessionmaker()() as db_sess:
        session_obj = await create_session(
            db_sess,
            operator_sub=op.sub,
            tenant_id=op.tenant_id,
            access_token="access-token-plaintext",
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
        await db_sess.commit()
    session_id_str = str(session_obj.id)
    csrf = mint_csrf_token(session_id_str)
    app = _build_ui_app()

    with (
        patch(
            "meho_backplane.ui.routes.kb.routes.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        patch(
            "meho_backplane.ui.auth.refresh.verify_access_token_with_refresh",
            return_value=(session_obj, op),
        ),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/ui/kb/upload",
            files={"file": (f"backup_{_GITHUB_TOKEN}.md", b"Clean guide body.", "text/markdown")},
            data={"slug": "clean-upload-slug", "csrf_token": csrf},
            cookies={SESSION_COOKIE_NAME: session_id_str, CSRF_COOKIE_NAME: csrf},
            headers={CSRF_HEADER_NAME: csrf},
        )
    assert resp.status_code == 200
    assert _GITHUB_TOKEN not in resp.text
    assert "[REDACTED:secret_detected]" in resp.text
    docs = await _kb_docs(_TENANT_A)
    assert all(d.source_id != "clean-upload-slug" for d in docs)


async def test_page_import_scans_parsed_metadata_before_header_validation(
    kb_db: Path,
) -> None:
    """Malformed lesson headers carrying secret metadata refuse without echoing the secret."""
    from meho_backplane.kb.page_import import KbImportPage, KbImportRequest, import_pages

    canary = "synthetic_header_cred_998877"
    page = KbImportPage(
        path="ops/bad-header.md",
        content=(
            "---\n"
            "type: procedure\n"
            "applies_to: internal\n"
            "status: active\n"
            f"summary:\n  credentials: {canary}\n"
            "---\n"
            "Clean body text.\n"
        ),
    )
    dry = await import_pages(
        KbImportRequest(pages=[page], dry_run=True),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert dry.skipped_count == 1
    assert canary not in str(dry.model_dump())

    real = await import_pages(
        KbImportRequest(pages=[page], dry_run=False),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert real.skipped_count == 1
    assert canary not in str(real.model_dump())
    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:kb"]
    assert refusals
    assert all(canary not in str(r.payload) for r in refusals)


def test_backtick_and_multiline_short_passwords_are_refused() -> None:
    """Backtick and multiline short passwords are refused; placeholders stay allowed."""
    for bad_body in (
        "password: `abc`",
        "password:\n  abc",
        "password:\n  `abc`",
        'password:\n  "abc"',
    ):
        with pytest.raises(KbSecretDetectedError):
            check_entry_for_secrets(slug="short-pw-format", body=bad_body)

    for safe_body in (
        "password: `<password>`",
        "password:\n  <password>",
        "password:\n  ${DB_PASSWORD}",
        "vault_path: tenants/example/db",
    ):
        check_entry_for_secrets(slug="short-pw-placeholder", body=safe_body)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "real"])
async def test_directory_ingest_malformed_nested_header_secret_never_leaks(
    kb_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """A malformed header with a nested secret refuses before LessonHeaderError echoes it."""
    canary = "CANARY_WALKER_HDR_" + "998877"  # gitleaks:allow -- synthetic
    ingest_root = tmp_path / f"ingest-hdr-{dry_run}"
    tenant_dir = ingest_root / str(_TENANT_A)
    tenant_dir.mkdir(parents=True)
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    get_settings.cache_clear()

    (tenant_dir / "bad-header.md").write_text(
        f"---\nsummary: {{snmp: {{community: {canary}}}}}\n---\n\nClean body.\n",
        encoding="utf-8",
    )
    svc = KbService()
    report = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=dry_run, actor_sub="admin-1")
    assert report.error_count == 1
    dumped = report.model_dump_json()
    assert canary not in dumped
    assert "secret" in dumped.lower()

    rows = await _audit_rows()
    if not dry_run:
        assert any(r.policy_rule == "secret_check:kb" for r in rows)
    for row in rows:
        assert canary not in str(row.payload)


def test_structured_json_and_yaml_body_secrets_are_refused() -> None:
    """Structured name/value pairs, secret arrays, and nested SNMP YAML are refused in body."""
    canary = "testpw7"  # gitleaks:allow -- synthetic short secret
    for bad_body in (
        f'{{"name":"password","value":"{canary}"}}',
        f'{{"password":["{canary}"]}}',
        f"snmp:\n  community: {canary}\n",
    ):
        with pytest.raises(KbSecretDetectedError) as exc_info:
            check_entry_for_secrets(slug="structured-body", body=bad_body)
        assert canary not in str(exc_info.value)

    for safe_body in (
        '{"name":"password","value":"<password>"}',
        '{"password":["${TOKEN}"]}',
        "snmp:\n  community: <community>\n",
    ):
        check_entry_for_secrets(slug="structured-placeholder", body=safe_body)


def test_prose_yaml_fallback_and_recursion_error_fail_closed() -> None:
    """Prose with DB_PASSWORD: <secret> (invalid YAML) and deep YAML nesting fail closed."""
    canary = "testpw7"  # gitleaks:allow -- synthetic short secret
    prose_body = f"Use this config.\n\nDB_PASSWORD: {canary}\n\nRestart the service."
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(slug="prose-db-pw", body=prose_body)
    assert canary not in str(exc_info.value)

    deep_yaml = "password: " + "[" * 5000 + "]" * 5000
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(slug="deep-yaml", body=deep_yaml)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "real"])
async def test_malformed_yaml_header_parse_error_never_echoes_source_secret(
    kb_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """Malformed YAML headers report parser error + line/col without raw PyYAML source snippets."""
    from meho_backplane.kb.page_import import KbImportPage, KbImportRequest, import_pages

    canary = "canval9"  # gitleaks:allow -- synthetic
    # Unclosed flow mapping in front-matter causes PyYAML ParserError with source snippet.
    bad_md = f"---\nlabel: {{note: {canary}\n---\n\nClean body.\n"

    # 1. page_import path
    imp = await import_pages(
        KbImportRequest(
            pages=[KbImportPage(path="products/demo/bad-yaml.md", content=bad_md)], dry_run=dry_run
        ),
        tenant_id=_TENANT_A,
        actor_sub="import-admin",
    )
    assert imp.skipped_count == 1
    assert canary not in imp.model_dump_json()

    # 2. directory ingest / file_walker path
    ingest_root = tmp_path / f"ingest-bad-yaml-{dry_run}"
    tenant_dir = ingest_root / str(_TENANT_A)
    tenant_dir.mkdir(parents=True)
    monkeypatch.setenv("KB_INGEST_ROOT", str(ingest_root))
    get_settings.cache_clear()
    (tenant_dir / "bad-yaml.md").write_text(bad_md, encoding="utf-8")

    svc = KbService()
    report = await svc.ingest_directory(tenant_dir, _TENANT_A, dry_run=dry_run, actor_sub="admin-1")
    assert report.error_count == 1
    assert canary not in report.model_dump_json()


@pytest.mark.slow_runner_tolerant
def test_many_unclosed_fences_scan_in_linear_time() -> None:
    """Pathological repeated opening code fences scan in O(n) time without ReDoS."""
    import time

    from meho_backplane.kb.secret_check import find_secret
    from tests._time_limits import check_time_limit

    payload = "```yaml\n" * 8_000 + "password: <password>\n"
    start = time.monotonic()
    hit = find_secret(payload)
    elapsed_ms = (time.monotonic() - start) * 1000.0
    assert hit is None
    check_time_limit(elapsed_ms, 500.0, "kb secret scan on 8,000 unclosed fences")


async def test_reembed_kb_entry_skips_secret_check_for_existing_stored_doc(
    kb_db: Path,
) -> None:
    """Re-embedding an already-stored legacy KB entry succeeds even if it matches the new check."""
    from sqlalchemy import update

    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Document
    from meho_backplane.kb.revisions import write_entry
    from meho_backplane.retrieval.reembed import _reembed_kb_entry

    doc, _rev_id, _created = await write_entry(
        tenant_id=_TENANT_A,
        slug="legacy-reembed-entry",
        body="Initial clean body.",
        metadata_for=lambda _cur: {"title": "Legacy", "status": "confirmed"},
    )
    async with get_sessionmaker()() as db:
        await db.execute(
            update(Document)
            .where(Document.id == doc.id)
            .values(body="Password: stored in Vault at the tenant path.")
        )
        await db.commit()

    outcome = await _reembed_kb_entry(_TENANT_A, "legacy-reembed-entry")
    assert outcome == "done"


@pytest.mark.parametrize("prefix", ["backup_", "_", "__", "backup__"])
@pytest.mark.parametrize("nested_secret", [False, True])
async def test_metadata_key_with_underscore_prefixed_token_is_refused_without_echo(
    kb_db: Path,
    prefix: str,
    nested_secret: bool,
) -> None:
    """Underscore-prefixed token in a metadata key is caught before safe_key can echo it."""
    from meho_backplane.kb.revisions import write_entry
    from meho_backplane.kb.secret_check import KbSecretDetectedError

    token = "ghp_" + "A" * 36
    bad_key = f"{prefix}{token}"
    nested_val: Any = {"password": "SuperSecretValue1234!"} if nested_secret else "ok"

    with pytest.raises(KbSecretDetectedError) as exc_info:
        await write_entry(
            tenant_id=_TENANT_A,
            slug="clean-slug",
            body="Clean body.",
            metadata_for=lambda _cur: {bad_key: nested_val},
        )

    assert token not in exc_info.value.field
    assert token not in str(exc_info.value)
    assert exc_info.value.field == "metadata.<key 0>"

    for row in await _audit_rows():
        assert token not in repr(row.params_redacted)
        assert token not in repr(row.result_summary)


@pytest.mark.parametrize(
    ("fence_open", "fence_close"),
    [
        ("~~~yaml", "~~~"),
        ("```yaml", ""),
        ("~~~yaml", ""),
    ],
)
async def test_tilde_and_unclosed_fenced_yaml_secrets_refused_before_embed_or_store(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    fence_open: str,
    fence_close: str,
) -> None:
    """Tilde fences and unclosed fenced YAML blocks are scanned before embedding or storage."""
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Document
    from meho_backplane.kb.secret_check import KbSecretDetectedError
    from meho_backplane.kb.service import KbService

    secret_val = "testpw7"
    body = f"Runbook note:\n\n{fence_open}\nenv:\n  - name: DB_PASSWORD\n    value: {secret_val}\n"
    if fence_close:
        body += f"{fence_close}\n"

    embed_mock = AsyncMock()
    monkeypatch.setattr(
        "meho_backplane.retrieval.indexer.get_embedding_service", lambda: embed_mock
    )
    svc = KbService()
    with pytest.raises(KbSecretDetectedError) as exc_info:
        await svc.create_entry(_TENANT_A, "tilde-unclosed-secret", body)

    assert secret_val not in str(exc_info.value)
    assert embed_mock.embed.await_count == 0
    assert embed_mock.embed_batch.await_count == 0
    async with get_sessionmaker()() as db:
        docs = (await db.execute(select(Document))).scalars().all()
    assert docs == []


@pytest.mark.parametrize(
    "body",
    [
        "Notes\n\n    env:\n      - name: DB_PASSWORD\n        value: testpw7\n\nDone.",
        "Notes\n\n> env:\n>   - name: DB_PASSWORD\n>     value: testpw7\n",
        "Notes\n\n> > env:\n> >   - name: DB_PASSWORD\n> >     value: testpw7\n",
        "Notes\n\n- name: DB_PASSWORD\n  value: testpw7\n",
        "Notes\n\n- name: DB_PASSWORD\n\n  value: testpw7\n",
        "Notes\n\n- value: testpw7\n  name: DB_PASSWORD\n",
        "Notes\n\n- name: DB_PASSWORD\n  # one\n  # two\n  # three\n  value: testpw7\n",
        'Use this config.\n- "name": DB_PASSWORD\n  "value": testpw7\n',
        "Use this config.\n- name: DB_PASSWORD\n  value:\n    testpw7\n",
    ],
)
async def test_indented_blockquoted_and_inline_yaml_name_value_secrets_refused(
    kb_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
) -> None:
    """Indented, blockquoted, and bare YAML name/value secrets are refused before embed/store."""
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Document
    from meho_backplane.kb.secret_check import KbSecretDetectedError
    from meho_backplane.kb.service import KbService

    embed_mock = AsyncMock()
    monkeypatch.setattr(
        "meho_backplane.retrieval.indexer.get_embedding_service", lambda: embed_mock
    )
    svc = KbService()
    with pytest.raises(KbSecretDetectedError) as exc_info:
        await svc.create_entry(_TENANT_A, "indented-yaml-secret", body)

    assert "testpw7" not in str(exc_info.value)
    assert ("ghp_" + "A" * 36) not in str(exc_info.value)
    assert embed_mock.embed.await_count == 0
    assert embed_mock.embed_batch.await_count == 0
    async with get_sessionmaker()() as db:
        docs = (await db.execute(select(Document))).scalars().all()
    assert docs == []


@pytest.mark.slow_runner_tolerant
def test_yaml_block_placeholder_allowed_and_real_block_secret_refused() -> None:
    """Block placeholders pass; real/mixed secrets and prose-adjacent SNMP fail."""
    import time

    from meho_backplane.kb.secret_check import find_secret
    from tests._time_limits import check_time_limit

    assert find_secret("password: |\n  <password>\n") is None
    assert find_secret("password: >-\n  ${DB_PASSWORD}\n") is None
    assert find_secret("env:\n  - name: DB_PASSWORD\n    value: |\n      <password>\n") is None
    assert find_secret("password: |\n  realpass99\n") is not None
    assert find_secret("password: |\n  <password>\n  realpass99\n") is not None
    # Mixed placeholder + same-line/multiline/blockquoted YAML scalar continuations refused.
    assert find_secret("- name: DB_PASSWORD\n  value: <password>\n    realpass99\n") is not None
    assert find_secret("snmp:\n  community: <community> realpass99\n") is not None
    assert find_secret("snmp:\n  community: <community>\n    realpass99\n") is not None
    assert find_secret("snmp:\n  community:\n    <community>\n    realpass99\n") is not None
    assert find_secret("> snmp:\n>   community: <community>\n>     realpass99\n") is not None
    assert find_secret("passwords:\n  - <password>\n    realpass99\n") is not None
    assert find_secret("passwords:\n  - <password>\n  - realpass99\n") is not None
    # Standalone placeholder scalars and placeholder-only YAML lists stay allowed.
    assert find_secret("snmp:\n  community: <community>\n") is None
    assert find_secret("snmp:\n  community:\n    <community>\n") is None
    assert find_secret("passwords:\n  - <password>\n") is None
    assert find_secret('passwords: ["<password>"]\n') is None
    # Prose-adjacent SNMP credentials (even after colon-bearing prose or in blockquotes) refused.
    assert find_secret("Use this config.\nsnmp:\n  community: realpass99\n") is not None
    assert find_secret("Use this config.\nsnmp:\n  community: realpass99\nDone.\n") is not None
    prose_colon_snmp = (
        "Note: use this config.\nThese are the settings.\nsnmp:\n  community: realpass99\n"
    )
    assert find_secret(prose_colon_snmp) is not None
    quoted_prose_snmp = (
        "> Note: use this config.\n> These are the settings.\n> snmp:\n>   community: realpass99\n"
    )
    assert find_secret(quoted_prose_snmp) is not None
    # Long leading-space lines and repeated block placeholders must scan in O(n) linear time.
    started = time.monotonic()
    assert find_secret(" " * 32_000 + "x\npassword: <password>\n") is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 500.0, "kb secret scan on long leading-space line"
    )
    started = time.monotonic()
    assert find_secret("password: |\n  <password>\n" * 16_000) is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 1500.0, "kb secret scan on 16k block placeholders"
    )


@pytest.mark.slow_runner_tolerant
def test_yaml_merges_aliases_and_flow_mappings_fail_closed_in_linear_time() -> None:
    """YAML merges enforce receiving context, alias DAGs run in O(V+E), flow maps match block."""
    import time

    from meho_backplane.kb.secret_check import find_secret
    from tests._time_limits import check_time_limit

    # 1. YAML merge keys inherit into receiving mapping's credential context (including duplicates).
    assert (
        find_secret("defaults: &d {value: realpass99}\nenv: {<<: *d, name: DB_PASSWORD}\n")
        is not None
    )
    assert (
        find_secret(
            'defaults: &d {value: "<password>", value: realpass99}\n'
            "env: {<<: *d, name: DB_PASSWORD}\n"
        )
        is not None
    )
    assert (
        find_secret("a: &a {name: DB_PASSWORD}\nb: &b {value: realpass99}\nenv: {<<: [*a, *b]}\n")
        is not None
    )
    assert (
        find_secret("a: &a {value: realpass99}\nb: &b {<<: *a}\nenv: {<<: *b, name: DB_PASSWORD}\n")
        is not None
    )
    assert find_secret("defaults: &d {community: realpass99}\nsnmp: {<<: *d}\n") is not None
    assert (
        find_secret('defaults: &d {value: "<password>"}\nenv: {<<: *d, name: DB_PASSWORD}\n')
        is None
    )
    # Repeated separate ``<<:`` merge keys evaluate all merged values (later wins in PyYAML).
    assert (
        find_secret(
            'a: &a {value: "<password>"}\nb: &b {value: realpass99}\n'
            "env: {<<: *a, <<: *b, name: DB_PASSWORD}\n"
        )
        is not None
    )
    # Malformed merge alias DAG (4^10 = 1M copies without dedup) stays O(V+E) and bounded.
    bad_merge_lines = ["m0: &m0 {<<: [x]}"]
    for lvl in range(1, 11):
        prev = f"*m{lvl - 1}"
        bad_merge_lines.append(f"m{lvl}: &m{lvl} {{<<: [{prev}, {prev}, {prev}, {prev}]}}")
    bad_merge_lines.append("env: {<<: *m10, name: DB_PASSWORD}")
    started = time.monotonic()
    assert find_secret("\n".join(bad_merge_lines) + "\n") is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 500.0, "kb secret scan on malformed merge alias DAG"
    )
    # Deeply nested merge chain fails closed cleanly instead of raising RecursionError.
    deep_merge_lines = ['m0: &m0 {value: "<password>"}']
    for lvl in range(1, 1_100):
        deep_merge_lines.append(f"m{lvl}: &m{lvl} {{<<: *m{lvl - 1}}}")
    deep_merge_lines.append("env: {<<: *m1099, name: DB_PASSWORD}")
    assert find_secret("\n".join(deep_merge_lines) + "\n") is not None

    # 2. Repeated YAML alias DAG (5^10 = 9.7M expanded paths) finishes in milliseconds.
    # Use ``db_password`` so the YAML AST walker (not _LABELLED_SECRET_RE) evaluates the DAG.
    alias_lines = ['a0: &a0 ["<password>", "<password>", "<password>", "<password>", "<password>"]']
    for lvl in range(1, 10):
        prev = f"*a{lvl - 1}"
        alias_lines.append(f"a{lvl}: &a{lvl} [{prev}, {prev}, {prev}, {prev}, {prev}]")
    alias_lines.append("db_password: *a9")
    alias_doc = "\n".join(alias_lines) + "\n"
    started = time.monotonic()
    assert find_secret(alias_doc) is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 500.0, "kb secret scan on YAML alias DAG"
    )

    bad_alias_doc = alias_doc.replace('"<password>"', '"realpass99"', 1)
    started = time.monotonic()
    assert find_secret(bad_alias_doc) is not None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 500.0, "kb secret scan on bad YAML alias DAG"
    )

    # 3. Safe flow YAML/JSON mappings (incl. nested & empty strings) pass; flow-sets fail closed.
    assert find_secret("password: {}\n") is None
    assert find_secret('password: {value: "<password>"}\n') is None
    assert find_secret("password: {value: <password>}\n") is None
    assert find_secret('{"password": {}}\n') is None
    assert find_secret('{"password": {"value": "<password>"}}\n') is None
    assert find_secret('{"password": {"nested": {"value": "<password>"}}}\n') is None
    assert find_secret('{"password": {"value": ""}}\n') is None
    assert find_secret('{"password": {"value": "[REDACTED:param_name]"}}\n') is None
    assert find_secret("password_max_age_days: 90\npassword_min_length: 12\n") is None
    assert find_secret("env: {name: password_max_age_days, value: 90}\n") is None
    assert find_secret("env: {name: DB_PASSWORD, value: 123456}\n") is not None
    assert find_secret("password: 123456\n") is not None
    assert find_secret("password: |2-\n  <password>\n") is None
    assert find_secret("password: |-2\n  <password>\n") is None
    assert find_secret("password: |2-\n  realpass99\n") is not None
    assert find_secret("<config>\n  <password> realpass99 </password>\n</config>\n") is not None
    assert find_secret("<config>\n  <password>${DB_PASSWORD}</password>\n</config>\n") is None
    assert find_secret("<config>\n  <password>&lt;password&gt;</password>\n</config>\n") is None
    assert find_secret("password: {value: realpass99}\n") is not None
    assert find_secret("password: {mysecret}\n") is not None
    assert find_secret("password: {abc}\n") is not None
    assert find_secret("password: {abc }\n") is not None
    assert find_secret('password: {"hunter2"}\n') is not None
    assert find_secret("password: {} realpass99\n") is not None
    assert find_secret("password: {unclosed\n") is not None
    assert find_secret('{"password": {"value": "realpass99"}}\n') is not None
    assert find_secret('{"password": {"nested": {"value": "realpass99"}}}\n') is not None


def test_r29_escaped_scalars_metadata_key_pairs_and_markdown_numeric_settings() -> None:
    """R29: escaped JSON/YAML scalars, metadata key/value pairs, and Markdown numeric pairs."""
    from meho_backplane.kb.secret_check import (
        KbSecretDetectedError,
        check_entry_for_secrets,
        find_secret,
    )

    # 1. Escaped scalars in JSON/YAML are decoded and scanned by general secret patterns.
    assert find_secret(r'{"note":"password\u003drealpass99"}') is not None
    assert find_secret(r'{"pass\u0077ord":"realpass99"}') is not None
    assert find_secret(r'{"note":"ghp\u005f' + "A" * 36 + '"}') is not None
    assert find_secret(r'{"note":"password\u003d<password>"}') is None
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(slug="clean", body=r'{"note":"password\u003drealpass99"}')
    assert "realpass99" not in str(exc_info.value)

    # 2. Metadata key/value pairs enforce the same secret + numeric/placeholder rules as name/value.
    with pytest.raises(KbSecretDetectedError) as exc_info:
        check_entry_for_secrets(
            slug="clean",
            body="Clean body.",
            metadata={"key": "password", "value": "realpass99"},
        )
    assert "realpass99" not in str(exc_info.value)
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(
            slug="clean",
            body="Clean body.",
            metadata={"key": "password", "value": 123456},
        )
    check_entry_for_secrets(
        slug="clean",
        body="Clean body.",
        metadata={"key": "password_max_age_days", "value": 90},
    )
    check_entry_for_secrets(
        slug="clean",
        body="Clean body.",
        metadata={"key": "password", "value": "<password>"},
    )

    # 3. Markdown fallback honors number_name_is_secret for numeric settings and refuses secrets.
    clean_md = "Notes\n\n- name: password_max_age_days\n  value: 90\n"
    check_entry_for_secrets(slug="clean", body=clean_md)
    clean_md_rev = "Notes\n\n- value: 90\n  key: password_max_age_days\n"
    check_entry_for_secrets(slug="clean", body=clean_md_rev)
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(
            slug="clean",
            body="Notes\n\n- name: password\n  value: 123456\n",
        )
    with pytest.raises(KbSecretDetectedError):
        check_entry_for_secrets(
            slug="clean",
            body="Notes\n\n- name: password_max_age_days\n  value: 90\n    realpass99\n",
        )


@pytest.mark.slow_runner_tolerant
def test_r30_markdown_fallback_and_yaml_scalar_checks_stay_linear() -> None:
    """R30: repeated name/value lines and large scalar YAML blocks scan in linear O(n) time."""
    import time

    from meho_backplane.kb.secret_check import _find_yaml_name_value_pair_line, find_secret
    from tests._time_limits import check_time_limit

    repeated_pairs = "Notes\n\n" + ("name: password_max_age_days\nvalue: 90\n" * 4_000)
    started = time.monotonic()
    assert _find_yaml_name_value_pair_line(repeated_pairs) is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0,
        1000.0,
        "markdown fallback on 4000 repeated numeric name/value lines",
    )

    large_yaml = (
        "  \npassword_max_age_days: 90\n"
        + "".join(f"k{i}: plain-note-value-{i}\n" for i in range(4_000))
        + "\n  "
    )
    started = time.monotonic()
    assert find_secret(large_yaml) is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0,
        2000.0,
        "yaml AST scalar scan on 4000 plain scalars with boundary whitespace",
    )


@pytest.mark.slow_runner_tolerant
def test_identifier_underscore_scan_linear_and_catches_wrapped_tokens() -> None:
    """Long underscore runs scan in linear time; wrapped/prefixed tokens are refused safely."""
    import time

    from meho_backplane.kb.secret_check import (
        KbSecretDetectedError,
        check_entry_for_secrets,
        find_secret_in_identifier,
    )
    from tests._time_limits import check_time_limit

    started = time.monotonic()
    assert find_secret_in_identifier("_" * 32_000) is None
    check_time_limit(
        (time.monotonic() - started) * 1000.0, 500.0, "kb identifier scan on 32k underscores"
    )

    wrapped_ghp = "_" + "ghp_" + "A" * 36 + "_"
    tokens = [
        wrapped_ghp,
        "_sk_live_" + "a" * 24,
        "_rk_live_" + "b" * 24,
        "_xoxd-1234567890-abcdef123456",
    ]
    for tok in tokens:
        assert find_secret_in_identifier(tok) is not None, tok
        with pytest.raises(KbSecretDetectedError) as exc_info:
            check_entry_for_secrets(
                slug="safe-slug",
                body="Safe body.",
                metadata={tok: {"password": "nested-value-99"}},
            )
        assert tok not in str(exc_info.value)
        assert tok not in exc_info.value.field
