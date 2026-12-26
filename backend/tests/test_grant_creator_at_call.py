# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A standing grant covers a call only while its maker could approve the call now.

At each call MEHO asks again, for the person who made the grant:

* is the person blocked, in the tenant of the grant or in every tenant (a
  block in another tenant does not count, and a block list that cannot be
  read runs nothing);
* which role does the person have now, read from a fake Keycloak (respx): a
  lower group, no group, gone or turned off; never higher than the role
  stored at the create; no cover when the read fails;
* may that role approve a call at the level in force now, under the policy
  files stored now, and does it reach the role the operation needs.

A block of the person revokes the grants they made, in the scope of the block
and in the transaction of the block, however many there are. A blocked person
makes no grant, and nobody does when the block list cannot be read.

A grant from before migration ``0223`` has no stored role: it covers nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy import event, func, select, update

from meho_backplane.auth import principal_block
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.principal_block import (
    PrincipalBlockUnavailableError,
    PrincipalBlockWriteError,
    block_principal,
    reset_block_cache,
    unblock_principal,
)
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import (
    AuditLog,
    PermissionVerdict,
    PrincipalBlock,
    ServicePrincipalGrant,
)
from meho_backplane.operations import approver_role_now, grant_creator, role_floors
from meho_backplane.operations.grant_creator import (
    BLOCKED_CREATOR_REASON,
    creator_wait_note,
    no_cover_wait_note,
)
from meho_backplane.operations.service_grant_schemas import ServiceGrantCreate
from meho_backplane.operations.service_grants import (
    GrantCreatorBlockedError,
    ServicePrincipalGrantService,
)
from meho_backplane.settings import get_settings
from tests.test_run_approval_role_now import (
    _PERSON,
    _forget_answers,
    _keycloak,
    _keycloak_on,
    _person,
    _role_group,
)
from tests.test_run_approvals import (
    _CONNECTOR,
    _DANGEROUS_ADMIN,
    _PRINCIPAL,
    _TENANT_A,
    _TENANT_B,
    _WRITE_OP,
    _descriptor,
    _operator,
    _raise_stored_level,
    _seed_descriptor,
    _store_policy,
    _verdict,
)

_RUNS = PermissionVerdict.AUTO_EXECUTE
_WAITS = PermissionVerdict.NEEDS_APPROVAL


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    structlog.contextvars.clear_contextvars()
    reset_block_cache()
    _forget_answers()
    yield
    _forget_answers()
    reset_block_cache()
    structlog.contextvars.clear_contextvars()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
async def _stored_operation(_settings_env: None) -> None:
    await _seed_descriptor(_WRITE_OP)


async def _make_grant(
    role: TenantRole = TenantRole.TENANT_ADMIN, *, platform_admin: bool = False
) -> uuid.UUID:
    """The grant, made by the person through the service, as a route makes it."""
    (entry,) = await ServicePrincipalGrantService().create(
        _TENANT_A,
        _PERSON,
        ServiceGrantCreate(
            principal_sub=_PRINCIPAL,
            op_id=_WRITE_OP,
            connector_id=_CONNECTOR,
            reason="unattended build",
        ),
        creator_role=role,
        creator_platform_admin=platform_admin,
    )
    return entry.id


async def _store_grant(tenant_id: uuid.UUID = _TENANT_A, **values: Any) -> uuid.UUID:
    """A grant row written straight to the table."""
    row = ServicePrincipalGrant(
        **{
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "principal_sub": _PRINCIPAL,
            "op_id": _WRITE_OP,
            "connector_id": _CONNECTOR,
            "reason": "unattended build",
            "created_by_sub": _PERSON,
            "creator_role": "Admin",
            **values,
        }
    )
    grant_id = row.id
    async with get_sessionmaker()() as session:
        session.add(row)
        await session.commit()
    return grant_id


async def _grant(grant_id: uuid.UUID) -> ServicePrincipalGrant:
    async with get_sessionmaker()() as session:
        row = await session.get(ServicePrincipalGrant, grant_id)
    assert row is not None
    return row


async def _audit(**payload: Any) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(AuditLog))).all()
    return [row for row in rows if all(row.payload.get(k) == v for k, v in payload.items())]


