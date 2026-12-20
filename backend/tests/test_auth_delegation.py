# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the resource-server delegation context (G11.2-T2 #816).

Covers the bind/read/restore contract of
:func:`~meho_backplane.auth.delegation.actor_delegation` +
:func:`~meho_backplane.auth.delegation.resolve_actor_sub` — the seam that
records the RFC 8693 actor (acting agent) on audit rows without an IdP-minted
``act`` claim. No DB or network; pure contextvar behaviour.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from collections.abc import Iterator

import pytest
import structlog

from meho_backplane.auth.delegation import (
    ACTOR_SUB_KEY,
    actor_delegation,
    delegated_operator,
    resolve_actor_sub,
)
from meho_backplane.auth.operator import (
    Operator,
    PrincipalKind,
    RoleGroup,
    TenantMembership,
    TenantRole,
)
from meho_backplane.settings import get_settings


def setup_function() -> None:
    """Each test starts with a clean structlog contextvar slate."""
    structlog.contextvars.clear_contextvars()


def test_resolve_is_none_when_unbound() -> None:
    assert resolve_actor_sub() is None


def test_actor_delegation_binds_and_restores() -> None:
    assert resolve_actor_sub() is None
    with actor_delegation("agent:incident-triage"):
        assert resolve_actor_sub() == "agent:incident-triage"
    # Restored on exit — a direct human request after the run records no actor.
    assert resolve_actor_sub() is None


def test_actor_delegation_restores_on_exception() -> None:
    with pytest.raises(RuntimeError), actor_delegation("agent:bot"):
        assert resolve_actor_sub() == "agent:bot"
        raise RuntimeError("loop blew up")
    assert resolve_actor_sub() is None


def test_actor_delegation_fails_closed_on_empty() -> None:
    """A delegated run must never silently drop the actor."""
    with pytest.raises(ValueError, match="non-empty agent principal"), actor_delegation(""):
        pass  # pragma: no cover - body never runs


def test_actor_delegation_fails_closed_on_whitespace() -> None:
    """A whitespace-only ref is not a usable actor principal."""
    with pytest.raises(ValueError, match="non-empty agent principal"), actor_delegation("   "):
        pass  # pragma: no cover - body never runs


def test_resolve_normalises_blank_to_none() -> None:
    # A blank contextvar value (defensive: only reachable via direct bind)
    # normalises to None rather than an empty actor attribution.
    structlog.contextvars.bind_contextvars(**{ACTOR_SUB_KEY: ""})
    assert resolve_actor_sub() is None


@pytest.mark.asyncio
async def test_actor_delegation_survives_await() -> None:
    """The binding holds across an await inside the block (single task)."""
    with actor_delegation("agent:async-bot"):
        assert resolve_actor_sub() == "agent:async-bot"
        await asyncio.sleep(0)
        assert resolve_actor_sub() == "agent:async-bot"
    assert resolve_actor_sub() is None


@pytest.mark.asyncio
async def test_child_task_created_inside_block_inherits_actor() -> None:
    """A task created inside the block inherits actor_sub (the AgentRun shape).

    ``run()`` binds the actor then creates the loop task; the task snapshots
    the contextvars at creation, so it carries the actor for its whole life
    even after the binder's ``with`` block exits.
    """
    seen: list[str | None] = []

    async def _child() -> None:
        await asyncio.sleep(0)
        seen.append(resolve_actor_sub())

    with actor_delegation("agent:snapshot-bot"):
        task = asyncio.create_task(_child())
    # The binder's block has exited here, but the task keeps its snapshot.
    assert resolve_actor_sub() is None
    await task
    assert seen == ["agent:snapshot-bot"]


_TENANT_A = uuid.UUID("5e1f0000-0000-0000-0000-000000000001")
_TENANT_B = uuid.UUID("5e1f0000-0000-0000-0000-000000000002")


def _caller(
    role: TenantRole,
    *,
    principal_kind: PrincipalKind = PrincipalKind.USER,
    platform_admin: bool = False,
) -> Operator:
    return Operator(
        sub="alice",
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT_A,
        tenant_role=role,
        principal_kind=principal_kind,
        approver=True,
        self_approver=True,
        platform_admin=platform_admin,
    )


@pytest.fixture
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The flat role claim's name comes from the settings."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _token_with(claims: object) -> str:
    """A made-up token whose middle part holds *claims*; no signature is checked here."""
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"made-up-header.{body}.made-up-signature"


def test_delegated_operator_narrows_tenant_admin_to_operator() -> None:
    narrowed = delegated_operator(_caller(TenantRole.TENANT_ADMIN))
    assert narrowed.tenant_role is TenantRole.OPERATOR


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_delegated_operator_keeps_a_lower_role(role: TenantRole) -> None:
    assert delegated_operator(_caller(role)).tenant_role is role


def test_delegated_operator_marks_a_narrowed_admin_as_capped() -> None:
    """The token still says Admin, so Vault must not get it (see ``auth.vault``)."""
    assert delegated_operator(_caller(TenantRole.TENANT_ADMIN)).agent_role_capped is True


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_delegated_operator_does_not_cap_a_lower_role(role: TenantRole) -> None:
    assert delegated_operator(_caller(role)).agent_role_capped is False


