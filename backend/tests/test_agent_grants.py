# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for G11.2-T6 agent permission grants.

Acceptance criteria covered:

* **Default deny** — a new agent (principal) has no grants; the service
  returns an empty list; no grant record is seeded automatically.
* **Grant then allow path** — creating a grant row succeeds; the row is
  visible in list + get; revoking it removes it.
* **Elevation then auto-revert** — a grant with a past ``expires_at``
  is excluded from active list; the expiry sweeper deletes it and
  writes an audit row.
* **Cross-tenant isolation** — tenant B's grants are invisible to
  tenant A's service calls.
* **Validation** — past ``expires_at``, invalid ``target_scope`` UUID,
  and empty ``op_pattern`` all raise :exc:`GrantValidationError`.
* **Migration smoke** — the ``0024`` ALTER migration (adds
  ``expires_at``) can be applied and rolled back cleanly (via Alembic's
  SQLite path in the conftest).

Runs against the conftest SQLite engine (pre-migrated to head).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.agents.grant_schemas import (
    AgentGrantCreate,
    GrantPrincipalKind,
    GrantVerdict,
)
from meho_backplane.agents.grants import AgentGrantService, GrantValidationError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentPermission, AgentPrincipal, Tenant
from meho_backplane.settings import get_settings


@pytest.fixture(autouse=True)
def _required_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin env vars :class:`Settings` requires."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _seed_tenant(session: AsyncSession, slug: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))
    await session.commit()
    return tenant_id


async def _register_principals(tenant_id: uuid.UUID, *client_ids: str) -> None:
    """Register agent principals so grants for these subs are enforceable.

    ``AgentGrantService.grant`` rejects a ``principal_sub`` that names no
    non-revoked ``AgentPrincipal.keycloak_client_id`` in the tenant (#2489),
    so every happy-path grant test registers its principal(s) first —
    ``principal_sub`` *is* the agent's ``agent:<name>`` client-id handle.
    """
    async with get_sessionmaker()() as session:
        for client_id in client_ids:
            session.add(
                AgentPrincipal(
                    tenant_id=tenant_id,
                    name=f"seed-{uuid.uuid4().hex[:12]}",
                    keycloak_client_id=client_id,
                    keycloak_internal_id=str(uuid.uuid4()),
                    owner_sub="seed-owner",
                    created_by_sub="seed-owner",
                )
            )
        await session.commit()


def _grant_body(
    principal_sub: str = "agent-sub-1",
    op_pattern: str = "*",
    verdict: GrantVerdict = GrantVerdict.AUTO_EXECUTE,
    target_scope: str | None = None,
    expires_at: datetime | None = None,
    principal_kind: GrantPrincipalKind = GrantPrincipalKind.AGENT,
) -> AgentGrantCreate:
    return AgentGrantCreate(
        principal_sub=principal_sub,
        op_pattern=op_pattern,
        verdict=verdict,
        target_scope=target_scope,
        expires_at=expires_at,
        principal_kind=principal_kind,
    )


# ---------------------------------------------------------------------------
# Default-deny: no automatic grants for a new agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_deny_no_grants() -> None:
    """A new principal has no grants — list returns empty."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "dd-test")
    service = AgentGrantService()
    grants = await service.list_(tenant_id, principal_sub="brand-new-agent-sub")
    assert grants == [], "new agent must start with zero grants (default deny)"


# ---------------------------------------------------------------------------
# Grant then allow: create -> list -> get -> revoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grant_create_list_get_revoke() -> None:
    """Create -> list -> get -> revoke round-trip on one grant."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "grant-cycle")
    await _register_principals(tenant_id, "agent-abc")
    service = AgentGrantService()

    body = _grant_body(
        principal_sub="agent-abc", op_pattern="vault.kv.*", verdict=GrantVerdict.AUTO_EXECUTE
    )
    created = await service.grant(tenant_id, "admin-op", body)

    assert created.principal_sub == "agent-abc"
    assert created.op_pattern == "vault.kv.*"
    assert created.verdict == "auto-execute"
    assert created.created_by_sub == "admin-op"
    assert created.expires_at is None

    listed = await service.list_(tenant_id, principal_sub="agent-abc")
    assert len(listed) == 1
    assert listed[0].id == created.id

    fetched = await service.get(tenant_id, created.id)
    assert fetched is not None
    assert fetched.id == created.id

    deleted = await service.revoke(tenant_id, created.id)
    assert deleted is True

    after_revoke = await service.list_(tenant_id, principal_sub="agent-abc")
    assert after_revoke == []