async def _store_block(scope: uuid.UUID | None) -> None:
    """A block row with no revoke, as when a grant row was missed or restored."""
    async with get_sessionmaker()() as session:
        session.add(
            PrincipalBlock(
                sub=_PERSON,
                scope="*" if scope is None else str(scope),
                tenant_id=scope,
                reason="left the team",
                blocked_by_sub="admin-blocker",
                blocked_at=datetime.now(UTC),
            )
        )
        await session.commit()


def _blocker(*, platform_admin: bool = False) -> Operator:
    return _operator(
        sub="admin-blocker", kind=PrincipalKind.USER, role=TenantRole.TENANT_ADMIN
    ).model_copy(update={"platform_admin": platform_admin})


# --- the role of now ---------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "platform_admin", "stored"),
    [
        (TenantRole.OPERATOR, False, "Operator"),
        (TenantRole.TENANT_ADMIN, False, "Admin"),
        (TenantRole.TENANT_ADMIN, True, "Platform Admin"),
    ],
)
async def test_the_create_stores_the_role_and_the_use_names_it(
    role: TenantRole, platform_admin: bool, stored: str
) -> None:
    grant_id = await _make_grant(role, platform_admin=platform_admin)

    assert (await _grant(grant_id)).creator_role == stored
    assert (await _verdict(None))[0] is _RUNS
    (use,) = await _audit(grant_id=str(grant_id), decision="auto-approved")
    assert use.payload["created_by_sub"] == _PERSON
    assert use.payload["creator_role_at_call"] == stored
    assert use.payload["creator_role_source"] == "stored"


async def test_the_same_group_covers_and_the_use_says_the_role_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant_id = await _make_grant()
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group("Admins")])
        assert (await _verdict(None))[0] is _RUNS
    (use,) = await _audit(grant_id=str(grant_id), decision="auto-approved")
    assert use.payload["creator_role_source"] == "realm"


@pytest.mark.parametrize(
    ("groups", "state"),
    [
        ([], "here"),
        (["Admins"], "gone"),
        (["Admins"], "turned-off"),
        (["Admins", "Operators"], "here"),
    ],
    ids=["no-group", "gone", "turned-off", "two-groups"],
)
async def test_a_maker_with_no_role_now_covers_nothing(
    monkeypatch: pytest.MonkeyPatch, groups: list[str], state: str
) -> None:
    grant_id = await _make_grant()
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group(name) for name in groups], state=state)
        verdict, reason = await _verdict(None)
    assert verdict is _WAITS
    assert no_cover_wait_note(grant_id) in (reason or "")
    assert await _audit(grant_id=str(grant_id), decision="auto-approved") == []


async def test_a_maker_who_is_a_reader_now_covers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    grant_id = await _make_grant()
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group("Readers")])
        verdict, reason = await _verdict(None)
    assert verdict is _WAITS
    assert creator_wait_note(grant_id, "caution") in (reason or "")


async def test_a_role_that_went_up_after_the_create_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Operator made the grant and is an Admin now: the grant keeps the Operator's rights."""
    grant_id = await _make_grant(TenantRole.OPERATOR)
    await _store_policy(_DANGEROUS_ADMIN)
    await _raise_stored_level(_WRITE_OP, "dangerous")
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group("Admins")])
        verdict, reason = await _verdict(None, descriptor=_descriptor(safety_level="dangerous"))
    assert verdict is _WAITS
    assert creator_wait_note(grant_id, "dangerous") in (reason or "")


_FAILED_READS = [
    pytest.param({"return_value": httpx.Response(500)}, id="error"),
    pytest.param({"return_value": httpx.Response(403)}, id="refused"),
    pytest.param({"side_effect": httpx.ReadTimeout("too slow")}, id="too-slow"),
    pytest.param({"return_value": httpx.Response(200, text="<html>")}, id="not-json"),
    pytest.param({"return_value": httpx.Response(200, json={"a": 1})}, id="wrong-shape"),
]


