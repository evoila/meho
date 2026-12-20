# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for write-time secret-shape checks on Memory and Broadcast surfaces."""

from __future__ import annotations

import ast
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import meho_backplane
from meho_backplane.api.v1.broadcast import router as broadcast_api_router
from meho_backplane.api.v1.memory import router as memory_api_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.agent_admission import AgentAdmission
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.broadcast.agent_events import AgentAnnouncementEvent
from meho_backplane.broadcast.publisher import publish_agent_announcement
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AgentAnnouncement, AuditEventClass, AuditLog, Document, Tenant
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.server import router as mcp_router
from meho_backplane.mcp.session_binding import issue_session_id
from meho_backplane.memory.revisions import write_entry
from meho_backplane.memory.schemas import MemoryScope
from meho_backplane.memory.service import MemoryService
from meho_backplane.middleware import RequestContextMiddleware, verify_jwt_and_bind
from meho_backplane.redaction.free_text_secret_check import (
    FreeTextSecretDetectedError,
    check_free_text_fields,
)
from meho_backplane.settings import get_settings
from tests._kb_embedding_stub import fake_embedding_service
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER

_TENANT_A = uuid.UUID("33333333-3333-3333-3333-333333333333")
_TENANT_B = uuid.UUID("44444444-4444-4444-4444-444444444444")

_GITHUB_TOKEN = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
_PEM_KEY = (
    "-----BEGIN RSA "
    + "PRIVATE KEY-----\nMIIEpAIBAAKCAQEA9fakeMemoryBroadcastKeyMaterial123456\n"
    + "-----END RSA "
    + "PRIVATE KEY-----"
)
_JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    + "eyJzdWIiOiJtZW0tYnJvYWRjYXN0LXRlc3QiLCJyb2xlIjoiYWRtaW4ifQ."
    + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_BEARER_SECRET = "Bearer " + "tok_live_mem_bcast_secret_1122334455667788"
_PASSWORD_SECRET = "CANARY_MEM_BCAST_PASSWORD_556677"
_LABELLED_PASSWORD = f"password: {_PASSWORD_SECRET}"


def _make_operator(
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    sub: str = "op-mem-bcast",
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


def _agent_admission(op: Operator) -> AgentAdmission:
    return AgentAdmission(
        source="agent_principal",
        principal_sub=op.sub,
        owner_sub="agent-client-1",
        actor_sub=None,
        run_id=None,
        work_ref=None,
    )


@pytest.fixture
async def mem_bcast_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    db_path = tmp_path / "mem_bcast_secrets.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "7")
    get_settings.cache_clear()
    reset_engine_for_testing()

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
        yield

    reset_engine_for_testing()
    get_settings.cache_clear()


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        res = await session.execute(select(AuditLog).order_by(AuditLog.occurred_at.asc()))
        return list(res.scalars().all())


async def _memory_docs(tenant_id: uuid.UUID) -> list[Document]:
    async with get_sessionmaker()() as session:
        res = await session.execute(
            select(Document).where(Document.tenant_id == tenant_id, Document.source == "memory")
        )
        return list(res.scalars().all())


async def _announcements(tenant_id: uuid.UUID) -> list[AgentAnnouncement]:
    async with get_sessionmaker()() as session:
        res = await session.execute(
            select(AgentAnnouncement).where(AgentAnnouncement.tenant_id == tenant_id)
        )
        return list(res.scalars().all())


def _build_api_app(operator: Operator) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(memory_api_router)
    app.include_router(broadcast_api_router)
    app.include_router(mcp_router)
    app.dependency_overrides[verify_jwt_and_bind] = lambda: operator
    app.dependency_overrides[verify_mcp_jwt_and_bind] = lambda: operator
    return app


# ---------------------------------------------------------------------------
# Unit tests for check_free_text_fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "text", "canary"),
    [
        ("vendor_token", f"Use {_GITHUB_TOKEN}", _GITHUB_TOKEN),
        ("pem_key", f"Key:\n{_PEM_KEY}", "MIIEpAIBAAKCAQEA9fakeMemoryBroadcast"),
        ("jwt", f"JWT {_JWT_TOKEN}", _JWT_TOKEN),
        ("bearer", f"Auth {_BEARER_SECRET}", "tok_live_mem_bcast_secret_1122334455667788"),
        ("password", f"Config: {_LABELLED_PASSWORD}", _PASSWORD_SECRET),
    ],
)
def test_free_text_secret_scanner_refuses_secret_shapes_without_echo(
    label: str, text: str, canary: str
) -> None:
    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        check_free_text_fields(surface_label="Memory entry", fields={"body": text})
    assert exc_info.value.field == "body"
    assert canary not in str(exc_info.value)


def test_free_text_secret_scanner_accepts_placeholders_and_clean_text() -> None:
    check_free_text_fields(
        surface_label="Memory entry",
        fields={
            "body": (
                "Set `password: <password>`, `api_key=${TOKEN}`, "
                "`Authorization: Bearer <token>`, `password: ********`."
            )
        },
        metadata={"password": "<password>", "token": "${TOKEN}"},
    )