# ---------------------------------------------------------------------------
# Display-name resolution alongside the sub (#3337)
# ---------------------------------------------------------------------------


async def _register_named_principal(tenant_id: uuid.UUID, client_id: str, name: str) -> None:
    """Register one agent principal with an explicit operator handle."""
    async with get_sessionmaker()() as session:
        session.add(
            AgentPrincipal(
                tenant_id=tenant_id,
                name=name,
                keycloak_client_id=client_id,
                keycloak_internal_id=str(uuid.uuid4()),
                owner_sub="seed-owner",
                created_by_sub="seed-owner",
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_list_and_get_resolve_principal_name() -> None:
    """list_ / get resolve principal_sub to the agent-principal handle (#3337).

    A grant's ``principal_sub`` names a registered agent principal by its
    ``keycloak_client_id`` (#2489), so the read paths surface that
    principal's ``name`` alongside the sub — the display name the console
    + CLI render.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "name-resolve")
    await _register_named_principal(tenant_id, "agent:scout", "Recon Scout")
    service = AgentGrantService()
    created = await service.grant(
        tenant_id,
        "admin-op",
        _grant_body(principal_sub="agent:scout", op_pattern="*"),
    )

    listed = await service.list_(tenant_id, principal_sub="agent:scout")
    assert len(listed) == 1
    assert listed[0].principal_sub == "agent:scout"
    assert listed[0].principal_name == "Recon Scout"

    fetched = await service.get(tenant_id, created.id)
    assert fetched is not None
    assert fetched.principal_name == "Recon Scout"


@pytest.mark.asyncio
async def test_principal_name_fails_open_when_unresolvable() -> None:
    """An unresolvable sub degrades to principal_name=None (fail-open, #3337).

    A grant whose ``principal_sub`` names no live principal — a legacy /
    hard-deleted handle, seeded here directly to bypass the create-time
    registration gate — resolves to ``None`` so every surface falls back
    to the raw sub it shows today. Resolution never raises.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "name-fail-open")
    grant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            AgentPermission(
                id=grant_id,
                tenant_id=tenant_id,
                principal_sub="agent:ghost",
                op_pattern="*",
                target_scope="*",
                verdict="auto-execute",
                created_by_sub="admin-op",
            )
        )
        await session.commit()
    service = AgentGrantService()

    listed = await service.list_(tenant_id, principal_sub="agent:ghost")
    assert len(listed) == 1
    assert listed[0].principal_sub == "agent:ghost"
    assert listed[0].principal_name is None

    fetched = await service.get(tenant_id, grant_id)
    assert fetched is not None
    assert fetched.principal_name is None


@pytest.mark.asyncio
async def test_revoke_missing_returns_false() -> None:
    """Revoking a non-existent grant returns False (idempotent)."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "rev-miss")
    service = AgentGrantService()
    result = await service.revoke(tenant_id, uuid.uuid4())
    assert result is False


# ---------------------------------------------------------------------------
# Time-bounded elevation: create with expires_at -> active list -> expired exclusion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_elevation_visible_when_active() -> None:
    """A grant with a future expires_at appears in active list."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "elev-active")
    await _register_principals(tenant_id, "agent-elev")
    service = AgentGrantService()

    future = datetime.now(UTC) + timedelta(hours=2)
    body = _grant_body(
        principal_sub="agent-elev",
        op_pattern="*",
        verdict=GrantVerdict.AUTO_EXECUTE,
        expires_at=future,
    )
    created = await service.grant(tenant_id, "admin", body)
    assert created.expires_at is not None

    listed = await service.list_(tenant_id, principal_sub="agent-elev")
    assert any(g.id == created.id for g in listed)


@pytest.mark.asyncio
async def test_elevation_excluded_when_expired() -> None:
    """A grant with a past expires_at is excluded from the active list.

    The expiry sweeper would delete it; here we test the service-layer
    filter (``expires_at > now()``), not the physical delete.
    """
    from meho_backplane.db.models import AgentPermission

    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "elev-exp")

    # Insert a row whose expires_at is already past.
    past = datetime.now(UTC) - timedelta(hours=1)
    async with get_sessionmaker()() as session:
        row = AgentPermission(
            tenant_id=tenant_id,
            principal_sub="agent-exp",
            op_pattern="*",
            verdict="auto-execute",
            created_by_sub="admin",
            expires_at=past,
        )
        session.add(row)
        await session.commit()

    service = AgentGrantService()
    # Default list (include_expired=False) must not include the expired row.
    active = await service.list_(tenant_id, principal_sub="agent-exp")
    assert active == [], "expired elevation must not appear in active list"

    # include_expired=True shows it.
    all_grants = await service.list_(tenant_id, principal_sub="agent-exp", include_expired=True)
    assert len(all_grants) == 1, "expired elevation must appear with include_expired=True"


