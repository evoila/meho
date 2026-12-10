# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A level that rose above the approval card after the approval, for each way it can rise.

The rule (:func:`~meho_backplane.operations.approved_run_rights._rise_covered`):
a rise to ``dangerous`` is covered only when the person who approved may
approve it, as the decision row records it; a rise to ``destructive`` is
refused and needs a new approval. Each way a level can rise is checked for an Admin's
approval and for an Operator's approval:

* the operation's own level rises from ``caution`` to ``dangerous``: it
  runs after an Admin's approval and is refused after an Operator's;
* the stored level of an approved step rises above its card (the card of
  a step with the approval mark says ``dangerous``) to ``destructive``: it
  is refused after either approval;
* a service login's ``caution`` step with no approval mark waits; its
  stored level rises to ``dangerous``: it runs after an Admin's approval and
  is refused after an Operator's;
* the target gets the "high risk" mark, so the call is ``destructive``: it
  is refused after either approval.

The person who approved must also be one the approve rule lets approve the
card's level by the policy at the time the call runs. With the policy entry
"``caution``: Admin" stored after an Operator's approval, the agent's own
wait, the requester's re-run and an approved step do not run. With a stored
policy part that cannot be read, an Admin's approval does not cover the call
either; the request stays approved.

The made-up operations and helpers are the ones of
``test_approved_run_level_in_force.py``. All names and values are made up.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor, TenantPolicy
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.approval_queue import (
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.composite import enforce_subop_policy
from meho_backplane.operations.deny_reasons import LEVEL_ROSE_SINCE_APPROVAL
from meho_backplane.policy.document import document_of, parse_policy_file
from meho_backplane.settings import get_settings
from tests import _composite_wait_audit_helpers as h
from tests import test_approved_run_level_in_force as lv
from tests._people_behind_helpers import give_known_person, give_service_a_known_person
from tests.test_agent_grant_required import _grant, _operator, _reset_state, stub_embedding_service
from tests.test_approved_run_level_in_force import _settings_env, client, op

#: The fixtures of the shared module, used here by name.
__all__ = ["_reset_state", "_settings_env", "client", "op", "stub_embedding_service"]

_ROLES = pytest.mark.parametrize(
    "role", [TenantRole.OPERATOR, TenantRole.TENANT_ADMIN], ids=["operator", "admin"]
)
_NOT_COVERED = "is now 'dangerous', and the person who approved it may not approve that level"


def _approver(role: TenantRole) -> Operator:
    return lv._person(f"approver-{role.value}").model_copy(update={"tenant_role": role})


async def _approve(request_id: uuid.UUID, role: TenantRole) -> None:
    async with get_sessionmaker()() as session:
        await approve_request(session, request_id, operator=_approver(role), params=lv._PARAMS)
        await session.commit()


async def _raise(op_id: str, level: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == op_id)
            .values(safety_level=level)
        )
        await session.commit()
    reset_dispatcher_caches()


@_ROLES
@pytest.mark.usefixtures("op")
async def test_the_operation_s_level_rose(role: TenantRole) -> None:
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await lv._assert_card_says_caution(request_id)
    await _approve(request_id, role)
    await _raise(lv._OP, "dangerous")

    envelope = await lv._agent_wait(request_id)

    if role is TenantRole.TENANT_ADMIN:
        assert envelope["status"] == "ok", envelope
        assert len(lv._RUNS) == 1
        return
    assert envelope["status"] == "denied", envelope
    assert _NOT_COVERED in envelope["extras"]["reason"]
    assert lv._RUNS == []


@_ROLES
@pytest.mark.usefixtures("op")
async def test_the_target_got_the_high_risk_mark(role: TenantRole) -> None:
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await _approve(request_id, role)
    await lv._mark_high_risk()

    envelope = await lv._agent_wait(request_id)

    assert envelope["status"] == "denied", envelope
    assert envelope["extras"]["reason_code"] == LEVEL_ROSE_SINCE_APPROVAL
    assert lv._ROSE in envelope["extras"]["reason"]
    assert lv._RUNS == []


