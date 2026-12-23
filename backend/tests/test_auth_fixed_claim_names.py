# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO reads the fields of a login token by fixed names.

Older releases took the names from install variables. An install can still
set them. Then MEHO reads the same fixed names, and a field with the old
custom name gives nothing: no tenant, no role, no right.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import HTTPException

from meho_backplane.auth.jwt import _operator_from_claims
from meho_backplane.auth.operator import Operator, PrincipalKind, RoleGroup, TenantRole
from meho_backplane.connectors.keycloak.ops_write_grant_platform import platform_claim_names
from meho_backplane.policy.bindings import shipped_binding_documents
from meho_backplane.removed_variables import check_removed_variables
from meho_backplane.settings import get_settings

_TENANT_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_RUNNER = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")

#: Each removed variable, the fixed name, and the custom name an install still sets.
_VARIABLES = {
    "JWT_TENANT_CLAIM_NAME": ("tenant_id", "x_tenant"),
    "JWT_TENANTS_CLAIM_NAME": ("meho_tenants", "x_tenants"),
    "JWT_TENANT_ROLE_CLAIM_NAME": ("tenant_role", "x_role"),
    "JWT_PRINCIPAL_KIND_CLAIM_NAME": ("principal_kind", "x_kind"),
    "JWT_SERVICE_ACCOUNT_USERNAME_CLAIM": ("preferred_username", "x_username"),
    "JWT_CAPABILITIES_CLAIM_NAME": ("capabilities", "x_capabilities"),
    "JWT_SCOPES_CLAIM_NAME": ("scope", "x_scope"),
    "JWT_PLATFORM_ADMIN_CLAIM_NAME": ("platform_admin", "x_platform_admin"),
    "JWT_RUNNER_ID_CLAIM_NAME": ("runner_id", "x_runner"),
}


@pytest.fixture(autouse=True)
def _old_variables_still_set(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every old variable is set to a custom value, as on an install that was not cleaned."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("JWT_ROLE_GROUPS", raising=False)
    for variable, (_, custom) in _VARIABLES.items():
        monkeypatch.setenv(variable, custom)
    monkeypatch.setenv("JWT_SERVICE_ACCOUNT_USERNAME_PREFIX", "")
    monkeypatch.setenv("JWT_APPROVER_CLAIM_NAME", "x_approver")
    monkeypatch.setenv("JWT_SELF_APPROVER_GROUP", "Other")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _login(**claims: Any) -> Operator:
    return _operator_from_claims({"sub": "login-1", **claims}, "raw.jwt.token", get_settings())


def _flat(**claims: Any) -> Operator:
    """A login in tenant A with the ``operator`` role and no tenant list."""
    return _login(**{"tenant_id": str(_TENANT_A), "tenant_role": "operator", **claims})


def test_the_flat_tenant_and_role_are_read_by_the_fixed_names() -> None:
    operator = _login(
        tenant_id=str(_TENANT_A),
        tenant_role="read_only",
        x_tenant=str(_TENANT_B),
        x_role="tenant_admin",
    )
    assert (operator.tenant_id, operator.tenant_role) == (_TENANT_A, TenantRole.READ_ONLY)


@pytest.mark.parametrize(
    ("claims", "detail"),
    [
        ({"x_tenant": str(_TENANT_A), "tenant_role": "operator"}, "missing_tenant_claim"),
        ({"tenant_id": str(_TENANT_A), "x_role": "operator"}, "missing_tenant_role_claim"),
    ],
)
def test_a_tenant_or_role_under_the_custom_name_is_refused(
    claims: dict[str, str], detail: str
) -> None:
    with pytest.raises(HTTPException) as refused:
        _login(**claims)
    assert refused.value.status_code == 401
    assert str(refused.value.detail).startswith(detail)


def test_the_tenant_list_is_read_by_the_fixed_name() -> None:
    """The list under the custom name puts nobody into the second tenant."""
    operator = _flat(
        meho_tenants=[f"{_TENANT_A}:lab-a:Readers"], x_tenants=[f"{_TENANT_B}:lab-b:Admins"]
    )
    assert [(t.tenant_id, t.group) for t in operator.tenants] == [(_TENANT_A, RoleGroup.READERS)]
    assert _flat(x_tenants=[f"{_TENANT_B}:lab-b:Admins"]).tenants == ()


def test_the_principal_kind_is_read_by_the_fixed_name() -> None:
    assert _flat(principal_kind="agent").principal_kind is PrincipalKind.AGENT
    assert _flat(principal_kind="agent", x_kind="user").principal_kind is PrincipalKind.AGENT


def test_an_agent_under_the_custom_kind_name_is_still_no_person() -> None:
    """A client login has no sign-in time, so it counts as a service, never as a person."""
    operator = _flat(x_kind="agent", azp="agent:scout")
    assert operator.principal_kind is PrincipalKind.SERVICE


def test_a_service_account_is_known_by_its_fixed_prefix() -> None:
    """An empty prefix variable no longer switches the check off."""
    operator = _flat(preferred_username="service-account-deploy-bot")
    assert operator.principal_kind is PrincipalKind.SERVICE
    assert operator.client_id == "deploy-bot"
    assert _flat(x_username="service-account-deploy-bot").principal_kind is PrincipalKind.USER


def test_capabilities_and_scopes_are_read_by_the_fixed_names() -> None:
    operator = _flat(capabilities=["meho-docs"], scope="openid mcp:read")
    assert operator.capabilities == frozenset({"meho-docs"})
    assert operator.scopes == frozenset({"openid", "mcp:read"})
    custom = _flat(x_capabilities=["meho-docs"], x_scope="mcp:admin")
    assert (custom.capabilities, custom.scopes) == (frozenset(), frozenset())


def test_the_platform_admin_flag_is_read_by_the_fixed_name() -> None:
    assert _flat(platform_admin=True).platform_admin is True
    assert _flat(x_platform_admin=True).platform_admin is False
    assert platform_claim_names() == {"platform_admin"}


def test_the_runner_id_is_read_by_the_fixed_name() -> None:
    assert _flat(principal_kind="runner", runner_id=str(_RUNNER)).runner_id == _RUNNER
    with pytest.raises(HTTPException) as refused:
        _flat(principal_kind="runner", x_runner=str(_RUNNER))
    assert refused.value.detail == "missing_runner_id_claim"


def test_the_approver_claim_gives_no_right_under_any_name() -> None:
    assert _flat(approver=True, x_approver=True).approver is False


@pytest.mark.parametrize(
    ("group", "old_group"),
    [("MEHO-SA-Operators", RoleGroup.SA_OPERATORS), ("/Other", None), ("Other", None)],
)
def test_the_old_operators_group_has_a_fixed_name(group: str, old_group: RoleGroup | None) -> None:
    assert _flat(groups=[group]).old_group is old_group


def test_the_shipped_bindings_name_the_fixed_old_group() -> None:
    kinds = {d["match"]["group"]: d["kind"] for d in shipped_binding_documents(get_settings())}
    assert kinds["/MEHO-SA-Operators"] == "Operators"
    assert "/Other" not in kinds


def test_the_start_warns_about_every_old_variable() -> None:
    others = {
        "JWT_SERVICE_ACCOUNT_USERNAME_PREFIX",
        "JWT_APPROVER_CLAIM_NAME",
        "JWT_SELF_APPROVER_GROUP",
    }
    assert set(_VARIABLES) | others <= set(check_removed_variables())
