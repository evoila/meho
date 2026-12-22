# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit and source-guard tests for ``meho_backplane.ui.roles``."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog
from cryptography.fernet import Fernet
from fastapi import HTTPException

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.settings import get_settings
from meho_backplane.ui import roles
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.auth.refresh import SESSION_EXPIRED_DETAIL
from meho_backplane.ui.auth.tenant import TenantChangedError, TenantRemovedError

_UI_ROUTES_ROOT = Path(__file__).resolve().parents[1] / "src" / "meho_backplane" / "ui" / "routes"
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _ctx(*, sub: str = "user-a", tenant_id: uuid.UUID = _TENANT_A) -> UISessionContext:
    return UISessionContext(
        session_id="sess-test-1234",
        operator_sub=sub,
        tenant_id=tenant_id,
    )


def _op(
    *,
    sub: str = "user-a",
    tenant_id: uuid.UUID = _TENANT_A,
    role: TenantRole = TenantRole.OPERATOR,
    raw_jwt: str = "header.payload.sig",
) -> Operator:
    return Operator(
        sub=sub,
        raw_jwt=raw_jwt,
        tenant_id=tenant_id,
        tenant_role=role,
        in_code_kind="person",
    )


async def test_lift_ui_operator_succeeds_on_matching_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = _op(role=TenantRole.TENANT_ADMIN)
    monkeypatch.setattr(roles, "load_fresh_session", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        roles,
        "verify_access_token_with_refresh",
        AsyncMock(return_value=(False, expected)),
    )
    monkeypatch.setattr(
        roles, "get_settings", lambda: SimpleNamespace(keycloak_audience="meho-backplane")
    )

    assert await roles.lift_ui_operator(_ctx()) is expected


async def test_lift_ui_operator_401_when_session_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roles, "load_fresh_session", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc_info:
        await roles.lift_ui_operator(_ctx())
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "ui_session_required"


@pytest.mark.parametrize(
    ("token_sub", "token_tenant"),
    [
        pytest.param("user-other", _TENANT_A, id="different-person"),
        pytest.param("user-a", _TENANT_B, id="second-tenant"),
    ],
)
async def test_lift_ui_operator_401_on_identity_or_tenant_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    token_sub: str,
    token_tenant: uuid.UUID,
) -> None:
    secret_jwt = "made-up-jwt-fixture-value"
    mismatched = _op(sub=token_sub, tenant_id=token_tenant, raw_jwt=secret_jwt)
    monkeypatch.setattr(roles, "load_fresh_session", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        roles,
        "verify_access_token_with_refresh",
        AsyncMock(return_value=(False, mismatched)),
    )
    monkeypatch.setattr(
        roles, "get_settings", lambda: SimpleNamespace(keycloak_audience="meho-backplane")
    )

    with structlog.testing.capture_logs() as logs, pytest.raises(HTTPException) as exc_info:
        await roles.lift_ui_operator(_ctx())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "ui_session_identity_mismatch"
    assert secret_jwt not in str(exc_info.value.detail)
    assert secret_jwt not in str(logs)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(HTTPException(status_code=401, detail=SESSION_EXPIRED_DETAIL), id="expired"),
        pytest.param(HTTPException(status_code=401, detail="ui_session_required"), id="gone"),
        pytest.param(
            HTTPException(status_code=401, detail="ui_session_identity_mismatch"), id="mismatch"
        ),
        pytest.param(TenantChangedError(), id="tenant-changed"),
        pytest.param(TenantRemovedError(), id="tenant-removed"),
        pytest.param(HTTPException(status_code=403, detail="forbidden"), id="403-str"),
        pytest.param(HTTPException(status_code=403, detail={"code": "blocked"}), id="403-dict"),
    ],
)
async def test_resolve_ui_operator_propagates_terminal_and_tenant_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    monkeypatch.setattr(roles, "lift_ui_operator", AsyncMock(side_effect=error))
    with pytest.raises(type(error)):
        await roles.resolve_ui_operator(_ctx())


async def test_resolve_ui_operator_handles_unhashable_dict_detail_on_transient_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        roles,
        "lift_ui_operator",
        AsyncMock(side_effect=HTTPException(status_code=503, detail={"reason": "jwks_down"})),
    )
    assert await roles.resolve_ui_operator(_ctx()) is None


async def test_resolve_ui_operator_fails_soft_on_transient_error_without_leaking_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "made-up-transient-fixture-value"
    monkeypatch.setattr(
        roles,
        "lift_ui_operator",
        AsyncMock(side_effect=RuntimeError(f"jwks failed for {secret_token}")),
    )

    with structlog.testing.capture_logs() as logs:
        result = await roles.resolve_ui_operator(_ctx())

    assert result is None
    assert secret_token not in str(logs)


def test_role_probe_flags_for_each_role() -> None:
    assert roles.role_probe(None) == roles.OperatorRoleProbe(
        is_tenant_admin=False, is_operator=False
    )
    assert roles.role_probe(_op(role=TenantRole.READ_ONLY)) == roles.OperatorRoleProbe(
        is_tenant_admin=False, is_operator=False
    )
    assert roles.role_probe(_op(role=TenantRole.OPERATOR)) == roles.OperatorRoleProbe(
        is_tenant_admin=False, is_operator=True
    )
    assert roles.role_probe(_op(role=TenantRole.TENANT_ADMIN)) == roles.OperatorRoleProbe(
        is_tenant_admin=True, is_operator=True
    )


def test_no_ui_route_calls_verify_access_token_with_refresh_directly() -> None:
    violations: list[str] = []
    for path in sorted(_UI_ROUTES_ROOT.rglob("*.py")):
        rel = path.relative_to(_UI_ROUTES_ROOT).as_posix()
        if rel == "tenant.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "verify_access_token_with_refresh"
            ):
                violations.append(f"{rel}:{node.lineno}")
    assert violations == []
