# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A step of an approved run goes ahead only on the recorded target of the request.

A person approves a run of a made-up multi-step operation on one target.
Then a service login runs a step on the card through the step gate
(:func:`~meho_backplane.operations.composite.enforce_subop_policy`) and as a
child call (:func:`~meho_backplane.operations.run_step_rules.run_step_wait_reason`):

* on the recorded target, the step goes ahead under the approval;
* on another target, on the recorded target after its connection settings
  changed, on a target of the same name in another tenant, or with no
  target, the step waits for its own approval, and its stored reason names
  the rule ``not_on_the_recorded_target``;
* a run approved with no target covers a step with no target only;
* when the run re-enters a recorded parent, a step still goes ahead only on
  the target the person approved on the request, not a different parent target
  or a broken target record.

All names and values are made up.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import update

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, PermissionVerdict, Target
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.operations.approval_queue import approve_request, create_pending_request
from meho_backplane.operations.approval_resume_checks import (
    BROKEN,
    recorded_request_target,
    target_hash_of,
)
from meho_backplane.operations.approved_run_rights import bind_approved_run
from meho_backplane.operations.composite import approved_run_var, enforce_subop_policy
from meho_backplane.operations.run_step_rules import WAIT_REASON_PREFIX, run_step_wait_reason
from tests._run_after_approval_helpers import as_the_asker
from tests.test_run_steps_on_the_card import (
    _CONNECTOR,
    _PARAMS,
    _RUN,
    _STEPS,
    _TENANT,
    _assert_waits_with_rule,
    _child_row,
    _env,
    _person,
    _service,
    _store_row,
)

#: The fixture of the shared module, used here by name.
__all__ = ["_env"]

_STEP = _STEPS["caution"]
_RULE = "not_on_the_recorded_target"
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-0000000079a2")


async def _target(name: str, tenant_id: uuid.UUID = _TENANT) -> Target:
    async with get_sessionmaker()() as session:
        target = Target(
            tenant_id=tenant_id,
            name=name,
            aliases=[],
            product="vault",
            host=f"{name}.test.invalid",
            port=8200,
            fqdn=None,
            secret_ref=None,
            auth_model="shared_service_account",
            vpn_required=False,
            extras={},
            fingerprint={"version": "1.x"},
        )
        session.add(target)
        await session.commit()
        await session.refresh(target)
        session.expunge(target)
        return target


async def _approved_run_on(target: Target | None) -> ApprovalRequest:
    """A run of :data:`_RUN` on *target* that an Admin approved at ``dangerous``."""
    async with get_sessionmaker()() as session:
        request = await create_pending_request(
            session,
            operator=_person("card-requester", TenantRole.OPERATOR),
            connector_id=_CONNECTOR,
            op_id=_RUN,
            target=target,
            params=_PARAMS,
            params_hash=compute_params_hash(_PARAMS),
            proposed_effect={"safety_level": "dangerous", "registered_level": "dangerous"},
        )
        await session.commit()
        request_id = request.id
    async with get_sessionmaker()() as session:
        await approve_request(
            session,
            request_id,
            operator=_person("card-approver-admin", TenantRole.TENANT_ADMIN),
            params=_PARAMS,
        )
        await session.commit()
        found = await session.get(ApprovalRequest, request_id)
    assert found is not None
    assert found.status == "approved"
    return found


async def _step_on(run: ApprovalRequest, target: Any, parent: dict[str, Any] | None = None) -> Any:
    """Run :data:`_STEP` on *target* as a step of the approved *run*, through the step gate."""
    token = approved_run_var.set(True)
    try:
        with bind_approved_run(run, parent=parent):
            return await as_the_asker(
                enforce_subop_policy,
                operator=_service(),
                connector_id=_CONNECTOR,
                op_id=_STEP,
                safety_level="caution",
                requires_approval=False,
                target=target,
                params={"step": _STEP},
            )
    finally:
        approved_run_var.reset(token)


