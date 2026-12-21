# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for human-only secret.handoff.export and blocking raw generic credential_mint."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.agent.invoke import current_agent_run_id_var
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.secret.handoff_ops import register_secret_handoff_operations
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditLog,
    EndpointDescriptor,
)
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.approved_reveal import (
    RevealFetchRefusedError,
    run_once_for_requester,
)
from meho_backplane.operations.deny_reasons import (
    AGENT_HANDOFF_REFUSED,
    INGESTED_CREDENTIAL_MINT_REFUSED,
)
from meho_backplane.operations.ingest.safety_floors import _FLOORS
from meho_backplane.settings import get_settings
from tests._agent_grants import give_read_everything
from tests._stored_op_class_harness import (
    GET_CLIENTS,
    MADE_UP_VALUE,
    Clients,
    call,
    ingest,
)
from tests._stored_op_class_harness import (
    operator as harness_operator,
)

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000b12a")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b12b")
_CANARY_TOKEN = "hvs.CAESIFakeHandoffSecretCanary998877665544332211"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    Clients.calls = []
    Clients.answer = [{"name": "client-1", "value": _CANARY_TOKEN}]
    yield
    _FLOORS.clear()
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


def _op(
    tenant_id: uuid.UUID,
    *,
    sub: str,
    kind: PrincipalKind = PrincipalKind.USER,
    role: TenantRole = TenantRole.OPERATOR,
) -> Operator:
    return Operator(
        sub=sub,
        name=sub,
        email=None,
        raw_jwt="<test-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=kind,
    )


_FAKE_HANDOFF_CALLS: list[dict[str, Any]] = []


async def _fake_handoff_export(
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    _FAKE_HANDOFF_CALLS.append({"sub": operator.sub, "params": dict(params)})
    return {"handoff_token": _CANARY_TOKEN, "handoff_ttl_seconds": 3600}


async def _register_fake_handoff() -> None:
    _FAKE_HANDOFF_CALLS.clear()
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="secret",
                version="1.x",
                impl_id="secret-broker",
                op_id="secret.handoff.export",
                description="Export a secret handoff token",
                parameter_schema={
                    "type": "object",
                    "properties": {"from": {"type": "string"}},
                    "required": ["from"],
                    "additionalProperties": False,
                },
                response_schema={"type": "object"},
                safety_level="dangerous",
                requires_approval=True,
                source_kind="typed",
                handler_ref=f"{_fake_handoff_export.__module__}.{_fake_handoff_export.__qualname__}",
                is_enabled=True,
            )
        )
        await session.commit()
    # Ensure caller-only registration is loaded for secret.handoff.export.
    assert register_secret_handoff_operations is not None


@pytest.mark.asyncio
async def test_agent_token_and_hosted_run_cannot_call_secret_handoff_export() -> None:
    """Agents (token and hosted run) are denied before parking or running secret.handoff.export."""
    await _register_fake_handoff()
    await give_read_everything(_TENANT_A, "agent-sub-a", "agent-sub-b")
    await give_read_everything(_TENANT_B, "agent-sub-b")

    # 1. Agent token caller in Tenant A
    res_agent = await dispatch(
        operator=_op(_TENANT_A, sub="agent-sub-a", kind=PrincipalKind.AGENT),
        connector_id="secret-broker-1.x",
        op_id="secret.handoff.export",
        target=None,
        params={"from": "vault:tenants/a/db#password"},
    )
    assert res_agent.status == "denied", (res_agent.status, res_agent.error)
    assert res_agent.extras.get("reason_code") == AGENT_HANDOFF_REFUSED
    assert _CANARY_TOKEN not in json.dumps(res_agent.model_dump(mode="json"))
    assert _FAKE_HANDOFF_CALLS == []

    # 2. Hosted agent run (human token inside active agent run context)
    tok = current_agent_run_id_var.set(uuid.uuid4())
    try:
        res_hosted = await dispatch(
            operator=_op(_TENANT_A, sub="human-in-run", kind=PrincipalKind.USER),
            connector_id="secret-broker-1.x",
            op_id="secret.handoff.export",
            target=None,
            params={"from": "vault:tenants/a/db#password"},
        )
    finally:
        current_agent_run_id_var.reset(tok)
    assert res_hosted.status == "denied", (res_hosted.status, res_hosted.error)
    assert res_hosted.extras.get("reason_code") == AGENT_HANDOFF_REFUSED
    assert _FAKE_HANDOFF_CALLS == []

    # 3. 2nd-tenant agent isolation: Tenant B also denied with isolated audit rows
    res_b = await dispatch(
        operator=_op(_TENANT_B, sub="agent-sub-b", kind=PrincipalKind.AGENT),
        connector_id="secret-broker-1.x",
        op_id="secret.handoff.export",
        target=None,
        params={"from": "vault:tenants/b/db#password"},
    )
    assert res_b.status == "denied"
    assert res_b.extras.get("reason_code") == AGENT_HANDOFF_REFUSED

    async with get_sessionmaker()() as session:
        reqs = (await session.execute(select(ApprovalRequest))).scalars().all()
        assert reqs == []
        audits_a = (
            (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_A)))
            .scalars()
            .all()
        )
        audits_b = (
            (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_B)))
            .scalars()
            .all()
        )
    assert len(audits_a) == 2
    assert len(audits_b) == 1
    assert all(r.operator_sub != "agent-sub-b" for r in audits_a)
    assert _CANARY_TOKEN not in json.dumps([r.payload for r in audits_a + audits_b], default=str)