@pytest.mark.asyncio
async def test_elevation_sweeper_deletes_expired_row() -> None:
    """The expiry sweeper tick removes rows whose expires_at < now()."""
    from meho_backplane.agents.grant_expiry import _run_one_tick
    from meho_backplane.db.models import AgentPermission

    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "elev-sweep")

    past = datetime.now(UTC) - timedelta(hours=1)
    async with get_sessionmaker()() as session:
        row = AgentPermission(
            tenant_id=tenant_id,
            principal_sub="agent-sweep",
            op_pattern="*",
            verdict="auto-execute",
            created_by_sub="admin",
            expires_at=past,
        )
        session.add(row)
        await session.commit()
        saved_id = row.id

    # Run one sweep tick.
    await _run_one_tick()

    # The row must be gone.
    async with get_sessionmaker()() as session:
        from sqlalchemy import select

        from meho_backplane.db.models import AuditLog

        result = await session.execute(
            select(AgentPermission).where(AgentPermission.id == saved_id)
        )
        assert result.scalar_one_or_none() is None, "sweeper must delete expired row"

        # The elevation expiry must be audited (#819 AC: "elevation + its
        # expiry are audited"): one per-tenant sweep row carrying the count.
        audit_rows = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.path == "/internal/agent-permission/expire",
                        AuditLog.tenant_id == tenant_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audit_rows) == 1, "sweeper must write one audit row for the tenant"
        assert audit_rows[0].payload["expired_count"] == 1


@pytest.mark.asyncio
async def test_sweeper_preserves_active_grants() -> None:
    """The expiry sweeper does not remove active or permanent grants."""
    from meho_backplane.agents.grant_expiry import _run_one_tick
    from meho_backplane.db.models import AgentPermission

    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "elev-preserve")

    future = datetime.now(UTC) + timedelta(hours=2)
    async with get_sessionmaker()() as session:
        permanent = AgentPermission(
            tenant_id=tenant_id,
            principal_sub="agent-perm",
            op_pattern="*",
            verdict="auto-execute",
            created_by_sub="admin",
            expires_at=None,  # permanent
        )
        active_elevation = AgentPermission(
            tenant_id=tenant_id,
            principal_sub="agent-active",
            op_pattern="vault.kv.*",
            verdict="auto-execute",
            created_by_sub="admin",
            expires_at=future,
        )
        session.add_all([permanent, active_elevation])
        await session.commit()
        perm_id = permanent.id
        active_id = active_elevation.id

    await _run_one_tick()

    async with get_sessionmaker()() as session:
        from sqlalchemy import select

        for grant_id in (perm_id, active_id):
            result = await session.execute(
                select(AgentPermission).where(AgentPermission.id == grant_id)
            )
            assert result.scalar_one_or_none() is not None, (
                f"sweeper must not remove grant {grant_id}"
            )


# ---------------------------------------------------------------------------
# Cross-tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_tenant_isolation() -> None:
    """Tenant B's grants are invisible to tenant A's service calls."""
    async with get_sessionmaker()() as session:
        tenant_a = await _seed_tenant(session, "ct-a")
    async with get_sessionmaker()() as session:
        tenant_b = await _seed_tenant(session, "ct-b")
    # keycloak_client_id is globally unique, so each tenant's agent
    # principal carries a distinct client-id handle (its principal_sub).
    await _register_principals(tenant_a, "sub-a")
    await _register_principals(tenant_b, "sub-b")

    service = AgentGrantService()
    grant_a = await service.grant(
        tenant_a, "admin-a", _grant_body(principal_sub="sub-a", op_pattern="*")
    )
    grant_b = await service.grant(
        tenant_b, "admin-b", _grant_body(principal_sub="sub-b", op_pattern="*")
    )

    a_grants = await service.list_(tenant_a)
    b_grants = await service.list_(tenant_b)

    # Each tenant sees exactly its own grant: two empty lists must not pass.
    assert {g.id for g in a_grants} == {grant_a.id}
    assert {g.id for g in b_grants} == {grant_b.id}