async def _assert_waits(result: Any) -> None:
    assert result is not None
    assert result.status == "awaiting_approval"
    await _assert_waits_with_rule(_STEP, _RULE)


@pytest.fixture(autouse=True)
async def _step_row() -> None:
    await _store_row(_STEP, "caution")


async def test_a_step_on_the_recorded_target_goes_ahead() -> None:
    recorded = await _target("demo-a")
    run = await _approved_run_on(recorded)

    assert await _step_on(run, recorded) is None


async def test_a_step_on_another_target_waits_for_its_own_approval() -> None:
    run = await _approved_run_on(await _target("demo-a"))

    await _assert_waits(await _step_on(run, await _target("demo-b")))


async def test_a_step_on_the_recorded_target_with_changed_settings_waits() -> None:
    recorded = await _target("demo-a")
    run = await _approved_run_on(recorded)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(Target).where(Target.id == recorded.id).values(host="demo-moved.test.invalid")
        )
    recorded.host = "demo-moved.test.invalid"

    await _assert_waits(await _step_on(run, recorded))


async def test_a_step_on_a_same_named_target_of_another_tenant_waits() -> None:
    run = await _approved_run_on(await _target("demo-a"))

    await _assert_waits(await _step_on(run, await _target("demo-a", _OTHER_TENANT)))


async def test_a_step_with_no_target_in_a_run_on_a_target_waits() -> None:
    run = await _approved_run_on(await _target("demo-a"))

    await _assert_waits(await _step_on(run, None))


async def test_a_run_with_no_target_covers_only_a_step_with_no_target() -> None:
    run = await _approved_run_on(None)

    assert await _step_on(run, None) is None
    await _assert_waits(await _step_on(run, await _target("demo-a")))


async def test_a_re_entered_parent_target_does_not_cover_steps_on_another_target() -> None:
    step_target = await _target("demo-a")
    parent_target = await _target("demo-p")
    run = await _approved_run_on(step_target)
    parent = {
        "op_id": _RUN,
        "params": _PARAMS,
        "target": {
            "id": str(parent_target.id),
            "fqdn": None,
            "hash": target_hash_of(parent_target),
        },
    }

    assert await _step_on(run, step_target, parent) is None
    await _assert_waits(await _step_on(run, parent_target, parent))
    other_result = await _step_on(run, await _target("demo-b"), parent)
    assert other_result is not None
    assert other_result.status == "awaiting_approval"


async def test_broken_request_target_stops_step_even_when_parent_is_recorded() -> None:
    step_target = await _target("demo-a")
    parent_target = await _target("demo-p")
    run = await _approved_run_on(step_target)
    # Clear target_hash while keeping target_id so recorded_request_target parses as BROKEN.
    run.target_hash = None
    assert recorded_request_target(run) is BROKEN
    parent = {
        "op_id": _RUN,
        "params": _PARAMS,
        "target": {
            "id": str(parent_target.id),
            "fqdn": None,
            "hash": target_hash_of(parent_target),
        },
    }

    await _assert_waits(await _step_on(run, step_target, parent))
    parent_result = await _step_on(run, parent_target, parent)
    assert parent_result is not None
    assert parent_result.status == "awaiting_approval"


@pytest.mark.parametrize(("other", "why"), [(False, None), (True, _RULE)])
async def test_a_waiting_child_call_asks_the_same_rule(other: bool, why: str | None) -> None:
    recorded = await _target("demo-a")
    run = await _approved_run_on(recorded)
    target = await _target("demo-b") if other else recorded

    with bind_approved_run(run):
        answer = await run_step_wait_reason(
            PermissionVerdict.NEEDS_APPROVAL,
            None,
            [_child_row(_STEP, "caution")],
            _service(),
            target=target,
            connector_id=_CONNECTOR,
            params={},
        )

    assert answer == (None if why is None else f"{WAIT_REASON_PREFIX} ({why})")