@_ROLES
async def test_the_approved_step_s_level_rose(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    """The stored row of the step rises to ``destructive``.

    With ``CUSTOM_POLICY`` on, the step reads its stored row.
    """
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    lv._STEP_RUNS.clear()
    await lv._store_run()
    target = await lv._seed_target()
    person = lv._person("person-1")
    await give_known_person(person)
    first = await dispatch(
        operator=person, connector_id=lv._CONNECTOR, op_id=lv._RUN, target=target, params={}
    )
    assert first.status == "awaiting_approval", first
    request_id = uuid.UUID(first.extras["approval_request_id"])
    assert (await lv._request(request_id)).op_id == lv._STEP
    await _approve(request_id, role)
    await _raise(lv._STEP, "destructive")

    result = await resume_dispatch_after_approval(
        operator=_approver(role), request=await lv._request(request_id), params=None
    )

    assert result.status == "denied", result
    assert "is now 'destructive', higher than the approved one" in result.extras["reason"]
    assert lv._STEP_RUNS == []


# --- A step that waits at ``caution``: its level rises to ``dangerous`` ----------------

_CAUTION_RUN = "vault.composite.rise_run"
_CAUTION_STEP = "vault.rise.step"
_CAUTION_SERVICE = "svc-rise-1"
_CAUTION_STEP_RUNS: list[str] = []


async def caution_step_run(operator: Operator, target: object, params: dict[str, object]) -> object:
    """A run whose one step is ``caution`` with no approval mark."""
    del params
    gated = await enforce_subop_policy(
        operator=operator,
        connector_id=h.STEP_CONNECTOR_ID,
        op_id=_CAUTION_STEP,
        safety_level="caution",
        requires_approval=False,
        target=target,
        params={"name": "vm-1"},
    )
    if gated is not None:
        return gated
    _CAUTION_STEP_RUNS.append(_CAUTION_STEP)
    return {"done": True}


@_ROLES
async def test_a_caution_step_s_level_rose_to_dangerous(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock, role: TenantRole
) -> None:
    """A service login's ``caution`` step waits; its stored level rises to ``dangerous``.

    An Admin's approval covers the rise, so the step runs. An Operator's
    approval covers no rise, so the step is refused and needs a new approval.
    """
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    _CAUTION_STEP_RUNS.clear()
    await h.register_child(stub_embedding_service)
    async with get_sessionmaker()() as session:
        await h.register_composite(session, _CAUTION_RUN, "caution_step_run", module=__name__)
    await h.store_step_rows(h.STEP_CONNECTOR_ID, [_CAUTION_STEP], level="caution")
    service = h.operator(sub=_CAUTION_SERVICE, principal_kind=PrincipalKind.SERVICE)
    await give_service_a_known_person(h.TENANT_ID, _CAUTION_SERVICE)
    first = await h.run(_CAUTION_RUN, service)
    assert first.status == "awaiting_approval", first
    request_id = uuid.UUID(first.extras["approval_request_id"])
    request = await lv._request(request_id)
    assert request.op_id == _CAUTION_STEP
    assert (request.proposed_effect or {})["safety_level"] == "caution"
    approver = h.operator(sub=f"approver-{role.value}").model_copy(update={"tenant_role": role})
    async with get_sessionmaker()() as session:
        await approve_request(session, request_id, operator=approver, params=None)
        await session.commit()
    await _raise(_CAUTION_STEP, "dangerous")

    result = await resume_dispatch_after_approval(
        operator=approver, request=await lv._request(request_id), params=None
    )

    if role is TenantRole.TENANT_ADMIN:
        assert result.status == "ok", result.error
        assert _CAUTION_STEP_RUNS == [_CAUTION_STEP]
        return
    assert result.status == "denied", result
    assert (
        "is now 'dangerous', and the person who approved it may not approve"
        in (result.extras["reason"])
    )
    assert _CAUTION_STEP_RUNS == []


# --- The person who approved, by the policy at the time the call runs ----------------------

_CAUTION_NEEDS_AN_ADMIN = "policy: v1\napprovals:\n  levels:\n    caution: Admin\n"
_NOT_BY_THE_POLICY_NOW = (
    "the person who approved it may not approve a 'caution' change by the policy now "
    "(rule approve:stricter_level)"
)


async def _store_tenant_policy(text: str) -> None:
    parsed = parse_policy_file(text.encode())
    assert parsed.model is not None, parsed.mistakes
    async with get_sessionmaker()() as session:
        session.add(
            TenantPolicy(tenant_id=lv._TENANT, document=document_of(parsed.model), set_by_sub="a")
        )
        await session.commit()


@pytest.mark.usefixtures("op")
async def test_the_agent_s_wait_runs_only_what_the_policy_now_lets_the_approver_approve() -> None:
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await _approve(request_id, TenantRole.OPERATOR)
    await _store_tenant_policy(_CAUTION_NEEDS_AN_ADMIN)

    envelope = await lv._agent_wait(request_id)

    assert envelope["status"] == "denied", envelope
    assert _NOT_BY_THE_POLICY_NOW in envelope["extras"]["reason"]
    assert lv._RUNS == []


async def _store_a_part_that_cannot_be_read() -> None:
    """Write the tenant's policy row by hand: no route can store a part MEHO cannot read."""
    async with get_sessionmaker()() as session:
        session.add(
            TenantPolicy(
                tenant_id=lv._TENANT,
                document={"approvals": {"levels": {"dangerous": 42}}},
                set_by_sub="fixture",
            )
        )
        await session.commit()


@pytest.mark.usefixtures("op")
async def test_while_the_policy_cannot_be_read_an_admins_approval_does_not_go_ahead() -> None:
    """An Admin approved while the stored part was readable; it then cannot be read.

    The approved call does not go ahead: only a Platform Admin's approval
    covers a call while the stored part cannot be read. The request stays
    approved.
    """
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await _approve(request_id, TenantRole.TENANT_ADMIN)
    await _store_a_part_that_cannot_be_read()

    stopped = await lv._agent_wait(request_id)

    assert stopped["status"] == "denied", stopped
    reason = stopped["extras"]["reason"]
    assert "the person who approved it may not approve a 'caution' change by the policy now" in (
        reason
    )
    assert "(rule approve:policy_not_readable)" in reason
    assert lv._RUNS == []
    assert (await lv._request(request_id)).status == "approved"


@pytest.mark.usefixtures("op")
async def test_the_re_run_runs_only_what_the_policy_now_lets_the_approver_approve(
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
    await _store_tenant_policy(_CAUTION_NEEDS_AN_ADMIN)

    response = await ac.post(
        f"/api/v1/approvals/{request_id}/rerun", json={}, headers=lv._headers(key, "person-1")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith("approval_rerun_needs_new_approval")
    assert len(lv._RUNS) == 1


async def test_an_approved_step_runs_only_what_the_policy_now_lets_the_approver_approve() -> None:
    lv._STEP_RUNS.clear()
    await lv._store_run()
    target = await lv._seed_target()
    person = lv._person("person-1")
    await give_known_person(person)
    first = await dispatch(
        operator=person, connector_id=lv._CONNECTOR, op_id=lv._RUN, target=target, params={}
    )
    assert first.status == "awaiting_approval", first
    request_id = uuid.UUID(first.extras["approval_request_id"])
    await lv._approve(request_id)
    await _store_tenant_policy(_CAUTION_NEEDS_AN_ADMIN)

    result = await resume_dispatch_after_approval(
        operator=lv._person(lv._REVIEWER), request=await lv._request(request_id), params=None
    )

    assert result.status == "denied", result
    assert _NOT_BY_THE_POLICY_NOW in result.extras["reason"]
    assert lv._STEP_RUNS == []


@pytest.mark.usefixtures("op")
async def test_a_rise_is_checked_by_the_policy_at_the_level_it_rose_to() -> None:
    """A rise is checked by the policy at the level it rose to.

    An Admin approves a ``caution`` card. Then the entry "``dangerous``: Platform
    Admin" is stored and the operation rises to ``dangerous``: the call does not run.
    """
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await lv._assert_card_says_caution(request_id)
    await _approve(request_id, TenantRole.TENANT_ADMIN)
    await _store_tenant_policy("policy: v1\napprovals:\n  levels:\n    dangerous: Platform Admin\n")
    await _raise(lv._OP, "dangerous")

    envelope = await lv._agent_wait(request_id)

    assert envelope["status"] == "denied", envelope
    assert "may not approve a 'dangerous' change by the policy now" in envelope["extras"]["reason"]
    assert lv._RUNS == []


@pytest.mark.usefixtures("op")
async def test_a_card_with_no_registered_level_covers_no_call() -> None:
    """An Admin approved it; the card's ``registered_level`` is gone when the call runs."""
    await _grant(lv._OP, "needs-approval")
    request_id = await lv._park(_operator())
    await _approve(request_id, TenantRole.TENANT_ADMIN)
    async with get_sessionmaker()() as session:
        request = await session.get(ApprovalRequest, request_id)
        assert request is not None
        effect = dict(request.proposed_effect or {})
        effect.pop("registered_level")
        request.proposed_effect = effect
        await session.commit()

    envelope = await lv._agent_wait(request_id)

    assert envelope["status"] == "denied", envelope
    assert envelope["extras"]["reason_code"] == "card_has_no_level"
    assert lv._RUNS == []