# ---------------------------------------------------------------------------
# Memory REST, MCP, and direct sink tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cutover", ["false", "true"], ids=["cutover-off", "cutover-on"])
async def test_memory_rest_and_mcp_refuse_secrets_and_write_audit_row(
    mem_bcast_db: None,
    monkeypatch: pytest.MonkeyPatch,
    cutover: str,
) -> None:
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", cutover)
    get_settings.cache_clear()
    op = _make_operator()
    app = _build_api_app(op)

    with TestClient(app) as client:
        # REST clean create succeeds
        ok = client.post(
            "/api/v1/memory",
            json={"scope": "user", "slug": "clean-note", "body": "Prefer compact tables."},
        )
        assert ok.status_code == 201, ok.text

        # REST secret create refused with 422 and zero secret echo
        bad = client.post(
            "/api/v1/memory",
            json={"scope": "user", "slug": "secret-note", "body": f"Token: {_GITHUB_TOKEN}"},
        )
        assert bad.status_code == 422
        assert _GITHUB_TOKEN not in bad.text

        # REST metadata secret refused
        bad_meta = client.post(
            "/api/v1/memory",
            json={
                "scope": "user",
                "slug": "secret-meta",
                "body": "Clean text.",
                "metadata": {"password": _PASSWORD_SECRET},
            },
        )
        assert bad_meta.status_code == 422
        assert _PASSWORD_SECRET not in bad_meta.text

        # MCP add_to_memory secret refused with -32602 + reason=secret_detected
        session_id = str(issue_session_id(op))
        mcp_bad = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "add_to_memory",
                    "arguments": {
                        "scope": "user",
                        "slug": "mcp-secret",
                        "body": f"Key:\n{_PEM_KEY}",
                    },
                },
            },
            headers={"Mcp-Session-Id": session_id},
        ).json()
        assert mcp_bad["error"]["code"] == -32602
        assert mcp_bad["error"]["data"]["reason"] == "secret_detected"
        assert "MIIEpAIBAAKCAQEA9fakeMemoryBroadcast" not in str(mcp_bad)

    docs = await _memory_docs(_TENANT_A)
    assert len(docs) == 1
    assert docs[0].body == "Prefer compact tables."
    assert await _memory_docs(_TENANT_B) == []

    rows = await _audit_rows()
    refusals = [
        r
        for r in rows
        if r.event_class == AuditEventClass.POLICY_DECISION
        and r.policy_rule == "secret_check:memory"
    ]
    assert len(refusals) == 3
    for r in refusals:
        assert r.policy_decision == "deny"
        assert r.status_code == 422
        assert r.tenant_id == _TENANT_A
        assert _GITHUB_TOKEN not in str(r.payload)
        assert _PASSWORD_SECRET not in str(r.payload)


async def test_memory_direct_sink_and_second_tenant_isolation(mem_bcast_db: None) -> None:
    svc = MemoryService()
    op_b = _make_operator(tenant_id=_TENANT_B, sub="op-b")
    await svc.remember(op_b, scope=MemoryScope.USER, slug="b-clean", body="Tenant B note.")

    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        await write_entry(
            tenant_id=_TENANT_A,
            source_id="user:op-a:direct",
            kind="memory-user",
            body=f"Direct write {_LABELLED_PASSWORD}",
            metadata={"scope": "user"},
            written_by_sub="op-a",
        )
    assert _PASSWORD_SECRET not in str(exc_info.value)
    assert await _memory_docs(_TENANT_A) == []
    assert len(await _memory_docs(_TENANT_B)) == 1


# ---------------------------------------------------------------------------
# Broadcast REST, MCP, and direct publish sink tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "payload_override", "canary"),
    [
        ("activity", {"activity": f"Rotating {_GITHUB_TOKEN}"}, _GITHUB_TOKEN),
        (
            "scope",
            {"scope": f"Auth {_BEARER_SECRET}"},
            "tok_live_mem_bcast_secret_1122334455667788",
        ),
        ("target", {"target": f"host-{_JWT_TOKEN[:40]}-{_GITHUB_TOKEN}"}, _GITHUB_TOKEN),
        ("targets", {"targets": ["clean-host", f"bad-{_GITHUB_TOKEN}"]}, _GITHUB_TOKEN),
        ("work_ref", {"work_ref": f"ticket:{_GITHUB_TOKEN}"}, _GITHUB_TOKEN),
    ],
)
async def test_broadcast_rest_and_mcp_refuse_secrets_in_every_field(
    mem_bcast_db: None,
    field_name: str,
    payload_override: dict[str, Any],
    canary: str,
) -> None:
    op = _make_operator(sub="agent-sub-1")
    admission = _agent_admission(op)
    app = _build_api_app(op)

    base_payload: dict[str, Any] = {
        "activity": "Checking cluster health",
        "phase": "start",
        **payload_override,
    }

    with (
        patch(
            "meho_backplane.api.v1.broadcast.resolve_agent_admission",
            new=AsyncMock(return_value=admission),
        ),
        patch(
            "meho_backplane.api.v1.broadcast.enforce_announce_rate_limit",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "meho_backplane.mcp.tools.broadcast.resolve_agent_admission",
            new=AsyncMock(return_value=admission),
        ),
        patch(
            "meho_backplane.mcp.tools.broadcast.enforce_announce_rate_limit",
            new=AsyncMock(return_value=None),
        ),
        patch("meho_backplane.mcp.tools.broadcast.require_agent_caller", return_value=None),
        TestClient(app) as client,
    ):
        r_rest = client.post("/api/v1/broadcast/announce", json=base_payload)
        assert r_rest.status_code == 422, r_rest.text
        assert r_rest.json()["detail"]["code"] == "secret_detected"
        assert canary not in r_rest.text

        session_id = str(issue_session_id(op))
        r_mcp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "meho_broadcast_announce", "arguments": base_payload},
            },
            headers={"Mcp-Session-Id": session_id},
        ).json()
        assert r_mcp["error"]["code"] == -32602
        assert r_mcp["error"]["data"]["code"] == "secret_detected"
        assert canary not in json.dumps(r_mcp)

    assert await _announcements(_TENANT_A) == []
    rows = await _audit_rows()
    refusals = [
        r
        for r in rows
        if r.event_class == AuditEventClass.POLICY_DECISION
        and r.policy_rule == "secret_check:broadcast"
    ]
    assert len(refusals) == 2
    for r in refusals:
        assert r.tenant_id == _TENANT_A
        assert canary not in str(r.payload)
    mcp_refusal = [r for r in refusals if r.payload.get("surface") == "mcp"]
    assert len(mcp_refusal) == 1
    assert str(mcp_refusal[0].agent_session_id) == session_id
    assert mcp_refusal[0].payload.get("agent_session_id") == session_id


