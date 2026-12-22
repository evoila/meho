# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for run_now_check parity, log safety, cancel shielding, and script_ref redaction."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog.testing
from sqlalchemy import select

import meho_backplane.operations.run_now_check as rnc
import meho_backplane.ui.routes.vault.scope_refusal as scope_refusal_mod
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.linux.script_preview import redact_script_ref, script_preview_fields
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditLog,
    EndpointDescriptor,
    PermissionVerdict,
    Target,
    Tenant,
)
from meho_backplane.operations._preview import card_with_params_echo_hidden
from meho_backplane.operations.platform_admin_card import card_for_reader
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import caller_view
from meho_backplane.targets.resolver import (
    AmbiguousTargetError,
    TargetNotFoundError,
    resolve_target,
)

_TENANT = uuid.UUID("00000000-0000-4000-8000-000000002305")


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator() -> Operator:
    return Operator(
        sub="op-hardening",
        raw_jwt="",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
    )


def _descriptor(
    *,
    op_id: str = "demo.ping",
    safety_level: str = "safe",
    source_kind: str = "typed",
    product: str = "demo",
    version: str = "1.0",
    impl_id: str = "demo-rest",
) -> EndpointDescriptor:
    now = datetime.now(UTC)
    return EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
        source_kind=source_kind,
        method="GET",
        path="/ping",
        handler_ref=None,
        summary="ping",
        description="ping",
        tags=[],
        parameter_schema={"type": "object"},
        safety_level=safety_level,
        requires_approval=False,
        is_enabled=True,
        created_at=now,
        updated_at=now,
    )


# ---------------------------------------------------------------------------
# run_now_check: destructive delete-grant -> needs_preview, after-gate & receipt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_now_returns_needs_preview_for_destructive_auto_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desc = _descriptor(safety_level="destructive")
    monkeypatch.setattr(rnc, "_resolve_descriptor", AsyncMock(return_value=(desc, "demo-rest-1.0")))
    monkeypatch.setattr(rnc, "_params_error", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        rnc,
        "governance_and_gate",
        AsyncMock(return_value=({"policy_verdict": PermissionVerdict.AUTO_EXECUTE.value}, None)),
    )
    monkeypatch.setattr(rnc, "refusal_after_gate", AsyncMock(return_value=None))

    ans = await rnc.run_now(
        _operator(), product="demo", version="1.0", impl_id="demo-rest", op_id="demo.ping"
    )
    assert ans.can_run is False
    assert ans.code == rnc.NEEDS_PREVIEW


@pytest.mark.asyncio
async def test_run_now_returns_cannot_run_when_refusal_after_gate_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desc = _descriptor(op_id="GET:/ping", safety_level="safe", source_kind="ingested")
    monkeypatch.setattr(rnc, "_resolve_descriptor", AsyncMock(return_value=(desc, "demo-rest-1.0")))
    monkeypatch.setattr(rnc, "_params_error", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        rnc,
        "governance_and_gate",
        AsyncMock(return_value=({"policy_verdict": PermissionVerdict.AUTO_EXECUTE.value}, None)),
    )
    monkeypatch.setattr(
        rnc, "refusal_after_gate", AsyncMock(return_value="ingested_ops_not_accepted")
    )

    ans = await rnc.run_now(
        _operator(), product="demo", version="1.0", impl_id="demo-rest", op_id="GET:/ping"
    )
    assert ans.can_run is False
    assert ans.code == rnc.CANNOT_RUN


@pytest.mark.asyncio
async def test_run_now_returns_cannot_run_when_receipt_exceeds_wire_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desc = _descriptor(op_id="demo.ping", safety_level="safe")
    monkeypatch.setattr(rnc, "_resolve_descriptor", AsyncMock(return_value=(desc, "demo-rest-1.0")))
    monkeypatch.setattr(rnc, "_params_error", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        rnc, "refuse_undeliverable_receipt", lambda *_a, **_kw: SimpleNamespace(error="too_large")
    )

    ans = await rnc.run_now(
        _operator(), product="demo", version="1.0", impl_id="demo-rest", op_id="demo.ping"
    )
    assert ans.can_run is False
    assert ans.code == rnc.CANNOT_RUN


# ---------------------------------------------------------------------------
# targets/resolver: miss & ambiguous logs hold no typed query text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_target_resolver_miss_and_ambiguous_logs_omit_raw_query() -> None:
    secret_query = "demo-password-secret-47"
    async with get_sessionmaker()() as session, session.begin():
        if (
            await session.execute(select(Tenant).where(Tenant.id == _TENANT))
        ).scalar_one_or_none() is None:
            session.add(Tenant(id=_TENANT, slug="tenant-2305", name="tenant-2305"))
            await session.flush()
        session.add_all(
            [
                Target(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    name="srv-1",
                    product="linux",
                    host="srv-1.example.test",
                    aliases=[secret_query],
                ),
                Target(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    name="srv-2",
                    product="linux",
                    host="srv-2.example.test",
                    aliases=[secret_query],
                ),
            ]
        )

    with (
        structlog.testing.capture_logs() as logs,
        caller_view(_operator()),
    ):
        async with get_sessionmaker()() as session:
            with pytest.raises(TargetNotFoundError):
                await resolve_target(session, _TENANT, "pasted-secret-miss-99")
            with pytest.raises(AmbiguousTargetError):
                await resolve_target(session, _TENANT, secret_query)

    for entry in logs:
        assert "query" not in entry
        for val in entry.values():
            assert "pasted-secret-miss-99" not in str(val)
            assert secret_query not in str(val)


