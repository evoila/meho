# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each input of the one check of a call under an approval, through the real path.

A call is parked through the real dispatch, a person approves it with
``approve_request`` (or the REST approve route), and the run goes on through
the agent's own wait, ``resume_dispatch_after_approval`` or the re-run route.
Each test changes one input of
:func:`~meho_backplane.operations.approved_run_rights.may_go_ahead`:

* the operation: a call of another operation does not go ahead under the
  approval, unless it is the parent the request records;
* the params: a call with other params than the approved ones does not go ahead;
* the level: the person who approved must be one the policy lets approve
  both the card's level and the level of the call now;
* the recorded role: a decision with no recorded role is named in the
  answer of a re-run;
* once: the exact call that was used does not go ahead as a listed step.

The made-up operations and helpers are the ones of
``test_approved_run_level_in_force.py``. All names and values are made up.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.operations import dispatch, register_typed_operation
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.operations.approval_queue import resume_dispatch_after_approval
from meho_backplane.operations.approval_rerun import RERUN_AUDIT_PATH
from meho_backplane.operations.approved_run_rights import (
    CallUnderApproval,
    _approved_run_var,
    _claim,
    bind_approved_run,
    may_go_ahead,
)
from tests import test_approved_run_level_in_force as lv
from tests.test_agent_grant_required import _grant, _operator, _reset_state, stub_embedding_service
from tests.test_approved_run_level_in_force import _settings_env, client, op
from tests.test_level_rose_since_approval import _approve, _raise, _store_tenant_policy

#: The fixtures of the shared modules, used here by name.
__all__ = ["_reset_state", "_settings_env", "client", "op", "stub_embedding_service"]

_PARENT = "levelpack.thing.parent"
_PARENT_RUNS: list[str] = []