@pytest.mark.asyncio
async def test_cross_tenant_revoke_returns_false() -> None:
    """Revoking a grant from another tenant returns False (not 403)."""
    async with get_sessionmaker()() as session:
        tenant_a = await _seed_tenant(session, "cr-a")
    async with get_sessionmaker()() as session:
        tenant_b = await _seed_tenant(session, "cr-b")
    await _register_principals(tenant_a, "a-agent")

    service = AgentGrantService()
    body = _grant_body(principal_sub="a-agent")
    created = await service.grant(tenant_a, "admin-a", body)

    # tenant_b tries to revoke tenant_a's grant — must return False.
    result = await service.revoke(tenant_b, created.id)
    assert result is False

    # The original grant must still exist.
    fetched = await service.get(tenant_a, created.id)
    assert fetched is not None


# ---------------------------------------------------------------------------
# Validation errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_past_expires_at_rejected() -> None:
    """A past expires_at raises GrantValidationError."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-past")
    service = AgentGrantService()
    past = datetime.now(UTC) - timedelta(hours=1)
    body = _grant_body(expires_at=past)
    with pytest.raises(GrantValidationError, match="past"):
        await service.grant(tenant_id, "admin", body)


@pytest.mark.asyncio
async def test_invalid_target_scope_uuid_rejected() -> None:
    """A non-UUID non-wildcard target_scope raises GrantValidationError."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-scope")
    service = AgentGrantService()
    body = AgentGrantCreate(
        principal_sub="sub",
        op_pattern="*",
        verdict=GrantVerdict.AUTO_EXECUTE,
        target_scope="not-a-uuid",
    )
    with pytest.raises(GrantValidationError, match="not a valid UUID"):
        await service.grant(tenant_id, "admin", body)


@pytest.mark.asyncio
async def test_wildcard_and_none_target_scope_accepted() -> None:
    """target_scope=None and target_scope='*' are both valid (both → '*').

    The shared T3 (#1052) ``agent_permission`` model stores ``target_scope``
    NOT NULL with a ``'*'`` default, so an omitted/None target normalizes
    to the explicit any-target wildcard ``'*'`` (NULL and ``'*'`` mean the
    same thing; storing ``'*'`` keeps the uniqueness key total).
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-wild")
    await _register_principals(tenant_id, "sub")
    service = AgentGrantService()

    # Distinct op_patterns per case: None and "*" both normalize to "*",
    # so reusing one op_pattern would collide on uq_agent_permission_grant.
    for scope, op_pattern in ((None, "none.scope.*"), ("*", "star.scope.*")):
        body = AgentGrantCreate(
            principal_sub="sub",
            op_pattern=op_pattern,
            verdict=GrantVerdict.DENY,
            target_scope=scope,
        )
        created = await service.grant(tenant_id, "admin", body)
        assert created.target_scope == "*"


@pytest.mark.asyncio
async def test_uuid_target_scope_accepted() -> None:
    """A valid UUID string for target_scope is accepted."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-uuid")
    await _register_principals(tenant_id, "sub")
    service = AgentGrantService()
    target_uuid = str(uuid.uuid4())
    body = AgentGrantCreate(
        principal_sub="sub",
        op_pattern="vault.kv.*",
        verdict=GrantVerdict.NEEDS_APPROVAL,
        target_scope=target_uuid,
    )
    created = await service.grant(tenant_id, "admin", body)
    assert created.target_scope == target_uuid