@pytest.mark.parametrize("answer", _FAILED_READS)
async def test_a_failed_read_covers_nothing(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> None:
    """The stored role does not count while Keycloak gives no good answer."""
    grant_id = await _make_grant()
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, []).mock(**answer)
        verdict, reason = await _verdict(None)
    assert verdict is _WAITS
    assert no_cover_wait_note(grant_id) in (reason or "")
    assert await _audit(grant_id=str(grant_id), decision="auto-approved") == []


async def test_an_older_answer_does_not_count_after_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant_id = await _make_grant()
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        groups = _person(router, [_role_group("Admins")])
        assert (await _verdict(None))[0] is _RUNS

        monkeypatch.setattr(approver_role_now, "_KEEP_S", 0.0)
        monkeypatch.setattr(approver_role_now, "_KEEP_FAILED_S", 0.0)
        groups.mock(return_value=httpx.Response(500))
        verdict, reason = await _verdict(None)
        assert verdict is _WAITS
        assert no_cover_wait_note(grant_id) in (reason or "")

        # Keycloak answers again: the same grant covers the call again.
        _person(router, [_role_group("Admins")])
        assert (await _verdict(None))[0] is _RUNS


@pytest.mark.parametrize("stored", ["", "admin", "nobody"])
async def test_a_stored_role_that_is_not_known_covers_nothing(stored: str) -> None:
    await _store_grant(creator_role=stored)
    assert (await _verdict(None))[0] is _WAITS


@pytest.mark.parametrize("realm", ["off", "Operators", "Admins"])
async def test_a_grant_with_no_stored_role_covers_nothing(
    monkeypatch: pytest.MonkeyPatch, realm: str
) -> None:
    """Its maker may have had a lower role then: a role of now does not count."""
    grant_id = await _store_grant(creator_role=None)
    if realm != "off":
        _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group("Admins" if realm == "off" else realm)])
        verdict, reason = await _verdict(None)
    assert verdict is _WAITS
    assert no_cover_wait_note(grant_id) in (reason or "")