def test_memory_metadata_rejects_numeric_and_container_secret_values() -> None:
    """Numeric and container values under secret-named keys or pairs are rejected."""
    for bad_meta in (
        {"password": 123456},
        {"password": ["test-only-example-value"]},
        {"password": {"raw": "test-only-example-value"}},
        {"items": [{"name": "password", "value": 123456}]},
        {"items": [{"name": "password", "value": ["test-only-example-value"]}]},
    ):
        with pytest.raises(FreeTextSecretDetectedError):
            check_free_text_fields(
                surface_label="Memory entry",
                fields={"body": "Clean memory text."},
                metadata=bad_meta,
            )

    check_free_text_fields(
        surface_label="Memory entry",
        fields={"body": "Clean memory text."},
        metadata={
            "password_max_age_days": 90,
            "password_required": True,
            "password": ["<password>", "********"],
            "items": [{"name": "password", "value": ["<password>"]}],
        },
    )

    # Deeply nested secret-bearing map key under a secret-named field never echoes in error.
    deep: Any = {"leaf": "<password>"}
    for _ in range(18):
        deep = {"child": deep}
    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        check_free_text_fields(
            surface_label="Memory entry",
            fields={"body": "Clean memory text."},
            metadata={"password": {_GITHUB_TOKEN: deep}},
        )
    assert _GITHUB_TOKEN not in str(exc_info.value)
    assert _GITHUB_TOKEN not in exc_info.value.field


def test_free_text_refuses_snmp_metadata_json_credentials_and_command_line_secrets() -> None:
    """SNMP community metadata, JSON quoted credentials, and sshpass flags are refused."""
    canary = "CANARY_MEM_AUDIT_" + "123456"  # gitleaks:allow -- synthetic

    for bad_meta in (
        {"snmp": {"community": canary}},
        {"snmp_version": "2c", "community": canary},
    ):
        with pytest.raises(FreeTextSecretDetectedError):
            check_free_text_fields(
                surface_label="Memory entry",
                fields={"body": "Safe note."},
                metadata=bad_meta,
            )

    check_free_text_fields(
        surface_label="Memory entry",
        fields={"body": "Safe note."},
        metadata={"forum": {"community": "public-operators"}, "snmp": {"community": "<community>"}},
    )

    long_secret = "L" * 1024
    for bad_body in (
        f'{{"password": "{canary}"}}',
        f'{{"password": "{long_secret}"}}',
        f"sshpass -p {canary} ssh example.test",
    ):
        with pytest.raises(FreeTextSecretDetectedError):
            check_free_text_fields(
                surface_label="Memory entry",
                fields={"body": bad_body},
            )

    for safe_body in (
        '{"password": "<password>"}',
        "sshpass -p <password> ssh example.test",
    ):
        check_free_text_fields(
            surface_label="Memory entry",
            fields={"body": safe_body},
        )


async def test_broadcast_publish_sink_enforces_secret_check_directly(mem_bcast_db: None) -> None:
    bad_event = AgentAnnouncementEvent(
        tenant_id=_TENANT_A,
        principal_sub="agent-sub-1",
        activity=f"Direct publish with {_LABELLED_PASSWORD}",
        phase="start",
        ts=datetime.now(UTC),
        claim_id=uuid.uuid4(),
        owner_sub="agent-client-1",
        admission="agent_principal",
    )
    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        await publish_agent_announcement(bad_event)
    assert _PASSWORD_SECRET not in str(exc_info.value)
    assert await _announcements(_TENANT_A) == []


