# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A change or a removal of a target is a change of rights inside MEHO.

A target's address and sign-in settings decide where MEHO sends its logins.
So ``targets.update`` and ``targets.remove`` declare ``changes_rights``, like
the operations that change grants. Their stored risk level stays as it is.

Both operations belong to ``targets-registry-1.x``, one of MEHO's own
connectors. So the level in force of both is ``destructive``, with the
high-risk mark on and off (the reason ``inside_meho``): it is the level a
change of rights inside MEHO gets. Then the request always waits, and only an
Admin or a Platform Admin approves it, never an Operator. No level goes down.

With the switch ``CUSTOM_POLICY`` on, the fixed rule ``target_rights_waits``
holds both: a call waits with the reason ``floor:target_rights_waits``, and
"approval off" for ``targets.update`` is refused with
``approval_off_fixed_rule``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.ops import (
    TARGETS_REGISTRY_CONNECTOR_ID,
    TARGETS_REMOVE_OP_ID,
    register_targets_registry_operations,
)
from meho_backplane.connectors.targets.update import (
    TARGETS_UPDATE_OP_ID,
    register_targets_update_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, EndpointDescriptor
from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations._validate import _fixed_rule_blocks_grants
from meho_backplane.operations.attribute_rules import LEVELS, facts_of
from meho_backplane.operations.composite import approved_run_var
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.operations.op_policy import OpPolicyEditError, apply_policy_edit
from meho_backplane.operations.run_step_rules import step_wait_reason_after_approval
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.approve_rule import may_approve
from meho_backplane.policy.level import LevelInForce, level_in_force
from meho_backplane.policy.meho_itself import MEHO_OWN_CONNECTORS
from meho_backplane.policy.model import AgentLimits, PolicyCells, decide
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests._sandbox_mode_helpers import turn_sandbox_mode_off, turn_sandbox_mode_on
from tests.approval_table import register_all_descriptors

from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._targets_helpers import _insert_target, _settings_env  # noqa: F401

_TARGET_OPS = (TARGETS_UPDATE_OP_ID, TARGETS_REMOVE_OP_ID)

#: The risk level each operation has in its code, before and after this change.
_CODE_LEVEL = {TARGETS_UPDATE_OP_ID: "dangerous", TARGETS_REMOVE_OP_ID: "dangerous"}

#: An admin let every agent call run up to the highest outer limit.
_ALL_RUN = PolicyCells("run", "run", "run", "run")
_HIGHEST_LIMITS = AgentLimits(personal_agent="dangerous", service_agent="dangerous")
_TENANT_ID = uuid.UUID(DEFAULT_TENANT_ID)

#: Both operations cannot be undone and have no preview with the "what else
#: is affected" block, so every call waits; the change of rights inside MEHO
#: then makes them ``destructive``.
_NO_BLOCK_REASONS = ("cannot_be_undone", "no_blast_radius_preview", "inside_meho")


@pytest_asyncio.fixture(autouse=True)
async def _registered(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    request.getfixturevalue("_settings_env")
    embedder = AsyncMock()
    embedder.encode_one.return_value = [0.1] * 384
    embedder.encode.return_value = [[0.1] * 384]
    embedder.dimension = 384
    await register_targets_registry_operations(embedding_service=embedder)
    await register_targets_update_operation(embedding_service=embedder)
    yield


async def _stored(op_id: str) -> EndpointDescriptor:
    async with get_sessionmaker()() as session:
        query = select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
        row = (await session.execute(query)).scalar_one()
        session.expunge(row)
    return row


@pytest.mark.parametrize("op_id", _TARGET_OPS)
async def test_the_declared_facts_say_changes_rights(op_id: str) -> None:
    row = await _stored(op_id)
    assert facts_of(row).changes_rights is True
    assert row.changes_rights is True
    assert row.safety_level == _CODE_LEVEL[op_id]
    assert row.requires_approval is True


@pytest.mark.parametrize("op_id", _TARGET_OPS)
async def test_with_the_mark_on_an_operators_agent_waits_and_only_an_admin_approves(
    op_id: str,
) -> None:
    assert not has_blast_radius_preview(op_id)
    answer = level_in_force(await _stored(op_id), high_risk=True, has_preview=False)
    assert answer == LevelInForce("destructive", _NO_BLOCK_REASONS, always_waits=True)

    waits = decide(
        answer.level,
        "personal_agent",
        "Operator",
        _ALL_RUN,
        _HIGHEST_LIMITS,
        None,
        None,
        always_waits=answer.always_waits,
    )
    assert (waits.answer, waits.rule) == ("wait", "model:destructive_waits")

    assert may_approve("Operator", answer.level, relation="own_agent").yes is False
    assert may_approve("Operator", answer.level, relation="any_agent").yes is False
    assert may_approve("Admin", answer.level, relation="any_agent").yes is True
    assert may_approve("Platform Admin", answer.level, relation="any_agent").yes is True


@pytest.mark.parametrize("op_id", _TARGET_OPS)
async def test_with_the_mark_off_the_level_is_the_one_of_a_change_of_rights(op_id: str) -> None:
    row = await _stored(op_id)
    answer = level_in_force(row, high_risk=False, has_preview=False)
    assert answer == level_in_force(row, high_risk=True, has_preview=False)
    assert answer == LevelInForce("destructive", _NO_BLOCK_REASONS, always_waits=True)
    assert LEVELS.index(answer.level) >= LEVELS.index(_CODE_LEVEL[op_id])


@pytest.mark.parametrize("op_id", _TARGET_OPS)
async def test_without_changes_rights_the_level_would_stay_the_code_level(op_id: str) -> None:
    """The raise comes from ``changes_rights`` alone: the test of the rule, taken out."""
    row = await _stored(op_id)
    row.changes_rights = False
    for high_risk in (False, True):
        assert level_in_force(row, high_risk=high_risk, has_preview=False) == LevelInForce(
            _CODE_LEVEL[op_id], _NO_BLOCK_REASONS[:2], always_waits=True
        )


def _custom_policy_on(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_sandbox_mode_off(monkeypatch)
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()


def _service_login() -> Operator:
    return Operator(
        sub="svc:target-keeper",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.SERVICE,
    )


@pytest.mark.parametrize("op_id", _TARGET_OPS)
async def test_with_the_switch_on_a_call_waits_by_target_rights_waits(
    monkeypatch: pytest.MonkeyPatch, op_id: str
) -> None:
    _custom_policy_on(monkeypatch)
    target = await _insert_target(
        tenant_id=_TENANT_ID, name=f"rights-{op_id}", product="ssh", host="203.0.113.7"
    )
    params = {"target_id": str(target.id)}
    caller = _service_login()

    call = await call_operation(
        caller,
        {"connector_id": TARGETS_REGISTRY_CONNECTOR_ID, "op_id": op_id, "params": params},
    )
    assert call["status"] == "awaiting_approval", call

    request_audit = await _request_audit_row(call)
    assert request_audit.path == "approval.request"
    assert "floor:target_rights_waits" in request_audit.payload["wait_reason"]

    token = approved_run_var.set(True)
    try:
        reason = await step_wait_reason_after_approval(
            [await _stored(op_id)],
            caller,
            target=None,
            connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
            params=params,
        )
    finally:
        approved_run_var.reset(token)
    assert reason is not None
    assert reason.endswith("(floor:target_rights_waits)")


async def _request_audit_row(call: dict[str, object]) -> AuditLog:
    """The ``approval.request`` audit row of the request a direct call made."""
    extras = call["extras"]
    assert isinstance(extras, dict)
    request_id = uuid.UUID(str(extras["approval_request_id"]))
    async with get_sessionmaker()() as session:
        request = await session.get(ApprovalRequest, request_id)
        assert request is not None
        assert request.request_audit_id is not None
        found = await session.get(AuditLog, request.request_audit_id)
    assert found is not None
    return found


async def test_with_the_switch_on_approval_off_for_targets_update_names_the_fixed_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _custom_policy_on(monkeypatch)
    platform_admin = Operator(
        sub="person-platform-admin",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
    )
    async with get_sessionmaker()() as session:
        with pytest.raises(OpPolicyEditError) as caught:
            await apply_policy_edit(
                session,
                row=await _stored(TARGETS_UPDATE_OP_ID),
                scope_tenant_id=None,
                operator=platform_admin,
                safety_level=None,
                requires_approval=False,
                reason="fixture: try to turn approval off",
                person_present=True,
                tighten_only=False,
                max_age_seconds=300,
            )

    assert caught.value.code == "approval_off_fixed_rule"
    assert "the fixed rule target_rights_waits holds" in str(caught.value)


async def test_in_sandbox_mode_only_the_removal_of_a_target_is_freed_from_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``CUSTOM_POLICY`` on, every other change of rights of MEHO's own connectors stays held.

    The operations come from the registry of built-in operations. Each one
    stays held also when it declares a delete sign: the exception names
    ``targets.remove`` alone.
    """
    from tests.cross.test_approval_table_snapshot import _use_built_in_settings

    _use_built_in_settings(monkeypatch)
    turn_sandbox_mode_on(monkeypatch)
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    try:
        descriptors = await register_all_descriptors()
    finally:
        clear_typed_op_snapshot()
    own = [
        d
        for d in descriptors
        if d.tenant_id is None
        and connector_id_of(d) in MEHO_OWN_CONNECTORS
        and facts_of(d).changes_rights
    ]
    (removal,) = [d for d in own if d.op_id == TARGETS_REMOVE_OP_ID]
    others = [d for d in own if d is not removal]
    assert others
    caller = _service_login()

    assert _fixed_rule_blocks_grants(caller, removal) is None
    freed = [d.op_id for d in others if _fixed_rule_blocks_grants(caller, d) is None]
    assert freed == []
    for descriptor in others:
        descriptor.hard_to_undo = "deletes"
        descriptor.tags = [*(descriptor.tags or []), "delete"]
    freed = [d.op_id for d in others if _fixed_rule_blocks_grants(caller, d) is None]
    assert freed == []