def test_delegated_operator_keeps_a_capped_caller_capped() -> None:
    """An agent token already capped by the token check stays capped."""
    caller = _caller(TenantRole.OPERATOR, principal_kind=PrincipalKind.AGENT).model_copy(
        update={"agent_role_capped": True}
    )
    assert delegated_operator(caller).agent_role_capped is True


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_delegated_operator_caps_a_platform_admin_with_a_lower_role(role: TenantRole) -> None:
    """The token still names the platform admin group, which Vault maps to admin rights."""
    narrowed = delegated_operator(_caller(role, platform_admin=True))
    assert narrowed.tenant_role is role
    assert narrowed.agent_role_capped is True


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_delegated_operator_caps_an_admin_of_another_tenant(role: TenantRole) -> None:
    """One token, Admins in tenant A and a lower group in tenant B: the run in B is capped."""
    group = RoleGroup.OPERATORS if role is TenantRole.OPERATOR else RoleGroup.READERS
    caller = _caller(role).model_copy(
        update={
            "tenant_id": _TENANT_B,
            "tenants": (
                TenantMembership(tenant_id=_TENANT_A, name="tenant-a", group=RoleGroup.ADMINS),
                TenantMembership(tenant_id=_TENANT_B, name="tenant-b", group=group),
            ),
        }
    )
    assert delegated_operator(caller).agent_role_capped is True


def test_delegated_operator_does_not_cap_lower_groups_in_every_tenant() -> None:
    caller = _caller(TenantRole.OPERATOR).model_copy(
        update={
            "tenant_id": _TENANT_B,
            "tenants": (
                TenantMembership(tenant_id=_TENANT_A, name="tenant-a", group=RoleGroup.READERS),
                TenantMembership(tenant_id=_TENANT_B, name="tenant-b", group=RoleGroup.OPERATORS),
            ),
        }
    )
    assert delegated_operator(caller).agent_role_capped is False


def test_delegated_operator_caps_when_the_token_tenant_gives_admin() -> None:
    """A platform admin working in another tenant: the token's own tenant gives Admin."""
    caller = _caller(TenantRole.OPERATOR).model_copy(
        update={"token_tenant_id": _TENANT_B, "token_tenant_role": TenantRole.TENANT_ADMIN}
    )
    assert delegated_operator(caller).agent_role_capped is True


@pytest.mark.usefixtures("_settings")
def test_delegated_operator_caps_a_flat_admin_claim_in_the_token() -> None:
    """A ``meho_tenants`` token may still carry ``tenant_role=tenant_admin``; Vault reads it."""
    caller = _caller(TenantRole.OPERATOR).model_copy(
        update={"raw_jwt": _token_with({"sub": "alice", "tenant_role": "tenant_admin"})}
    )
    assert delegated_operator(caller).agent_role_capped is True


@pytest.mark.parametrize(
    "token",
    [
        _token_with({"sub": "alice", "tenant_role": "operator"}),
        _token_with({"sub": "alice"}),
        _token_with({"sub": "alice", "tenant_role": None}),
        _token_with({"sub": "alice", "tenant_role": ["tenant_admin"]}),
        _token_with(["not", "an", "object"]),
        "made-up-header.!!not-base64!!.made-up-signature",
        "made-up-header.e30",
        "",
    ],
)
@pytest.mark.usefixtures("_settings")
def test_delegated_operator_reads_odd_tokens_without_error(token: str) -> None:
    """An odd or empty token body gives no Admin claim, and never raises."""
    caller = _caller(TenantRole.OPERATOR).model_copy(update={"raw_jwt": token})
    assert delegated_operator(caller).agent_role_capped is False


def test_delegated_operator_clears_the_approval_and_platform_flags() -> None:
    narrowed = delegated_operator(_caller(TenantRole.TENANT_ADMIN, platform_admin=True))
    assert (narrowed.approver, narrowed.self_approver, narrowed.platform_admin) == (
        False,
        False,
        False,
    )
    assert narrowed.may_self_approve is False


def test_delegated_operator_clears_the_bound_kind_and_categories() -> None:
    """A binding of the policy file gave the caller a kind; the agent run has none."""
    caller = _caller(TenantRole.OPERATOR).model_copy(
        update={"bound_kind": RoleGroup.SA_OPERATORS, "bound_categories": frozenset({"network"})}
    )
    narrowed = delegated_operator(caller)
    assert narrowed.bound_kind is None
    assert narrowed.bound_categories == frozenset()


def test_delegated_operator_keeps_the_caller_as_the_subject() -> None:
    caller = _caller(TenantRole.TENANT_ADMIN, principal_kind=PrincipalKind.SERVICE)
    narrowed = delegated_operator(caller)
    assert (narrowed.sub, narrowed.tenant_id, narrowed.principal_kind, narrowed.raw_jwt) == (
        caller.sub,
        caller.tenant_id,
        caller.principal_kind,
        caller.raw_jwt,
    )
    # The caller's own identity is not changed.
    assert caller.tenant_role is TenantRole.TENANT_ADMIN
    assert caller.approver is True