def test_structural_guard_memory_writes_enforce_secret_check() -> None:
    """Every index_document caller under memory/ must invoke check_free_text_fields."""
    mem_root = Path(meho_backplane.__file__).resolve().parent / "memory"
    index_callers: set[str] = set()
    checked_files: set[str] = set()
    for py_file in sorted(mem_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = (
                    fn.id
                    if isinstance(fn, ast.Name)
                    else (fn.attr if isinstance(fn, ast.Attribute) else "")
                )
                if name == "index_document":
                    index_callers.add(py_file.name)
                if name == "check_free_text_fields":
                    checked_files.add(py_file.name)
    assert index_callers == {"revisions.py", "service.py"}, (
        f"Unexpected memory index_document caller: {sorted(index_callers)}"
    )
    assert index_callers <= checked_files, (
        f"Memory writer missing check_free_text_fields: {sorted(index_callers - checked_files)}"
    )


@pytest.mark.parametrize(
    "text",
    [
        "password: abc123",
        "password: 'one two three four'",
        'api_key="short1"',
        "secret=s3cr",
    ],
)
def test_labelled_short_and_quoted_multiword_secrets_are_refused(text: str) -> None:
    """Explicit secret labels refuse short and quoted multi-word values."""
    with pytest.raises(FreeTextSecretDetectedError):
        check_free_text_fields(surface_label="Memory entry", fields={"body": text})


@pytest.mark.parametrize(
    "text",
    [
        "password: <password>",
        "password: ${DB_PASSWORD}",
        "password: [REDACTED:secret]",
        "password: ********",
        "password: none",
        "password: null",
    ],
)
def test_labelled_placeholders_and_non_secret_literals_stay_allowed(text: str) -> None:
    """Placeholders and non-secret literals under secret labels remain allowed."""
    check_free_text_fields(surface_label="Memory entry", fields={"body": text})


@pytest.mark.parametrize(
    ("metadata", "should_refuse"),
    [
        ({"items": [{"key": "password", "value": "canary12345678"}]}, True),
        ({"items": [{"key": "pin", "value": 9876}]}, True),
        ({"items": [{"key": "api_key", "value": ["nested-secret-val"]}]}, True),
        ({"items": [{"key": "password", "value": "<password>"}]}, False),
        ({"items": [{"name": "password", "value": "canary12345678"}]}, True),
        ({"items": [{"name": "password", "value": "[REDACTED]"}]}, False),
    ],
)
def test_metadata_key_value_and_name_value_pairs_checked(
    metadata: dict[str, Any], should_refuse: bool
) -> None:
    """Both key/value and name/value metadata pairs enforce the same secret rule."""
    if should_refuse:
        with pytest.raises(FreeTextSecretDetectedError):
            check_free_text_fields(
                surface_label="Memory entry", fields={"body": "Safe note"}, metadata=metadata
            )
    else:
        check_free_text_fields(
            surface_label="Memory entry", fields={"body": "Safe note"}, metadata=metadata
        )


@pytest.mark.parametrize("retired", ["false", "true"])
async def test_console_memory_promote_secret_refusal_writes_audit_row(
    mem_bcast_db: None,
    monkeypatch: pytest.MonkeyPatch,
    retired: str,
) -> None:
    """Console promote of a legacy secret-bearing note refuses with 422 and 1 refusal audit row."""
    from fastapi import HTTPException
    from sqlalchemy import update
    from starlette.requests import Request as StarletteRequest

    from meho_backplane.db.models import Document
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.ui.auth.middleware import UISessionContext
    from meho_backplane.ui.routes.memory.promote import promote_entry

    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", retired)
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    get_settings.cache_clear()

    op = _make_operator(tenant_id=_TENANT_A, sub="promote-admin", role=TenantRole.TENANT_ADMIN)
    # Create a real user-scope note, then inject a legacy secret body directly in DB.
    with TestClient(_build_api_app(op)) as client:
        ok = client.post(
            "/api/v1/memory",
            json={
                "scope": "user",
                "slug": "legacy-secret-note",
                "body": "Clean before legacy injection.",
            },
        )
        assert ok.status_code == 201, ok.text
    async with get_sessionmaker()() as s:
        await s.execute(
            update(Document)
            .where(Document.tenant_id == _TENANT_A, Document.source == "memory")
            .values(body=f"Stored before scanner: {_LABELLED_PASSWORD}")
        )
        await s.commit()

    session_ctx = UISessionContext(
        session_id=uuid.uuid4(),
        operator_sub=op.sub,
        tenant_id=_TENANT_A,
    )
    req = StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "path": "/ui/memory/user/legacy-secret-note/promote",
            "headers": [],
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        await promote_entry(
            req,
            session_ctx,
            op,
            source_scope=MemoryScope.USER,
            source_slug="legacy-secret-note",
            target_scope=MemoryScope.USER_TENANT,
            target_name=None,
        )
    assert exc_info.value.status_code == 422
    assert _PASSWORD_SECRET not in str(exc_info.value.detail)

    # Target user-tenant note must NOT have been written.
    async with get_sessionmaker()() as s:
        promoted = (
            (
                await s.execute(
                    select(Document).where(
                        Document.tenant_id == _TENANT_A,
                        Document.source == "memory",
                        Document.kind == "memory-user-tenant",
                    )
                )
            )
            .scalars()
            .first()
        )
    assert promoted is None

    # Exactly one synchronous refusal audit row committed, with no secret value.
    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:memory"]
    assert len(refusals) == 1
    assert _PASSWORD_SECRET not in str(refusals[0].payload)


@pytest.mark.parametrize(
    "json_text",
    [
        '{"password":["canary12345678"]}',
        '{"name":"password","value":"canary12345678"}',
        'Note with {"key":"password","value":"canary12345678"} inside.',
    ],
)
async def test_embedded_json_secrets_refused_in_memory_and_broadcast_rest_and_mcp(
    mem_bcast_db: None,
    json_text: str,
) -> None:
    """Embedded JSON secret containers and name/value pairs are refused on REST and MCP."""
    op = _make_operator(tenant_id=_TENANT_A, sub="json-secret-op")
    admission = _agent_admission(op)
    session_id = str(issue_session_id(op))

    with (
        patch(
            "meho_backplane.api.v1.broadcast.resolve_agent_admission",
            new=AsyncMock(return_value=admission),
        ),
        patch(
            "meho_backplane.api.v1.broadcast.enforce_announce_rate_limit",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "meho_backplane.mcp.tools.broadcast.resolve_agent_admission",
            new=AsyncMock(return_value=admission),
        ),
        patch(
            "meho_backplane.mcp.tools.broadcast.enforce_announce_rate_limit",
            new=AsyncMock(return_value=None),
        ),
        TestClient(_build_api_app(op)) as client,
    ):
        mem_resp = client.post(
            "/api/v1/memory",
            json={"scope": "user", "slug": "json-secret-note", "body": json_text},
        )
        assert mem_resp.status_code == 422
        assert "refused" in str(mem_resp.json()["detail"]).lower()
        assert "canary12345678" not in mem_resp.text

        mcp_mem = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "add_to_memory",
                    "arguments": {
                        "scope": "user",
                        "slug": "json-secret-note-mcp",
                        "body": json_text,
                    },
                },
            },
            headers={"Mcp-Session-Id": session_id},
        )
        assert mcp_mem.status_code == 200
        assert mcp_mem.json().get("error", {}).get("code") == -32602
        assert "canary12345678" not in mcp_mem.text

        bcast_resp = client.post(
            "/api/v1/broadcast/announce",
            json={"activity": json_text, "phase": "start"},
        )
        assert bcast_resp.status_code == 422
        assert bcast_resp.json()["detail"]["code"] == "secret_detected"
        assert "canary12345678" not in bcast_resp.text

        mcp_bcast = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "meho_broadcast_announce",
                    "arguments": {"activity": json_text, "phase": "start"},
                },
            },
            headers={"Mcp-Session-Id": session_id},
        )
        assert mcp_bcast.status_code == 200
        assert mcp_bcast.json().get("error", {}).get("code") == -32602
        assert "canary12345678" not in mcp_bcast.text