# ---------------------------------------------------------------------------
# ui/routes/vault/scope_refusal: no exception text in log + cancel shield
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_scope_refusal_lookup_failure_logs_only_exception_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_db_pw = "postgres-secret-pw-8821"

    async def _boom(**_kw: Any) -> Any:
        raise RuntimeError(f"postgresql://meho:{secret_db_pw}@db.internal/meho")

    monkeypatch.setattr(scope_refusal_mod, "lookup_descriptor", _boom)

    with structlog.testing.capture_logs() as logs:
        audit_id = await scope_refusal_mod.record_scope_refusal(
            _operator(), "vault", "vault.kv.put", {"error_code": "vault_tenant_scope"}
        )

    assert audit_id is None
    fail_log = next(e for e in logs if e["event"] == "ui_vault_write_scope_refused_lookup_failed")
    assert fail_log["error_class"] == "RuntimeError"
    assert fail_log["op_id"] == "vault.kv.put"
    assert all(secret_db_pw not in str(v) for entry in logs for v in entry.values())


@pytest.mark.asyncio
async def test_vault_scope_refusal_finishes_audit_and_log_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup_started = asyncio.Event()
    allow_lookup_finish = asyncio.Event()
    desc = _descriptor(
        op_id="vault.kv.put",
        safety_level="dangerous",
        product="vault",
        version="",
        impl_id="",
    )

    async def _slow_lookup(**_kw: Any) -> EndpointDescriptor:
        lookup_started.set()
        await allow_lookup_finish.wait()
        return desc

    monkeypatch.setattr(scope_refusal_mod, "lookup_descriptor", _slow_lookup)

    async with get_sessionmaker()() as session, session.begin():
        if (
            await session.execute(select(Tenant).where(Tenant.id == _TENANT))
        ).scalar_one_or_none() is None:
            session.add(Tenant(id=_TENANT, slug="tenant-2305", name="tenant-2305"))

    with structlog.testing.capture_logs() as logs:
        task = asyncio.create_task(
            scope_refusal_mod.record_scope_refusal(
                _operator(), "vault", "vault.kv.put", {"error_code": "vault_tenant_scope"}
            )
        )
        await lookup_started.wait()
        task.cancel()
        await asyncio.sleep(0.05)
        allow_lookup_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert any(e["event"] == "ui_vault_write_scope_refused" for e in logs)
    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.tenant_id == _TENANT,
                        AuditLog.operator_sub == "op-hardening",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) >= 1
    assert any(r.payload.get("result_status") == "denied" for r in rows)


# ---------------------------------------------------------------------------
# script_preview: script_ref redacted on write and on read of old previews
# ---------------------------------------------------------------------------


def test_script_ref_redacts_userinfo_and_secret_query_on_write_and_read() -> None:
    secret_user_pw = "basic-pass-47"
    secret_token = "demo-token-47"
    raw_ref = f"https://alice:{secret_user_pw}@files.example/check.sh?token={secret_token}&v=1"

    fields = script_preview_fields({"script": "echo ok\n", "script_ref": raw_ref})
    assert secret_user_pw not in fields["script_ref"]
    assert secret_token not in fields["script_ref"]
    assert "files.example/check.sh" in fields["script_ref"]

    # Old stored preview (written before write-time redaction) is redacted on read,
    # including copies inside params_echo and preview.params_echo.
    old_effect = {
        "op_id": "linux.script.run",
        "params_echo": {"script_ref": raw_ref},
        "preview": {
            "script": "echo ok\n",
            "script_ref": raw_ref,
            "params_echo": {"script_ref": raw_ref},
        },
    }
    shown_echo = card_with_params_echo_hidden(old_effect)
    for loc in (
        shown_echo["params_echo"]["script_ref"],
        shown_echo["preview"]["script_ref"],
        shown_echo["preview"]["params_echo"]["script_ref"],
    ):
        assert secret_user_pw not in loc
        assert secret_token not in loc

    shown_card = card_for_reader("linux.script.run", old_effect, reader=_operator(), whole=True)
    assert secret_user_pw not in shown_card["preview"]["script_ref"]
    assert secret_token not in shown_card["preview"]["script_ref"]
    assert secret_user_pw not in shown_card["params_echo"]["script_ref"]
    assert secret_token not in shown_card["params_echo"]["script_ref"]

    assert redact_script_ref("app-repo@abc123:check.sh") == "app-repo@abc123:check.sh"