@pytest.mark.asyncio
async def test_preexisting_approved_handoff_request_refuses_agent_replay() -> None:
    """Even a pre-existing approved secret.handoff.export request refuses agent replay."""
    await _register_fake_handoff()
    req_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        session.add(
            ApprovalRequest(
                id=req_id,
                tenant_id=_TENANT_A,
                principal_sub="agent-sub-legacy",
                principal_name="legacy-agent",
                principal_kind=PrincipalKind.AGENT.value,
                connector_id="secret-broker-1.x",
                op_id="secret.handoff.export",
                target_id=None,
                params_hash="0" * 64,
                proposed_effect={"action": "secret.handoff.export"},
                status=ApprovalRequestStatus.APPROVED,
                created_at=now - timedelta(minutes=2),
                expires_at=now + timedelta(minutes=10),
                decided_at=now - timedelta(minutes=1),
                reviewed_by="human-admin",
            )
        )
        await session.commit()

    agent_op = _op(_TENANT_A, sub="agent-sub-legacy", kind=PrincipalKind.AGENT)
    with pytest.raises(RevealFetchRefusedError) as exc_info:
        await run_once_for_requester(
            agent_op,
            req_id,
            way="call",
            call=("secret-broker-1.x", "secret.handoff.export"),
        )
    assert exc_info.value.code == AGENT_HANDOFF_REFUSED
    assert _FAKE_HANDOFF_CALLS == []

    # Same refusal for a hosted agent run
    tok = current_agent_run_id_var.set(uuid.uuid4())
    try:
        hosted_op = _op(_TENANT_A, sub="agent-sub-legacy", kind=PrincipalKind.USER)
        with pytest.raises(RevealFetchRefusedError) as hosted_exc:
            await run_once_for_requester(
                hosted_op,
                req_id,
                way="call",
                call=("secret-broker-1.x", "secret.handoff.export"),
            )
        assert hosted_exc.value.code == AGENT_HANDOFF_REFUSED
    finally:
        current_agent_run_id_var.reset(tok)
    # Same refusal for a service account (PrincipalKind.SERVICE) at dispatch and replay
    svc_op = _op(_TENANT_A, sub="svc-account-1", kind=PrincipalKind.SERVICE)
    svc_dispatch = await dispatch(
        operator=svc_op,
        connector_id="secret-broker-1.x",
        op_id="secret.handoff.export",
        target=None,
        params={"from": "vault:tenants/a/db#password"},
    )
    assert svc_dispatch.status == "denied", (svc_dispatch.status, svc_dispatch.error)
    assert svc_dispatch.extras.get("reason_code") == AGENT_HANDOFF_REFUSED

    svc_req_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            ApprovalRequest(
                id=svc_req_id,
                tenant_id=_TENANT_A,
                principal_sub="svc-account-1",
                principal_name="svc-account",
                principal_kind=PrincipalKind.SERVICE.value,
                connector_id="secret-broker-1.x",
                op_id="secret.handoff.export",
                target_id=None,
                params_hash="0" * 64,
                proposed_effect={"action": "secret.handoff.export"},
                status=ApprovalRequestStatus.APPROVED,
                created_at=now - timedelta(minutes=2),
                expires_at=now + timedelta(minutes=10),
                decided_at=now - timedelta(minutes=1),
                reviewed_by="human-admin",
            )
        )
        await session.commit()
    with pytest.raises(RevealFetchRefusedError) as svc_exc:
        await run_once_for_requester(
            svc_op,
            svc_req_id,
            way="call",
            call=("secret-broker-1.x", "secret.handoff.export"),
        )
    assert svc_exc.value.code == AGENT_HANDOFF_REFUSED
    assert _FAKE_HANDOFF_CALLS == []