async def test_broadcast_rest_audits_secret_refusal_from_hosted_inherited_work_ref(
    mem_bcast_db: None,
) -> None:
    """When a hosted run stamps a secret-bearing work_ref, REST returns 422 and commits audit."""
    op = _make_operator(tenant_id=_TENANT_A, sub="hosted-agent-1")
    hosted_secret = "hosted_ref_tok_5544332211"
    hosted_admission = AgentAdmission(
        source="hosted_run",
        principal_sub=op.sub,
        owner_sub="agent-client-1",
        actor_sub=op.sub,
        run_id=uuid.uuid4(),
        work_ref=f"ticket:password={hosted_secret}",
    )
    with (
        patch(
            "meho_backplane.api.v1.broadcast.resolve_agent_admission",
            new=AsyncMock(return_value=hosted_admission),
        ),
        patch(
            "meho_backplane.api.v1.broadcast.enforce_announce_rate_limit",
            new=AsyncMock(return_value=None),
        ),
        TestClient(_build_api_app(op)) as client,
    ):
        resp = client.post(
            "/api/v1/broadcast/announce",
            json={"activity": "Checking status cleanly.", "phase": "start"},
        )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "secret_detected"
    assert hosted_secret not in resp.text

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:broadcast"]
    assert len(refusals) == 1
    assert refusals[0].status_code == 422
    assert hosted_secret not in str(refusals[0].payload)


def test_embedded_json_scan_limit_fails_closed() -> None:
    """64 clean embedded JSON objects pass; unchecked objects beyond the cap fail closed."""
    from meho_backplane.redaction.free_text_secret_check import (
        FreeTextSecretDetectedError,
        check_free_text_fields,
    )

    clean_64 = "{} " * 64
    check_free_text_fields(
        surface_label="Memory note",
        fields={"body": clean_64},
    )

    overflow_with_secret = "{} " * 64 + '{"key":"password","value":"canary12345678"}'
    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        check_free_text_fields(
            surface_label="Memory note",
            fields={"body": overflow_with_secret},
        )
    assert "canary12345678" not in str(exc_info.value)

    # Embedded JSON whose string crosses the 4,096-char local decode window must still be refused
    # in both body and metadata.
    long_json_secret = json.dumps({"key": "password", "value": "canary9988" + "x" * 4_200})
    for label, fields, meta in (
        ("body", {"body": long_json_secret}, None),
        ("metadata", {"body": "clean"}, {"note": long_json_secret}),
    ):
        with pytest.raises(FreeTextSecretDetectedError) as long_exc:
            check_free_text_fields(surface_label="Memory note", fields=fields, metadata=meta)
        assert "canary9988" not in str(long_exc.value), label

    # Ordinary prose with >64 empty JSON blocks, markdown checklists, bracketed logs,
    # or Helm template braces must NOT be falsely refused.
    check_free_text_fields(
        surface_label="Broadcast announcement",
        fields={"activity": "{} " * 65},
    )
    check_free_text_fields(
        surface_label="Memory note",
        fields={"body": "\n".join(f"- [ ] Step {i}" for i in range(65))},
    )
    check_free_text_fields(
        surface_label="Memory note",
        fields={"body": "\n".join(f"[2026-12-20] line {i}: healthy" for i in range(300))},
    )
    check_free_text_fields(
        surface_label="Memory note",
        fields={"body": "\n".join(f"val_{i}: {{{{ .Values.item_{i} }}}}" for i in range(150))},
    )


async def test_memory_target_scoped_write_allows_secret_like_target_name(
    mem_bcast_db: None,
) -> None:
    """A target named 'vault-token' or 'db-secret' must not be falsely refused via source_id."""
    import structlog.testing

    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    op = _make_operator(tenant_id=_TENANT_A, sub="service-account-vault-token")
    svc = MemoryService()
    with structlog.testing.capture_logs():
        for target_name in ("vault-token", "db-secret", "k8s-api-key"):
            entry = await svc.remember(
                op,
                scope=MemoryScope.TARGET,
                target_name=target_name,
                body=f"Health check note for {target_name}.",
            )
            assert entry.target_name == target_name


def test_deeply_nested_json_brackets_fail_closed_without_recursion_error() -> None:
    """Pathological deeply nested '[' input fails closed as FreeTextSecretDetectedError."""
    from meho_backplane.redaction.free_text_secret_check import (
        FreeTextSecretDetectedError,
        check_free_text_fields,
    )

    deep_brackets = "[" * 5000 + "]" * 5000
    with pytest.raises(FreeTextSecretDetectedError) as exc_info:
        check_free_text_fields(surface_label="Memory note", fields={"body": deep_brackets})
    assert exc_info.value.secret_kind in {"json_scan_limit", "nesting_depth_exceeded"}


