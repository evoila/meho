# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, a removal that ends an approval needs a platform admin.

The operation under test is ``caution`` with the plain "always ask" mark.
With the switch on it counts as ``dangerous``, and its approval flag holds
only when an admin's override turns approval on. So removing that override
ends an approval, in every scope:

* the install-wide override of a built-in operation that no tenant has a
  copy of: a platform admin needs a reason and a fresh sign-in;
* a tenant's own override: a tenant admin (a person or a service token) is
  refused with ``approval_off_needs_platform_admin`` and the override stays;
  a platform admin with a reason and a fresh sign-in may remove it. Over
  REST the tenant admin gets ``403`` and nothing waits; the platform
  admin's removal waits for a click, and its approval card shows the
  values in force.

The audit row of an edit and of a removal holds the level and the approval
in force before and after. With the switch off nothing here changes: the
existing override test files cover that.

All names and values are made up.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.api.v1.connectors_ingest import router as connectors_ingest_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.policy.op_edit import register_policy_op_edit_operations
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, OperationPolicyOverride
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.op_policy import OpPolicyEditError
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import ISSUER as _ISSUER
from ._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from ._oidc_jwt_helpers import mint_token as _mint_token
from ._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from ._oidc_jwt_helpers import public_jwks as _public_jwks

pytestmark = pytest.mark.asyncio

_TYPED = {"product": "plainpets", "version": "1.x", "impl_id": "plainpets"}
_CONNECTOR = "plainpets-1.x"
_OP = "plainpets.pet.label"
_EDIT_OP = "meho_connector_edit_op"
_REASON = "test: back to the code"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("SERVICE_GRANT_DELETE_SHAPED_PATTERNS", raising=False)
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    service.dimension = 384
    return service


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {}


async def _register_plain(embedding: AsyncMock) -> None:
    """A built-in ``caution`` operation with only the plain mark; no tenant copy."""
    await register_policy_op_edit_operations(embedding_service=embedding)
    await register_typed_operation(
        **_TYPED,
        op_id=_OP,
        handler=_handler,
        summary="Label a pet.",
        description="Label a pet.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution",
        requires_approval=True,
        embedding_service=embedding,
    )


def _operator(tenant_id: uuid.UUID, *, platform_admin: bool = False) -> Operator:
    return Operator(
        sub=f"sub-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=platform_admin,
        principal_kind=PrincipalKind.USER,
    )


async def _effective(tenant_id: uuid.UUID) -> tuple[str, bool]:
    row = await lookup_descriptor(tenant_id=tenant_id, op_id=_OP, **_TYPED)
    assert row is not None
    return row.safety_level, row.requires_approval


async def _overrides() -> list[tuple[uuid.UUID | None, bool | None]]:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(OperationPolicyOverride))).scalars().all()
    return [(r.tenant_id, r.requires_approval) for r in rows]


async def _last_edit_audit() -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == _EDIT_OP)))
            .scalars()
            .all()
        )
    assert rows, "no edit audit row"
    payload: dict[str, Any] = sorted(rows, key=lambda r: r.occurred_at)[-1].payload
    return payload


async def _approval_requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars())


async def _remove_install_wide(*, reason: str | None, person_present: bool) -> None:
    await ReviewService(_operator(uuid.uuid4(), platform_admin=True)).remove_op_override(
        _CONNECTOR,
        _OP,
        override_tenant_id=None,
        reason=reason,
        person_present=person_present,
    )


@pytest.mark.parametrize(
    ("reason", "person_present", "code"),
    [
        (None, False, "approval_off_needs_reason"),
        (_REASON, False, "approval_off_needs_fresh_sign_in"),
    ],
    ids=["old-sign-in-no-reason", "old-sign-in-with-reason"],
)
async def test_install_wide_removal_without_the_checks_is_refused(
    embedding: AsyncMock, reason: str | None, person_present: bool, code: str
) -> None:
    """No tenant copy: removing the install-wide "approval on" still ends an approval."""
    await _register_plain(embedding)
    await ReviewService(_operator(uuid.uuid4(), platform_admin=True)).edit_op(
        _CONNECTOR, _OP, tenant_id=None, requires_approval=True
    )
    assert await _overrides() == [(None, True)]

    with pytest.raises(OpPolicyEditError) as refused:
        await _remove_install_wide(reason=reason, person_present=person_present)
    assert refused.value.code == code
    assert await _overrides() == [(None, True)]
    assert await _effective(uuid.uuid4()) == ("dangerous", True)


async def test_install_wide_removal_with_the_checks_passes_and_the_audit_row_shows_it(
    embedding: AsyncMock,
) -> None:
    """A fresh sign-in and a reason pass; a tenant with only a risk override loses approval."""
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await ReviewService(_operator(tenant_id)).edit_op(
        _CONNECTOR, _OP, tenant_id=tenant_id, safety_level="dangerous"
    )
    await ReviewService(_operator(uuid.uuid4(), platform_admin=True)).edit_op(
        _CONNECTOR, _OP, tenant_id=None, requires_approval=True
    )

    await _remove_install_wide(reason=_REASON, person_present=True)

    assert await _effective(uuid.uuid4()) == ("dangerous", False)
    payload = await _last_edit_audit()
    assert payload["override_removed"] is True
    assert payload["changes"] == {"requires_approval": {"old": True, "new": False}}
    assert payload["approval_ended_for_tenants"] == [str(tenant_id)]


