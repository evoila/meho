# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A run approval is approved by a person whom the one approve rule allows.

The rule is asked for the highest level in force of the list's entries.
An entry that names a target is checked with that target, so its "high
risk" mark counts: when the request is asked for and when a person
approves it.
"""

from __future__ import annotations

import pytest
from sqlalchemy import update

from meho_backplane.auth.operator import PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Target
from meho_backplane.operations.run_approval_schemas import RunApprovalCreate, RunApprovalEntry
from meho_backplane.operations.run_approvals import (
    RunApprovalGroupError,
    RunApprovalService,
    RunApprovalValidationError,
)
from tests._confirmed_facts import confirmed_facts
from tests.test_run_approvals import (
    _CONNECTOR,
    _DANGEROUS_OP,
    _RUN,
    _descriptors,
    _known_person_behind,
    _operator,
    _person,
    _settings_env,
    _target,
)

__all__ = ["_descriptors", "_known_person_behind", "_settings_env"]

_RIGHTS_OP = "POST:/vcenter/vm/{vm}/permissions"


async def _seed_rights_op() -> None:
    """A ``dangerous`` change that changes rights: a high-risk target raises it to destructive."""
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                product="vmware",
                version="9.0",
                impl_id="vmware-rest",
                op_id=_RIGHTS_OP,
                method="POST",
                source_kind="ingested",
                safety_level="dangerous",
                requires_approval=False,
                parameter_schema={},
                tenant_id=None,
                **{**confirmed_facts("POST"), "changes_rights": True},
            )
        )
        await session.commit()


async def _mark_high_risk(target: Target) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(Target)
            .where(Target.id == target.id)
            .values(high_risk=True, high_risk_source="admin")
        )
        await session.commit()


def _ask(*entries: RunApprovalEntry) -> RunApprovalCreate:
    return RunApprovalCreate(work_ref=_RUN, entries=list(entries), reason="one run")


@pytest.mark.asyncio
async def test_an_operator_approves_a_run_with_a_dangerous_entry() -> None:
    service = RunApprovalService()
    entry = RunApprovalEntry(connector_id=_CONNECTOR, op_id=_DANGEROUS_OP)
    read = await service.request(_operator(), _ask(entry))
    approved = await service.approve(_person(), read.id)
    assert approved.status == "approved"


@pytest.mark.asyncio
async def test_a_run_whose_target_now_makes_an_entry_destructive_needs_an_admin() -> None:
    await _seed_rights_op()
    target = await _target("rights-box-01")
    service = RunApprovalService()
    entry = RunApprovalEntry(connector_id=_CONNECTOR, op_id=_RIGHTS_OP, target_id=target.id)
    read = await service.request(_operator(), _ask(entry))
    await _mark_high_risk(target)
    with pytest.raises(RunApprovalGroupError) as refused:
        await service.approve(_person(), read.id)
    assert "destructive" in refused.value.message
    assert "Only an Admin or a Platform Admin may approve it" in refused.value.message
    admin = _operator(sub="admin-approver", kind=PrincipalKind.USER, role=TenantRole.TENANT_ADMIN)
    approved = await service.approve(admin, read.id)
    assert approved.status == "approved"


@pytest.mark.asyncio
async def test_a_request_listing_a_call_destructive_on_its_named_target_is_refused() -> None:
    await _seed_rights_op()
    target = await _target("rights-box-02")
    await _mark_high_risk(target)
    entry = RunApprovalEntry(connector_id=_CONNECTOR, op_id=_RIGHTS_OP, target_id=target.id)
    with pytest.raises(RunApprovalValidationError, match="destructive on this target"):
        await RunApprovalService().request(_operator(), _ask(entry))


@pytest.mark.asyncio
async def test_the_same_entry_without_the_mark_can_be_asked_for() -> None:
    await _seed_rights_op()
    target = await _target("rights-box-03")
    entry = RunApprovalEntry(connector_id=_CONNECTOR, op_id=_RIGHTS_OP, target_id=target.id)
    read = await RunApprovalService().request(_operator(), _ask(entry))
    assert read.status == "pending"