@pytest.mark.asyncio
async def test_duplicate_grant_raises_validation_error() -> None:
    """A duplicate (principal, op_pattern, target_scope) grant fails cleanly.

    The grant is keyed by ``uq_agent_permission_grant`` (T3 #1052). A
    second identical grant must surface a :exc:`GrantValidationError`
    (422 at the boundary), not an unhandled IntegrityError → HTTP 500.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-dup")
    await _register_principals(tenant_id, "dup-agent")
    service = AgentGrantService()
    body = AgentGrantCreate(
        principal_sub="dup-agent",
        op_pattern="vault.kv.*",
        verdict=GrantVerdict.NEEDS_APPROVAL,
        target_scope="*",
    )
    await service.grant(tenant_id, "admin", body)
    with pytest.raises(GrantValidationError, match="already exists"):
        await service.grant(tenant_id, "admin", body)


@pytest.mark.asyncio
async def test_unregistered_principal_sub_rejected() -> None:
    """A grant for a sub that names no agent principal is rejected (#2489).

    Grants are consulted only for ``principal_kind=agent`` tokens, which
    belong to registered agent principals. A ``principal_sub`` matching no
    non-revoked ``AgentPrincipal.keycloak_client_id`` in the tenant can
    never be evaluated, so the create is refused with a message naming the
    enforcement scope (MCP ``-32602`` / REST 422 at the boundary).
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-unregistered")
    service = AgentGrantService()
    body = _grant_body(principal_sub="never-registered-sub", op_pattern="*")
    with pytest.raises(GrantValidationError, match="principal_kind=agent"):
        await service.grant(tenant_id, "admin", body)


@pytest.mark.asyncio
async def test_revoked_principal_sub_rejected() -> None:
    """A grant for a *revoked* agent principal is rejected (#2489).

    A pulled kill switch means the principal can no longer mint tokens, so
    a fresh grant for it would be inert — refuse it, naming the reason.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "val-revoked")
    async with get_sessionmaker()() as session:
        session.add(
            AgentPrincipal(
                tenant_id=tenant_id,
                name="dead-bot",
                keycloak_client_id="agent:dead-bot",
                keycloak_internal_id=str(uuid.uuid4()),
                owner_sub="seed-owner",
                created_by_sub="seed-owner",
                revoked=True,
            )
        )
        await session.commit()
    service = AgentGrantService()
    body = _grant_body(principal_sub="agent:dead-bot", op_pattern="*")
    with pytest.raises(GrantValidationError, match="reason=revoked"):
        await service.grant(tenant_id, "admin", body)


# ---------------------------------------------------------------------------
# user-agent principal — grant on a bare user sub (#3795)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_agent_principal_kind_skips_registry_check() -> None:
    """``principal_kind=user-agent`` accepts an unregistered user sub (#3795).

    A human user authenticating with ``principal_kind=agent`` through a public
    client has no ``AgentPrincipal`` row, so the default (AGENT) registry
    check would reject a grant keyed on their sub. The explicit user-agent
    flag skips that check and stores the row on the bare sub.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "user-agent-ok")
    service = AgentGrantService()
    user_sub = "abcdef00-0000-0000-0000-0000000000ff"
    body = _grant_body(
        principal_sub=user_sub,
        op_pattern="vault.*",
        verdict=GrantVerdict.DENY,
        principal_kind=GrantPrincipalKind.USER_AGENT,
    )
    entry = await service.grant(tenant_id, "admin", body)
    assert entry.principal_sub == user_sub
    assert entry.verdict == GrantVerdict.DENY.value
    # Visible on the tenant-scoped list, keyed on the raw sub.
    listed = await service.list_(tenant_id, principal_sub=user_sub)
    assert len(listed) == 1


@pytest.mark.asyncio
async def test_agent_kind_default_still_requires_registration() -> None:
    """The default (AGENT) path still rejects an unregistered sub (#2489 kept).

    Only the explicit user-agent flag relaxes the registry check; the default
    behaviour is unchanged, so a typo'd agent sub is still caught.
    """
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "user-agent-default")
    service = AgentGrantService()
    body = _grant_body(
        principal_sub="abcdef00-0000-0000-0000-0000000000ff",
        op_pattern="vault.*",
        verdict=GrantVerdict.DENY,
        # principal_kind defaults to AGENT.
    )
    with pytest.raises(GrantValidationError, match="principal_kind=agent"):
        await service.grant(tenant_id, "admin", body)


# ---------------------------------------------------------------------------
# Multiple grants — list filtering + pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_multiple_principals() -> None:
    """list_ without principal_sub returns all grants; with it filters."""
    async with get_sessionmaker()() as session:
        tenant_id = await _seed_tenant(session, "multi-list")
    await _register_principals(tenant_id, "p1", "p2")
    service = AgentGrantService()

    await service.grant(tenant_id, "admin", _grant_body(principal_sub="p1"))
    await service.grant(tenant_id, "admin", _grant_body(principal_sub="p2"))

    all_grants = await service.list_(tenant_id)
    assert len(all_grants) >= 2

    p1_only = await service.list_(tenant_id, principal_sub="p1")
    assert all(g.principal_sub == "p1" for g in p1_only)

    p2_only = await service.list_(tenant_id, principal_sub="p2")
    assert all(g.principal_sub == "p2" for g in p2_only)