@pytest.mark.asyncio
async def test_human_can_still_request_secret_handoff_export() -> None:
    """Human callers outside a hosted agent run can still park secret.handoff.export."""
    await _register_fake_handoff()
    res = await dispatch(
        operator=_op(_TENANT_A, sub="human-op", kind=PrincipalKind.USER),
        connector_id="secret-broker-1.x",
        op_id="secret.handoff.export",
        target=None,
        params={"from": "vault:tenants/a/db#password"},
    )
    assert res.status == "awaiting_approval", (res.status, res.error)
    assert _FAKE_HANDOFF_CALLS == []


async def _fake_typed_mint(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"stored_at": "vault:tenants/a/minted"}


@pytest.mark.asyncio
async def test_typed_credential_mint_is_not_blocked_by_ingested_guard() -> None:
    """Typed credential_mint ops with Vault-storing handlers are not blocked as ingested."""
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="typedmint",
                version="1.x",
                impl_id="typedmint",
                op_id="typedmint.token.create",
                description="Typed credential mint storing result in Vault",
                parameter_schema={"type": "object", "properties": {}, "additionalProperties": True},
                response_schema={"type": "object"},
                safety_level="dangerous",
                requires_approval=True,
                source_kind="typed",
                op_class="credential_mint",
                handler_ref=f"{__name__}._fake_typed_mint",
                is_enabled=True,
            )
        )
        await session.commit()
    res = await dispatch(
        operator=_op(_TENANT_A, sub="human-op", kind=PrincipalKind.USER),
        connector_id="typedmint-1.x",
        op_id="typedmint.token.create",
        target=None,
        params={},
    )
    assert res.status == "awaiting_approval", (res.status, res.error)
    assert res.extras.get("reason_code") != INGESTED_CREDENTIAL_MINT_REFUSED


@pytest.mark.asyncio
async def test_ingested_credential_mint_blocked_for_both_tenants_and_plain_value_never_leaks(
    stub_embedding_service: AsyncMock,
) -> None:
    """Generic/ingested credential_mint is refused fail-closed before calling the vendor."""
    await ingest(stub_embedding_service, {GET_CLIENTS: "credential_mint"})
    Clients.answer = [{"id": "tok-1", "value": _CANARY_TOKEN}]

    for tid in (_TENANT_A, _TENANT_B):
        res = await call(harness_operator(tenant_id=tid), GET_CLIENTS, {})
        assert res.status == "denied", (res.status, res.error)
        assert res.extras.get("reason_code") == INGESTED_CREDENTIAL_MINT_REFUSED
        assert _CANARY_TOKEN not in json.dumps(res.model_dump(mode="json"))

        # Even approved=True defense-in-depth refuses without calling the vendor
        res_approved = await call(harness_operator(tenant_id=tid), GET_CLIENTS, {}, approved=True)
        assert res_approved.status == "denied", (res_approved.status, res_approved.error)
        assert res_approved.extras.get("reason_code") == INGESTED_CREDENTIAL_MINT_REFUSED

    assert Clients.calls == []

    async with get_sessionmaker()() as session:
        audits_a = (
            (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_A)))
            .scalars()
            .all()
        )
        audits_b = (
            (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_B)))
            .scalars()
            .all()
        )
    assert len(audits_a) == 2
    assert len(audits_b) == 2
    assert _CANARY_TOKEN not in json.dumps([r.payload for r in audits_a + audits_b], default=str)
    assert MADE_UP_VALUE not in json.dumps([r.payload for r in audits_a + audits_b], default=str)