async def test_checks_persist_finding_audits_and_stores_scrubbed_evidence(
    mem_bcast_db: None,
) -> None:
    """Checks investigator findings with secret-shaped evidence audit and still persist scrubbed."""
    from meho_backplane.checks.findings import (
        NOISE_SLUG_PREFIX,
        ChecksFinding,
        investigator_operator,
        persist_finding,
    )
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    op = investigator_operator(_TENANT_A)
    svc = MemoryService()
    secret_tok = "hvs." + "A9b8C7d6" * 3  # gitleaks:allow -- synthetic token
    finding = ChecksFinding(
        verdict="actionable",
        re_escalate=False,
        summary="Vault audit reported an unexpected token mint.",
        evidence=[
            f"vault_audit token={secret_tok} ttl=600s",
            "host=vault-01.example.test",
        ],
        recommended_action="Verify with the on-call engineer.",
    )
    await persist_finding(svc, op, "vault-mint", finding, run_id=uuid.uuid4())

    stored = await svc.recall(op, MemoryScope.TENANT, f"{NOISE_SLUG_PREFIX}vault-mint")
    assert stored is not None
    assert secret_tok not in stored.body
    assert "[REDACTED:secret_detected]" in stored.body
    assert "host=vault-01.example.test" not in stored.body
    assert "Verify with the on-call engineer." in stored.body

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:memory"]
    assert len(refusals) == 1
    assert refusals[0].payload.get("op_id") == "checks.persist_finding"
    assert secret_tok not in str(refusals[0].payload)


async def test_checks_persist_finding_strips_multiline_pem_key_body_completely(
    mem_bcast_db: None,
) -> None:
    """Multi-line PEM keys (single field or split across evidence) leave zero body lines."""
    from meho_backplane.checks.findings import (
        NOISE_SLUG_PREFIX,
        ChecksFinding,
        investigator_operator,
        persist_finding,
    )
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    op = investigator_operator(_TENANT_A)
    svc = MemoryService()
    pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
    pem_end = "-----END " + "PRIVATE KEY-----"
    pem_body_1 = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCtestline1"
    pem_body_2 = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCtestline2"
    full_pem = f"{pem_begin}\n{pem_body_1}\n{pem_body_2}\n{pem_end}"

    finding_single = ChecksFinding(
        verdict="actionable",
        re_escalate=False,
        summary=f"Leaked key:\n{full_pem}",
        evidence=["clean-line"],
        recommended_action="Rotate the key.",
    )
    await persist_finding(svc, op, "pem-single", finding_single, run_id=uuid.uuid4())
    stored_single = await svc.recall(op, MemoryScope.TENANT, f"{NOISE_SLUG_PREFIX}pem-single")
    assert stored_single is not None
    assert pem_body_1 not in stored_single.body
    assert pem_body_2 not in stored_single.body
    assert "[REDACTED:secret_detected]" in stored_single.body

    finding_split = ChecksFinding(
        verdict="actionable",
        re_escalate=False,
        summary="Key split across evidence items.",
        evidence=[pem_begin, pem_body_1, pem_body_2, pem_end],
        recommended_action="Rotate the key.",
    )
    await persist_finding(svc, op, "pem-split", finding_split, run_id=uuid.uuid4())
    stored_split = await svc.recall(op, MemoryScope.TENANT, f"{NOISE_SLUG_PREFIX}pem-split")
    assert stored_split is not None
    assert pem_body_1 not in stored_split.body
    assert pem_body_2 not in stored_split.body
    assert "[REDACTED:secret_detected]" in stored_split.body


@pytest.mark.slow_runner_tolerant
def test_repeated_unclosed_json_prefix_and_braces_fail_closed_fast() -> None:
    """Pathological '{"a":' fails closed and bare '{' * 65536 scans in linear time."""
    import time

    from meho_backplane.redaction.free_text_secret_check import (
        FreeTextSecretDetectedError,
        check_free_text_fields,
    )
    from tests._time_limits import check_time_limit

    for payload in ('{"a":' * 13_000,):
        with pytest.raises(FreeTextSecretDetectedError) as exc_info:
            check_free_text_fields(surface_label="Memory entry", fields={"body": payload})
        assert exc_info.value.secret_kind == "json_scan_limit"

        with pytest.raises(FreeTextSecretDetectedError) as meta_exc:
            check_free_text_fields(
                surface_label="Memory entry",
                fields={"body": "clean"},
                metadata={"note": payload},
            )
        assert meta_exc.value.secret_kind == "json_scan_limit"

    start = time.monotonic()
    check_free_text_fields(surface_label="Memory entry", fields={"body": "{" * 65_536})
    elapsed_ms = (time.monotonic() - start) * 1000.0
    check_time_limit(elapsed_ms, 1000.0, "64 KiB repeated open braces scan")

    with pytest.raises(FreeTextSecretDetectedError) as oversize_meta:
        check_free_text_fields(
            surface_label="Memory entry",
            fields={"body": "clean"},
            metadata={"note": "x" * 65_537},
        )
    assert oversize_meta.value.secret_kind == "text_size_limit"