async def _parent(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    """An operation that calls the approval-marked operation as a call of its own."""
    del params
    _PARENT_RUNS.append(_PARENT)
    child = await dispatch(
        operator=operator,
        connector_id=lv._CONNECTOR,
        op_id=lv._OP,
        target=target,
        params=lv._PARAMS,
    )
    return {"child": child.status}


async def _register_parent(stub: AsyncMock) -> None:
    await register_typed_operation(
        product="levelpack",
        version="1.x",
        impl_id="levelpack",
        op_id=_PARENT,
        handler=_parent,
        summary="Made-up parent operation.",
        description="Calls the approval-marked operation.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        when_to_use=None,
        embedding_service=stub,
    )


@pytest.mark.usefixtures("op")
async def test_a_call_of_another_operation_does_not_go_ahead_under_the_approval(
    stub_embedding_service: AsyncMock,
) -> None:
    """The agent's wait sends its own call of the parent with the child's approval."""
    _PARENT_RUNS.clear()
    await _register_parent(stub_embedding_service)
    await _grant(lv._OP, "needs-approval")
    target = await lv._seed_target()
    first = await dispatch(
        operator=_operator(), connector_id=lv._CONNECTOR, op_id=_PARENT, target=target, params={}
    )
    assert first.status == "ok", first.error
    assert first.result == {"child": "awaiting_approval"}
    assert _PARENT_RUNS == [_PARENT]
    async with get_sessionmaker()() as session:
        (request,) = (await session.execute(select(ApprovalRequest))).scalars().all()
    assert request.op_id == lv._OP
    assert request.resume_parent is None
    await _approve(request.id, TenantRole.TENANT_ADMIN)

    from meho_backplane.agent.approval_wait import _resume_approved_or_already_resumed

    envelope = await _resume_approved_or_already_resumed(
        operator=_operator(),
        call_arguments={
            "connector_id": lv._CONNECTOR,
            "op_id": _PARENT,
            "params": {},
            "target": lv._TARGET,
        },
        awaiting_envelope={"op_id": _PARENT, "extras": {}},
        approval_request_id=request.id,
    )

    assert envelope["status"] == "denied", envelope
    assert "not the one the person approved" in envelope["error"]
    assert _PARENT_RUNS == [_PARENT]
    assert lv._RUNS == []


@pytest.mark.usefixtures("op")
async def test_a_resume_with_other_params_does_not_go_ahead() -> None:
    request_id = await lv._park(lv._person("person-1"))
    await lv._approve(request_id)

    result = await resume_dispatch_after_approval(
        operator=lv._person(lv._REVIEWER),
        request=await lv._request(request_id),
        params={"name": "thing-2"},
    )

    assert result.status == "denied", result
    assert "not the one the person approved" in str(result.error)
    assert lv._RUNS == []


@pytest.mark.usefixtures("op")
async def test_the_approver_is_checked_at_the_card_level_and_at_the_level_now() -> None:
    """An Admin approves a ``dangerous`` card; the call is ``caution`` when it runs.

    The entry "``caution``: Platform Admin" is stored after the approval: the
    call does not run.
    """
    await _grant(lv._OP, "needs-approval")
    await _raise(lv._OP, "dangerous")
    request_id = await lv._park(_operator())
    assert (await lv._request(request_id)).proposed_effect["safety_level"] == "dangerous"
    await _approve(request_id, TenantRole.TENANT_ADMIN)
    await _raise(lv._OP, "caution")
    await _store_tenant_policy("policy: v1\napprovals:\n  levels:\n    caution: Platform Admin\n")

    envelope = await lv._agent_wait(request_id)

    assert envelope["status"] == "denied", envelope
    assert "may not approve a 'caution' change by the policy now" in envelope["extras"]["reason"]
    assert lv._RUNS == []


@pytest.mark.usefixtures("op")
async def test_a_re_run_names_a_decision_with_no_recorded_role(
    client: tuple[httpx.AsyncClient, Any],
) -> None:
    ac, key = client
    lv._FAIL_FIRST.append(True)
    request_id = await lv._park(lv._person("person-1"))
    first = await ac.post(
        f"/api/v1/approvals/{request_id}/approve",
        json={"params": lv._PARAMS},
        headers=lv._headers(key, lv._REVIEWER),
    )
    assert first.status_code == 200, first.text
    assert len(lv._RUNS) == 1
    await _without_the_approver_role(request_id)

    response = await ac.post(
        f"/api/v1/approvals/{request_id}/rerun", json={}, headers=lv._headers(key, "person-1")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith("approval_rerun_needs_new_approval")
    assert "does not record the role of the person who approved it" in response.json()["detail"]
    assert len(lv._RUNS) == 1
    assert (await _rerun_row(request_id)).payload["refusal"] == "approver_role_not_recorded"


async def _without_the_approver_role(request_id: uuid.UUID) -> None:
    """The decision audit row of the request records no role of the person who approved."""
    async with get_sessionmaker()() as session, session.begin():
        rows = await session.execute(select(AuditLog).where(AuditLog.path == "approval.decision"))
        (row,) = [
            r for r in rows.scalars() if r.payload.get("approval_request_id") == str(request_id)
        ]
        row.payload = {k: v for k, v in row.payload.items() if k != "approver_role"}


async def _rerun_row(request_id: uuid.UUID) -> AuditLog:
    async with get_sessionmaker()() as session:
        rows = await session.execute(select(AuditLog).where(AuditLog.path == RERUN_AUDIT_PATH))
        (row,) = [
            r for r in rows.scalars() if r.payload.get("approval_request_id") == str(request_id)
        ]
    return row


async def test_the_exact_call_that_was_used_does_not_go_ahead_as_a_listed_step() -> None:
    """The card lists the approved call's own connector and operation.

    The approved call went ahead once in the run. The same call again, as a
    step, does not go ahead (``approved_call_used``). No real run reaches this
    state: a run that lists itself as its own step has an unknown step level,
    so its card is ``destructive`` and the call waits at that level. The check
    asks the one function directly.
    """
    request = ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        op_id=lv._OP,
        connector_id=lv._CONNECTOR,
        target_id=None,
        params={},
        params_hash=compute_params_hash({}),
        principal_kind="user",
        proposed_effect={
            "safety_level": "caution",
            "registered_level": "caution",
            "card_steps": [[lv._CONNECTOR, lv._OP]],
        },
    )
    same_call = CallUnderApproval(
        connector_id=lv._CONNECTOR,
        op_id=lv._OP,
        target=None,
        params={},
        row_level="caution",
        level="caution",
    )

    with bind_approved_run(request):
        run = _approved_run_var.get()
        assert run is not None
        assert _claim(run)
        stop = await may_go_ahead(same_call)

    assert stop is not None
    assert stop.reason == "approved_call_used"