# ---------------------------------------------------------------------------
# A tenant's own override
# ---------------------------------------------------------------------------


async def _tenant_admin_turns_approval_on(tenant_id: uuid.UUID) -> None:
    await ReviewService(_operator(tenant_id)).edit_op(
        _CONNECTOR, _OP, tenant_id=tenant_id, requires_approval=True, reason="test: approval on"
    )
    assert await _overrides() == [(tenant_id, True)]
    assert await _effective(tenant_id) == ("dangerous", True)


@pytest.mark.parametrize("kind", [PrincipalKind.USER, PrincipalKind.SERVICE])
async def test_tenant_admin_cannot_remove_its_own_approval_on(
    embedding: AsyncMock, kind: PrincipalKind
) -> None:
    """The tenant's own "approval on" ends an approval, so only a platform admin removes it."""
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await _tenant_admin_turns_approval_on(tenant_id)
    edit = await _last_edit_audit()
    assert edit["changes"] == {"requires_approval": {"old": False, "new": True}}

    admin = _operator(tenant_id).model_copy(update={"principal_kind": kind})
    with pytest.raises(OpPolicyEditError) as refused:
        await ReviewService(admin).remove_op_override(
            _CONNECTOR, _OP, override_tenant_id=tenant_id, reason=_REASON, person_present=True
        )

    assert refused.value.code == "approval_off_needs_platform_admin"
    assert await _overrides() == [(tenant_id, True)]
    assert await _effective(tenant_id) == ("dangerous", True)


async def test_platform_admin_removes_a_tenant_s_approval_on_with_the_checks(
    embedding: AsyncMock,
) -> None:
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await _tenant_admin_turns_approval_on(tenant_id)

    await ReviewService(_operator(uuid.uuid4(), platform_admin=True)).remove_op_override(
        _CONNECTOR, _OP, override_tenant_id=tenant_id, reason=_REASON, person_present=True
    )

    assert await _overrides() == []
    assert await _effective(tenant_id) == ("dangerous", False)
    payload = await _last_edit_audit()
    assert payload["changes"] == {"requires_approval": {"old": True, "new": False}}


async def test_edit_audit_row_shows_the_level_in_force(embedding: AsyncMock) -> None:
    """The plain mark counts as ``dangerous``, so a raise starts there, not at ``caution``."""
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await ReviewService(_operator(tenant_id)).edit_op(
        _CONNECTOR, _OP, tenant_id=tenant_id, safety_level="destructive"
    )

    payload = await _last_edit_audit()
    assert payload["changes"] == {
        "safety_level": {"old": "dangerous", "new": "destructive"},
        "requires_approval": {"old": False, "new": True},
    }


# ---------------------------------------------------------------------------
# Over REST, where a removal by a person waits for a click
# ---------------------------------------------------------------------------


def _delete(override_tenant: uuid.UUID, **token_kwargs: Any) -> Any:
    clear_jwks_cache()  # each call signs with a new key
    key = _make_rsa_keypair(f"kid-{uuid.uuid4()}")
    token = _mint_token(
        key,
        sub="admin-sub",
        tenant_role=TenantRole.TENANT_ADMIN.value,
        extra_claims={"auth_time": int(time.time())},
        **token_kwargs,
    )
    app = FastAPI()
    app.include_router(connectors_ingest_router)
    with respx.mock as mock_router:
        _mock_discovery_and_jwks(mock_router, _public_jwks(key))
        return TestClient(app).delete(
            f"/api/v1/connectors/{_CONNECTOR}/operation-overrides/{_OP}",
            params={"tenant_id": str(override_tenant), "reason": _REASON},
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.mark.parametrize("principal_kind", ["user", "service"], ids=["person", "service-token"])
async def test_rest_tenant_admin_removal_of_its_own_approval_on_is_refused(
    embedding: AsyncMock, principal_kind: str
) -> None:
    """403 and no waiting request: a person by the platform-admin rule, a service token sooner."""
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await _tenant_admin_turns_approval_on(tenant_id)

    refused = _delete(tenant_id, tenant_id=str(tenant_id), principal_kind=principal_kind)

    assert refused.status_code == 403, refused.text
    if principal_kind == "user":
        assert "approval_off_needs_platform_admin" in refused.json()["detail"]
    assert await _approval_requests() == []
    assert await _overrides() == [(tenant_id, True)]


async def test_rest_platform_admin_removal_waits_and_its_card_shows_the_values_in_force(
    embedding: AsyncMock,
) -> None:
    tenant_id = uuid.uuid4()
    await _register_plain(embedding)
    await _tenant_admin_turns_approval_on(tenant_id)

    asked = _delete(tenant_id, tenant_id=str(tenant_id), platform_admin=True)

    assert asked.status_code == 202, asked.text
    (request,) = await _approval_requests()
    card = request.proposed_effect["preview"]
    assert card["ends_approval"] is True
    assert card["changes"] == {
        "safety_level": {"old": "dangerous", "new": "dangerous"},
        "requires_approval": {"old": True, "new": False},
    }
    assert await _overrides() == [(tenant_id, True)]
