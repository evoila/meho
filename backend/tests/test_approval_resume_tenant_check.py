# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The run of an approved request checks the request's tenant by itself.

Every caller loads the request for its own tenant first. The two run
functions also refuse a request of another tenant on their own: they raise
the same "not found" error, run nothing, take no claim and write no audit
row.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus, AuditLog, Tenant
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    _dispatch_resume_with_bound_context,
    resume_dispatch_after_approval,
)
from meho_backplane.settings import get_settings


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="op:approver",
        name="Ann Approver",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
        approver=True,
    )


async def _seed_approved_request() -> tuple[ApprovalRequest, uuid.UUID]:
    """Store an approved request in tenant A; return it and tenant B's id."""
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    request = ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=tenant_a,
        run_id=None,
        principal_sub="op:asker",
        principal_kind="user",
        op_id="vm.create",
        connector_id="vmware-9.0",
        target_id=None,
        params_hash="0" * 64,
        params={"name": "vm-1"},
        status=ApprovalRequestStatus.APPROVED.value,
        reviewed_by="op:approver",
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_a, slug=f"a-{tenant_a.hex[:8]}", name="Tenant A"))
        session.add(Tenant(id=tenant_b, slug=f"b-{tenant_b.hex[:8]}", name="Tenant B"))
        session.add(request)
    return request, tenant_b


async def _audit_rows() -> int:
    async with get_sessionmaker()() as session:
        return int((await session.execute(select(func.count()).select_from(AuditLog))).scalar_one())


async def _resumed_at(request_id: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        return row.resumed_at


@pytest.mark.asyncio
async def test_resume_refuses_a_request_of_another_tenant() -> None:
    request, tenant_b = await _seed_approved_request()
    audit_before = await _audit_rows()
    dispatch = AsyncMock()

    with (
        patch("meho_backplane.operations.dispatcher.dispatch", dispatch),
        pytest.raises(ApprovalNotFoundError),
    ):
        await resume_dispatch_after_approval(operator=_operator(tenant_b), request=request)

    dispatch.assert_not_called()
    assert await _audit_rows() == audit_before
    assert await _resumed_at(request.id) is None


@pytest.mark.asyncio
async def test_bound_context_run_refuses_a_request_of_another_tenant() -> None:
    request, tenant_b = await _seed_approved_request()
    audit_before = await _audit_rows()
    dispatch = AsyncMock()

    with (
        patch("meho_backplane.operations.dispatcher.dispatch", dispatch),
        pytest.raises(ApprovalNotFoundError),
    ):
        await _dispatch_resume_with_bound_context(
            operator=_operator(tenant_b),
            request=request,
            resolved_target=None,
            effective_params={"name": "vm-1"},
        )

    dispatch.assert_not_called()
    assert await _audit_rows() == audit_before
    assert await _resumed_at(request.id) is None