async def test_rest_memory_rejects_body_above_64k_cap(mem_bcast_db: None) -> None:
    """REST POST /api/v1/memory enforces the same 64 KiB cap on body and metadata."""
    import httpx

    app = _build_api_app(_make_operator(tenant_id=_TENANT_A, sub="alice"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/v1/memory",
            json={"scope": "user", "body": "x" * 65_537, "slug": "too-large"},
        )
        assert resp.status_code == 422
        meta_resp = await client.post(
            "/api/v1/memory",
            json={
                "scope": "user",
                "body": "clean",
                "slug": "too-large-meta",
                "metadata": {"note": "x" * 65_537},
            },
        )
        assert meta_resp.status_code == 422


async def test_mcp_memory_promote_refuses_legacy_secret_and_commits_audit_row(
    mem_bcast_db: None,
) -> None:
    """meho_memory_promote refuses a legacy secret-bearing note with an audit row."""
    from sqlalchemy import update

    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Document
    from meho_backplane.mcp.server import McpInvalidParamsError
    from meho_backplane.mcp.tools.memory_promote import _meho_memory_promote_handler
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    op = _make_operator(tenant_id=_TENANT_A, sub="promote-admin", role=TenantRole.TENANT_ADMIN)
    svc = MemoryService()
    created = await svc.remember(
        op, MemoryScope.USER, "Clean initial note.", slug="legacy-secret-note"
    )
    legacy_secret = "legacy_pw_99887766"  # gitleaks:allow -- synthetic
    async with get_sessionmaker()() as db:
        await db.execute(
            update(Document)
            .where(Document.id == created.id)
            .values(body=f"password={legacy_secret}")
        )
        await db.commit()

    with pytest.raises(McpInvalidParamsError) as exc_info:
        await _meho_memory_promote_handler(
            op,
            {
                "source_scope": "user",
                "slug": "legacy-secret-note",
                "to": "user-tenant",
            },
        )
    assert exc_info.value.data is not None
    assert exc_info.value.data["reason"] == "secret_detected"
    assert legacy_secret not in str(exc_info.value)

    rows = await _audit_rows()
    refusals = [r for r in rows if r.policy_rule == "secret_check:memory"]
    assert len(refusals) == 1
    assert refusals[0].payload.get("op_id") == "meho_memory_promote"
    assert legacy_secret not in str(refusals[0].payload)


@pytest.mark.parametrize(
    "sample",
    [
        "password: `abc12`",
        "password: `one two three four`",
        "pin=`1234`",
    ],
)
async def test_backtick_wrapped_secrets_are_refused_across_surfaces(
    mem_bcast_db: None,
    sample: str,
) -> None:
    """Backtick-quoted labelled secrets are refused in body, metadata, and broadcast."""
    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService
    from meho_backplane.redaction.free_text_secret_check import FreeTextSecretDetectedError

    op = _make_operator(tenant_id=_TENANT_A, sub="backtick-op", role=TenantRole.OPERATOR)
    svc = MemoryService()

    with pytest.raises(FreeTextSecretDetectedError):
        await svc.remember(op, MemoryScope.USER, sample, slug="bt-body")
    with pytest.raises(FreeTextSecretDetectedError):
        await svc.remember(
            op,
            MemoryScope.USER,
            "Clean body.",
            slug="bt-meta",
            metadata={"note": sample},
        )
    with pytest.raises(FreeTextSecretDetectedError):
        check_announcement_for_secrets(
            activity=sample,
            target=None,
            targets=[],
            scope=None,
            work_ref=None,
        )


async def test_backtick_wrapped_placeholders_still_allowed(mem_bcast_db: None) -> None:
    """Backtick-quoted placeholders such as `<password>` remain allowed."""
    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    op = _make_operator(tenant_id=_TENANT_A, sub="backtick-ok-op", role=TenantRole.OPERATOR)
    svc = MemoryService()
    created = await svc.remember(
        op,
        MemoryScope.USER,
        "Configure password: `<password>` and pin=`[REDACTED]`.",
        slug="bt-placeholder",
    )
    assert created.slug == "bt-placeholder"
    check_announcement_for_secrets(
        activity="Rotate password: `<password>`",
        target=None,
        targets=[],
        scope=None,
        work_ref=None,
    )


async def test_persist_finding_returns_scrubbed_finding_for_email_notification(
    mem_bcast_db: None,
) -> None:
    """When a finding contains a secret, both stored memory and rendered email exclude it."""
    import uuid as _uuid

    from meho_backplane.checks.findings import (
        ChecksFinding,
        finding_notice,
        investigator_operator,
        persist_finding,
    )
    from meho_backplane.checks.notify import _finding_body
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService

    canary = "TopSecretFindingPw9988!"
    raw_finding = ChecksFinding(
        verdict="actionable",
        re_escalate=True,
        summary=f"Auth failure with password={canary}",
        evidence=[f"header token={canary}"],
        recommended_action=f"Rotate secret={canary}",
    )
    svc = MemoryService()
    op = investigator_operator(_TENANT_A)
    run_id = _uuid.uuid4()
    sanitized = await persist_finding(svc, op, "grp-secret-check", raw_finding, run_id=run_id)

    stored = await svc.recall(op, MemoryScope.TENANT, "checks-noise-grp-secret-check")
    assert stored is not None
    assert canary not in stored.body

    notice = finding_notice(
        sanitized,
        dashboard_id=_uuid.uuid4(),
        dashboard_name="Prod Alerts",
        recipient="ops@example.test",
        run_id=run_id,
    )
    rendered_mail = _finding_body(notice)
    assert canary not in rendered_mail
    assert "[REDACTED:secret_detected]" in rendered_mail


@pytest.mark.parametrize(
    "sample",
    [
        "Note: password=abc12",
        "Result: pin=1234",
        '{"key":"password","value":"canary12345678","value":null}',
    ],
)
async def test_overlapping_labels_and_duplicate_json_keys_refused_across_surfaces(
    mem_bcast_db: None,
    sample: str,
) -> None:
    """Prefixed labels and duplicate JSON object keys cannot hide secrets across surfaces."""
    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService
    from meho_backplane.redaction.free_text_secret_check import FreeTextSecretDetectedError

    op = _make_operator(tenant_id=_TENANT_A, sub="overlap-op", role=TenantRole.OPERATOR)
    svc = MemoryService()

    with pytest.raises(FreeTextSecretDetectedError) as e_body:
        await svc.remember(op, MemoryScope.USER, sample, slug="ov-body")
    assert "abc12" not in str(e_body.value)
    assert "canary12345678" not in str(e_body.value)

    with pytest.raises(FreeTextSecretDetectedError) as e_meta:
        await svc.remember(
            op, MemoryScope.USER, "Clean body.", slug="ov-meta", metadata={"note": sample}
        )
    assert "abc12" not in str(e_meta.value)
    assert "canary12345678" not in str(e_meta.value)

    with pytest.raises(FreeTextSecretDetectedError) as e_bcast:
        check_announcement_for_secrets(
            activity=sample,
            target=None,
            targets=[],
            scope=None,
            work_ref=None,
        )
    assert "abc12" not in str(e_bcast.value)
    assert "canary12345678" not in str(e_bcast.value)


@pytest.mark.parametrize("sample", ["password:\n  abc12", "pin:\n  1234"])
async def test_multiline_labelled_short_secrets_refused(
    mem_bcast_db: None,
    sample: str,
) -> None:
    """Short passwords/PINs placed after a line break are refused in memory and broadcast."""
    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService
    from meho_backplane.redaction.free_text_secret_check import FreeTextSecretDetectedError

    op = _make_operator(tenant_id=_TENANT_A, sub="multiline-op", role=TenantRole.OPERATOR)
    svc = MemoryService()
    with pytest.raises(FreeTextSecretDetectedError):
        await svc.remember(op, MemoryScope.USER, sample, slug="ml-body")
    with pytest.raises(FreeTextSecretDetectedError):
        check_announcement_for_secrets(
            activity=sample, target=None, targets=[], scope=None, work_ref=None
        )


@pytest.mark.parametrize(
    "pair_obj",
    [
        {"snmp": {"key": "community", "value": "canary-community"}},
        {"snmp": {"name": "community", "value": "canary-community"}},
        {"snmp_version": "2c", "key": "community", "value": "canary-community"},
        {"snmp_version": "2c", "name": "community", "value": "canary-community"},
    ],
)
async def test_snmp_key_and_name_value_pairs_refused_in_metadata_and_json(
    mem_bcast_db: None,
    pair_obj: dict[str, Any],
) -> None:
    """SNMP community values in {key,value} and {name,value} pairs are refused."""
    import json as _json

    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService
    from meho_backplane.redaction.free_text_secret_check import FreeTextSecretDetectedError

    op = _make_operator(tenant_id=_TENANT_A, sub="snmp-pair-op", role=TenantRole.OPERATOR)
    svc = MemoryService()
    with pytest.raises(FreeTextSecretDetectedError) as e_meta:
        await svc.remember(op, MemoryScope.USER, "Clean.", slug="snmp-m", metadata=pair_obj)
    assert "canary-community" not in str(e_meta.value)
    with pytest.raises(FreeTextSecretDetectedError) as e_body:
        await svc.remember(op, MemoryScope.USER, _json.dumps(pair_obj), slug="snmp-b")
    assert "canary-community" not in str(e_body.value)
    with pytest.raises(FreeTextSecretDetectedError) as e_bcast:
        check_announcement_for_secrets(
            activity=_json.dumps(pair_obj),
            target=None,
            targets=[],
            scope=None,
            work_ref=None,
        )
    assert "canary-community" not in str(e_bcast.value)


@pytest.mark.parametrize(
    ("harmless_name", "secret_val"),
    [
        ("setting", "auditcanary123"),
        (None, "auditcanary123"),
        (42, "auditcanary123"),
        ("password_length", 123456),
    ],
)
async def test_key_value_secret_pair_with_harmless_name_still_refused(
    mem_bcast_db: None,
    harmless_name: object,
    secret_val: object,
) -> None:
    """A harmless or numeric-exempt 'name' field alongside {key,value} never bypasses key check."""
    import json as _json

    from meho_backplane.broadcast.agent_events import check_announcement_for_secrets
    from meho_backplane.memory.schemas import MemoryScope
    from meho_backplane.memory.service import MemoryService
    from meho_backplane.redaction.free_text_secret_check import FreeTextSecretDetectedError

    canary = str(secret_val)
    payload: dict[str, Any] = {"name": harmless_name, "key": "password", "value": secret_val}
    encoded = _json.dumps(payload)

    op = _make_operator(tenant_id=_TENANT_A, sub="name-key-pair-op", role=TenantRole.OPERATOR)
    svc = MemoryService()

    with pytest.raises(FreeTextSecretDetectedError) as e_meta:
        await svc.remember(op, MemoryScope.USER, "Clean.", slug="nk-meta", metadata=payload)
    assert canary not in str(e_meta.value)

    with pytest.raises(FreeTextSecretDetectedError) as e_body:
        await svc.remember(op, MemoryScope.USER, encoded, slug="nk-body")
    assert canary not in str(e_body.value)

    with pytest.raises(FreeTextSecretDetectedError) as e_bcast:
        check_announcement_for_secrets(
            activity=encoded,
            target=None,
            targets=[],
            scope=None,
            work_ref=None,
        )
    assert canary not in str(e_bcast.value)