async def test_the_maker_must_still_have_the_role_the_operation_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approve rule lets an Operator approve ``caution``; this operation needs an Admin."""
    monkeypatch.setitem(role_floors._FLOORS, _WRITE_OP, TenantRole.TENANT_ADMIN)
    await _make_grant()
    service = _operator(role=TenantRole.TENANT_ADMIN)
    _keycloak_on(monkeypatch)
    with _keycloak() as router:
        _person(router, [_role_group("Admins")])
        assert (await _verdict(None, operator=service))[0] is _RUNS
        _forget_answers()
        _person(router, [_role_group("Operators")])
        assert (await _verdict(None, operator=service))[0] is _WAITS


# --- the level and the policy of now -----------------------------------------


async def test_a_level_raised_after_the_create_is_asked_again() -> None:
    grant_id = await _make_grant(TenantRole.OPERATOR)
    await _store_policy(_DANGEROUS_ADMIN)
    assert (await _verdict(None))[0] is _RUNS

    await _raise_stored_level(_WRITE_OP, "dangerous")
    verdict, reason = await _verdict(None, descriptor=_descriptor(safety_level="dangerous"))

    assert verdict is _WAITS
    assert creator_wait_note(grant_id, "dangerous") in (reason or "")


async def test_a_level_raised_to_destructive_always_waits() -> None:
    await _make_grant()
    await _raise_stored_level(_WRITE_OP, "destructive")
    raised = _descriptor(safety_level="destructive")
    assert (await _verdict(None, descriptor=raised))[0] is _WAITS


@pytest.mark.parametrize(
    ("role", "expected"), [(TenantRole.OPERATOR, _WAITS), (TenantRole.TENANT_ADMIN, _RUNS)]
)
async def test_a_policy_made_stricter_after_the_create_counts(
    role: TenantRole, expected: PermissionVerdict
) -> None:
    await _make_grant(role)
    assert (await _verdict(None))[0] is _RUNS

    await _store_policy("policy: v1\napprovals:\n  levels:\n    caution: Admin\n")

    assert (await _verdict(None))[0] is expected


async def test_the_preview_gives_the_same_answer_and_records_no_use() -> None:
    grant_id = await _make_grant()
    assert (await _verdict(None, decide_only=True))[0] is _RUNS
    await _store_block(_TENANT_A)
    assert (await _verdict(None, decide_only=True))[0] is _WAITS
    assert await _audit(grant_id=str(grant_id), decision="auto-approved") == []


# --- the block, at the call --------------------------------------------------


@pytest.mark.parametrize("scope", [_TENANT_A, None], ids=["its-tenant", "every-tenant"])
async def test_a_blocked_maker_covers_nothing_and_the_reason_does_not_say_why(
    scope: uuid.UUID | None,
) -> None:
    grant_id = await _make_grant()
    # This process holds a copy of the list from before the block.
    assert (await _verdict(None))[0] is _RUNS
    await _store_block(scope)

    verdict, reason = await _verdict(None)

    assert verdict is _WAITS
    assert no_cover_wait_note(grant_id) in (reason or "")
    assert "blocked" not in (reason or "")


async def test_a_block_in_another_tenant_does_not_end_the_cover() -> None:
    await _make_grant()
    await _store_block(_TENANT_B)
    assert (await _verdict(None))[0] is _RUNS


async def test_a_block_list_that_cannot_be_read_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant_id = await _make_grant()

    async def _broken(_sessionmaker: Any) -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(principal_block, "_load_entries", _broken)
    with pytest.raises(PrincipalBlockUnavailableError):
        await _verdict(None)
    assert await _audit(grant_id=str(grant_id), decision="auto-approved") == []


# --- the block revokes the grants --------------------------------------------


@pytest.mark.parametrize("platform_admin", [False, True], ids=["tenant-admin", "platform-admin"])
async def test_a_block_revokes_the_live_grants_in_its_scope(platform_admin: bool) -> None:
    now = datetime.now(UTC)
    live = await _store_grant(op_id="POST:/live", expires_at=now + timedelta(hours=1))
    no_end = await _store_grant(op_id="POST:/no-end")
    expired = await _store_grant(op_id="POST:/expired", expires_at=now - timedelta(hours=1))
    other_person = await _store_grant(op_id="POST:/other", created_by_sub="other-person")
    revoked = await _store_grant(op_id="POST:/revoked", revoked_at=now, revoked_by_sub="a-person")
    other_tenant = await _store_grant(_TENANT_B, op_id="POST:/live")

    await block_principal(_blocker(platform_admin=platform_admin), _PERSON, "left the team")

    ended = {live: _TENANT_A, no_end: _TENANT_A}
    if platform_admin:
        ended[other_tenant] = _TENANT_B
    for grant_id in ended:
        row = await _grant(grant_id)
        assert row.revoked_at is not None
        assert row.revoked_by_sub == "admin-blocker"
        assert row.revoked_reason == BLOCKED_CREATOR_REASON
    for grant_id in {expired, other_person, other_tenant} - set(ended):
        assert (await _grant(grant_id)).revoked_at is None
    assert (await _grant(revoked)).revoked_by_sub == "a-person"
    audit = await _audit(op_id="service_grant.revoke")
    assert {(r.payload["grant_id"], r.tenant_id, r.operator_sub) for r in audit} == {
        (str(grant_id), tenant_id, "admin-blocker") for grant_id, tenant_id in ended.items()
    }
    # The block's own reason is for admins; the grant and its audit row do not repeat it.
    assert all("left the team" not in str(row.payload) for row in audit)


async def test_a_block_revokes_more_grants_than_one_statement_can_name() -> None:
    """A person with very many grants can still be blocked.

    PostgreSQL and SQLite limit the values of one statement. So no statement
    about the grants may have a value for each grant.
    """
    many = 1_100
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        session.add_all(
            ServicePrincipalGrant(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                principal_sub=_PRINCIPAL,
                op_id=f"POST:/many/{number}",
                connector_id=_CONNECTOR,
                reason="unattended build",
                created_by_sub=_PERSON,
                creator_role="Admin",
                created_at=now,
            )
            for tenant_id, count in ((_TENANT_A, many), (_TENANT_B, 1))
            for number in range(count)
        )
        await session.commit()

    most_values = 0

    def _count(_conn: Any, _cursor: Any, statement: str, values: Any, *_rest: Any) -> None:
        nonlocal most_values
        if "service_principal_grant" in statement:
            most_values = max(most_values, len(values))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", _count)
    try:
        await block_principal(_blocker(), _PERSON, "left the team")
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    assert 0 < most_values < 20
    async with get_sessionmaker()() as session:
        live = select(ServicePrincipalGrant.tenant_id).where(
            ServicePrincipalGrant.revoked_at.is_(None)
        )
        assert (await session.scalars(live)).all() == [_TENANT_B]
        assert await session.scalar(select(func.count()).select_from(PrincipalBlock)) == 1
    audit = await _audit(op_id="service_grant.revoke")
    assert len({row.payload["grant_id"] for row in audit}) == len(audit) == many
    assert {row.tenant_id for row in audit} == {_TENANT_A}


async def test_the_audit_row_of_a_revoke_describes_the_grant() -> None:
    target_id = uuid.uuid4()
    on_target = await _store_grant(op_id="POST:/on-target", target_id=target_id)
    everywhere = await _store_grant(op_id="POST:/everywhere")

    await block_principal(_blocker(), _PERSON, "left the team")

    for grant_id, op_id, target in (
        (on_target, "POST:/on-target", str(target_id)),
        (everywhere, "POST:/everywhere", None),
    ):
        (row,) = await _audit(op_id="service_grant.revoke", grant_id=str(grant_id))
        assert row.payload["principal_sub"] == _PRINCIPAL
        assert row.payload["granted_op_id"] == op_id
        assert row.payload["connector_id"] == _CONNECTOR
        assert row.payload["target_id"] == target
        assert row.payload["created_by_sub"] == _PERSON


async def test_the_grant_stays_revoked_after_the_unblock() -> None:
    await _make_grant()
    await block_principal(_blocker(), _PERSON, "left the team")
    await unblock_principal(_blocker(), _PERSON)
    assert (await _verdict(None))[0] is _WAITS

    # The key is free again: a person makes a new grant with no extra step.
    await _make_grant()
    assert (await _verdict(None))[0] is _RUNS


async def test_a_revoke_that_fails_stores_no_block(monkeypatch: pytest.MonkeyPatch) -> None:
    grant_id = await _make_grant()

    async def _then_fail(*args: Any) -> int:
        await revoke_all(*args)
        raise RuntimeError("the write broke")

    revoke_all = grant_creator.end_for_blocked_creator
    monkeypatch.setattr(grant_creator, "end_for_blocked_creator", _then_fail)
    with pytest.raises(PrincipalBlockWriteError):
        await block_principal(_blocker(), _PERSON, "left the team")

    assert (await _grant(grant_id)).revoked_at is None
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(PrincipalBlock))).all() == []
    assert await _audit(op_id="service_grant.revoke") == []


# --- the create --------------------------------------------------------------


async def test_a_blocked_person_makes_no_grant() -> None:
    await _store_block(_TENANT_A)
    with pytest.raises(GrantCreatorBlockedError):
        await _make_grant()
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(ServicePrincipalGrant))).all() == []


async def test_a_block_list_that_cannot_be_read_makes_no_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _broken(_sessionmaker: Any) -> Any:
        raise RuntimeError("no database")

    with monkeypatch.context() as patched:
        patched.setattr(principal_block, "_load_entries", _broken)
        with pytest.raises(PrincipalBlockUnavailableError):
            await _make_grant()
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(ServicePrincipalGrant))).all() == []


async def test_a_person_blocked_in_another_tenant_makes_a_grant() -> None:
    await _store_block(_TENANT_B)
    await _make_grant()
    assert (await _verdict(None))[0] is _RUNS


async def test_a_grant_of_the_other_tenant_never_covers() -> None:
    """The same login, operation and connector in tenant B: the call in tenant A waits."""
    grant_id = await _store_grant(_TENANT_B)
    verdict, reason = await _verdict(None)
    assert verdict is _WAITS
    assert str(grant_id) not in (reason or "")
    async with get_sessionmaker()() as session:
        await session.execute(
            update(ServicePrincipalGrant)
            .where(ServicePrincipalGrant.id == grant_id)
            .values(tenant_id=_TENANT_A)
        )
        await session.commit()
    assert (await _verdict(None))[0] is _RUNS
