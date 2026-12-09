# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One approval of a multi-step operation covers the steps on its card, end to end.

A service login starts a made-up multi-step operation through the real
dispatch. The whole run waits once. Its card says ``dangerous``, also when
its highest declared step is stored at ``caution``: a run with a write step
counts at least as ``dangerous``. A person approves it, and the run goes
on: each step through the step gate, and one child call through
``dispatch_child``. The approve table of the policy plan
(``tests/policy_plan/plan_tables.yaml``) gives the answer of each role for a
``dangerous`` card:

* a person who may approve the card: every step on the card and the child
  call run once, and no second request is stored;
* a person who may not approve it: the approval is refused and nothing runs.

The audit rows name the rule and the kind of caller: the run's
``approval.request`` row and the child call's row.

Then the run goes on with a call that is not on the card, and that call
waits for its own approval (``not_on_the_approval_card``):

* a step that the card does not list;
* a step with a listed op id under another connector;
* a step declared after the approval;
* a second call of an approved step with other params, and the same call
  again on the same or another connector;
* any step of an approval whose card lists no steps.

All names and values are made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from scripts.write_policy_plan_tables import load_plan
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.operations import dispatch, governed_subops
from meho_backplane.operations.approval_queue import (
    ApprovalGroupForbiddenError,
    UnauthorizedApprovalError,
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.composite import DispatchChild, run_governed_subop
from meho_backplane.operations.governed_subops import GovernedSubopSurface
from meho_backplane.operations.run_step_rules import WAIT_REASON_PREFIX
from meho_backplane.operations.typed_register import register_typed_operation
from tests import _composite_wait_audit_helpers as h
from tests import _custom_policy_run_steps_helpers as c
from tests._people_behind_helpers import give_service_a_known_person

_RUN = "vault.composite.card_grid"
_CONNECTOR = h.CONNECTOR_ID
_STEP = {"caution": "vault.grid.step_caution", "dangerous": "vault.grid.step_dangerous"}
_CHILD = "vault.grid.child"
_OFF = "vault.gridoff.step"
_SERVICE = "svc-grid-1"
_ROLES = {
    "Reader": TenantRole.READ_ONLY,
    "Operator": TenantRole.OPERATOR,
    "Admin": TenantRole.TENANT_ADMIN,
}
_NOT_ON_THE_CARD = f"{WAIT_REASON_PREFIX} (not_on_the_approval_card)"
#: The level on the card of a run with a write step.
_CARD = "dangerous"
#: The rule on the child call's row in the run after the approval, by the child's level: a
#: ``caution`` child runs at once for the person in the web console; a ``dangerous``
#: child goes ahead under the approval.
_CHILD_RULE = {"caution": "model:person_runs_caution", "dangerous": "gate:run"}

#: Every step and child call that ran, in order.
ran: list[str] = []


async def card_grid(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: DispatchChild
) -> Any:
    """Each step of ``params["steps"]`` through the step gate, then the child call.

    A step is ``[connector id, op id, level, params]``.
    """
    for connector_id, op_id, level, step_params in params["steps"]:

        async def _send(op_id: str = op_id) -> dict[str, Any]:
            ran.append(op_id)
            return {"ok": True}

        step = await run_governed_subop(
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            safety_level=level,
            requires_approval=False,
            target=target,
            params=step_params,
            call=_send,
        )
        if step.stopped is not None:
            return step.stopped
    result = await dispatch_child(connector_id=_CONNECTOR, op_id=_CHILD, params={"n": 1})
    if result.status != "ok":
        return result
    return {"done": True}


async def _child(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    ran.append(_CHILD)
    return {"done": True}


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ran.clear()
    yield from c.reset(monkeypatch)
    ran.clear()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = h.EMBEDDING
    service.encode.return_value = [h.EMBEDDING]
    service.dimension = 384
    return service


async def _register(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, stub: AsyncMock, card: str
) -> None:
    """The run declares its steps up to *card* and the child, each stored at its level."""
    steps = [_STEP["caution"]] + ([_STEP["dangerous"]] if card == "dangerous" else [])
    monkeypatch.setitem(
        governed_subops._REGISTRY,
        (_CONNECTOR, _RUN),
        GovernedSubopSurface(_CONNECTOR, (*steps, _CHILD)),
    )
    await h.register_child(stub)
    await register_typed_operation(
        product="vault",
        version="1.x",
        impl_id="vault",
        op_id=_CHILD,
        handler=_child,
        summary="The child call.",
        description="The child call.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level=card,
        embedding_service=stub,
    )
    for step in steps:
        level = "dangerous" if step == _STEP["dangerous"] else "caution"
        await h.store_step_rows(_CONNECTOR, (step,), level=level)
    await h.register_composite(session, _RUN, "card_grid", module=__name__)


async def _register_safe_run(session: AsyncSession, stub: AsyncMock) -> None:
    """The run and its one declared step, the ``safe`` child: the run itself runs at once.

    The child is a declared read, so the run has no write step on its list.
    """
    await h.register_child(stub)
    await register_typed_operation(
        product="vault",
        version="1.x",
        impl_id="vault",
        op_id=_CHILD,
        handler=_child,
        summary="The child call.",
        description="The child call.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="safe",
        effect="read",
        changes_rights=False,
        credential="none",
        embedding_service=stub,
    )
    await h.register_composite(session, _RUN, "card_grid", module=__name__)


def _step(op_id: str, level: str, **params: Any) -> list[Any]:
    return [_CONNECTOR, op_id, level, params or {"name": "vm-1"}]


async def _start(steps: list[list[Any]]) -> ApprovalRequest:
    """A service login starts the run; the whole run waits once."""
    service = h.operator(sub=_SERVICE, principal_kind=PrincipalKind.SERVICE)
    await give_service_a_known_person(h.TENANT_ID, _SERVICE)
    first = await dispatch(
        operator=service,
        connector_id=_CONNECTOR,
        op_id=_RUN,
        target=None,
        params={"steps": steps},
    )
    assert first.status == "awaiting_approval", first.error
    return await h.request(UUID(first.extras["approval_request_id"]))


def _approver(role: TenantRole) -> Operator:
    return h.operator(sub="grid-approver").model_copy(
        update={"tenant_role": role, "web_session": True}
    )


async def _approve(request: ApprovalRequest, role: TenantRole) -> ApprovalRequest:
    async with get_sessionmaker()() as s:
        await approve_request(s, request.id, operator=_approver(role), params=None)
        await s.commit()
    return await h.request(request.id)


async def _go_on(request: ApprovalRequest, role: TenantRole) -> Any:
    return await resume_dispatch_after_approval(
        operator=_approver(role), request=request, params=None
    )


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as s:
        stmt = select(ApprovalRequest).order_by(ApprovalRequest.created_at)
        return list((await s.execute(stmt)).scalars().all())


async def _request_row(request: ApprovalRequest) -> AuditLog:
    assert request.request_audit_id is not None
    found = await h.row(request.request_audit_id)
    assert found is not None
    assert found.path == "approval.request"
    return found


def _cells() -> list[Any]:
    """Each role and each highest step level, with the approve table cell of the card.

    The card of a run with a write step says ``dangerous``, so the cell is
    the one of a ``dangerous`` request of any agent.
    """
    cells = []
    for row in load_plan()["approve"]:
        if row["role"] in _ROLES and row["level"] == _CARD:
            yes = row["any_agent"] == "yes"
            cells += [
                pytest.param(
                    row["role"],
                    highest,
                    yes,
                    id=f"{row['role']}-{highest}-step-{'runs' if yes else 'refused'}",
                )
                for highest in _STEP
            ]
    return cells


# ---------------------------------------------------------------------------
# The grid: each role at each card level, by the approve table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "card", "yes"), _cells())
async def test_one_approval_runs_every_step_on_the_card_once(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    stub_embedding_service: AsyncMock,
    role: str,
    card: str,
    yes: bool,
) -> None:
    await _register(monkeypatch, session, stub_embedding_service, card)
    steps = [_step(_STEP["caution"], "caution")]
    if card == "dangerous":
        steps.append(_step(_STEP["dangerous"], "dangerous"))
    request = await _start(steps)
    assert request.proposed_effect["safety_level"] == _CARD
    row = await _request_row(request)
    assert row.policy_rule == "model:waits_for_person"
    assert row.caller_kind == "service_agent"

    if not yes:
        with pytest.raises((ApprovalGroupForbiddenError, UnauthorizedApprovalError)):
            await _approve(request, _ROLES[role])
        assert ran == []
        return
    result = await _go_on(await _approve(request, _ROLES[role]), _ROLES[role])

    assert result.status == "ok", result.error
    assert ran == [*(step[1] for step in steps), _CHILD]
    assert [r.id for r in await _requests()] == [request.id]
    [child_row] = await h.rows(_CHILD)
    assert child_row.payload["result_status"] == "ok"
    assert child_row.policy_rule == _CHILD_RULE[card]
    # The run after the approval runs as the person who approved, in the web console.
    assert child_row.caller_kind == "person"


# ---------------------------------------------------------------------------
# A call that is not on the card waits for its own approval
# ---------------------------------------------------------------------------


async def _off_card_waits(request: ApprovalRequest, op_id: str) -> None:
    """The run went on to *op_id*, which waits; its own request names the rule and the caller."""
    result = await _go_on(await _approve(request, TenantRole.TENANT_ADMIN), TenantRole.TENANT_ADMIN)
    assert result.status == "awaiting_approval", result.error
    first, own = await _requests()
    assert first.id == request.id
    assert own.op_id == op_id
    assert own.principal_kind == PrincipalKind.SERVICE.value
    row = await _request_row(own)
    assert row.payload["wait_reason"] == _NOT_ON_THE_CARD
    assert row.policy_rule == "model:waits_for_person"
    # The run after the approval runs as the person who approved, in the web console.
    assert row.caller_kind == "person"
    assert op_id not in ran


@pytest.mark.parametrize(
    "off",
    [
        pytest.param(_step(_OFF, "dangerous"), id="a-step-the-card-does-not-list"),
        pytest.param(
            ["vaultother-1.x", _STEP["dangerous"], "dangerous", {"name": "vm-1"}],
            id="a-listed-op-id-under-another-connector",
        ),
    ],
)
async def test_a_step_that_is_not_on_the_card_waits(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    stub_embedding_service: AsyncMock,
    off: list[Any],
) -> None:
    await _register(monkeypatch, session, stub_embedding_service, "dangerous")
    request = await _start([_step(_STEP["caution"], "caution"), off])

    await _off_card_waits(request, off[1])

    assert ran == [_STEP["caution"]]


async def test_a_step_declared_after_the_approval_waits(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, stub_embedding_service: AsyncMock
) -> None:
    await _register(monkeypatch, session, stub_embedding_service, "dangerous")
    request = await _start([_step(_STEP["caution"], "caution"), _step(_OFF, "dangerous")])
    await h.store_step_rows(_CONNECTOR, (_OFF,), level="dangerous")
    surface = governed_subops._REGISTRY[(_CONNECTOR, _RUN)]
    monkeypatch.setitem(
        governed_subops._REGISTRY,
        (_CONNECTOR, _RUN),
        GovernedSubopSurface(_CONNECTOR, (*surface.sub_op_ids, _OFF)),
    )

    await _off_card_waits(request, _OFF)


async def test_an_approval_whose_card_lists_no_steps_covers_no_step(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, stub_embedding_service: AsyncMock
) -> None:
    """A card stored before the card listed its steps."""
    await _register(monkeypatch, session, stub_embedding_service, "dangerous")
    request = await _start([_step(_STEP["dangerous"], "dangerous")])
    effect = dict(request.proposed_effect)
    card_steps = effect.pop("card_steps")
    assert card_steps == [
        [_CONNECTOR, _STEP["caution"]],
        [_CONNECTOR, _STEP["dangerous"]],
        [_CONNECTOR, _CHILD],
    ]
    async with get_sessionmaker()() as s, s.begin():
        await s.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == request.id)
            .values(proposed_effect=effect)
        )

    await _off_card_waits(await h.request(request.id), _STEP["dangerous"])


async def test_a_step_s_own_approval_covers_only_the_call_the_person_saw(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, stub_embedding_service: AsyncMock
) -> None:
    """The run itself runs at once; its undeclared step waits, then runs once for vm-a only."""
    monkeypatch.setitem(
        governed_subops._REGISTRY, (_CONNECTOR, _RUN), GovernedSubopSurface(_CONNECTOR, (_CHILD,))
    )
    await _register_safe_run(session, stub_embedding_service)
    service = h.operator(sub=_SERVICE, principal_kind=PrincipalKind.SERVICE)
    await give_service_a_known_person(h.TENANT_ID, _SERVICE)
    steps = [_step(_OFF, "dangerous", name="vm-a"), _step(_OFF, "dangerous", name="vm-b")]
    first = await dispatch(
        operator=service, connector_id=_CONNECTOR, op_id=_RUN, target=None, params={"steps": steps}
    )
    assert first.status == "awaiting_approval", first.error
    [own] = await _requests()
    assert own.op_id == _OFF

    result = await _go_on(await _approve(own, TenantRole.TENANT_ADMIN), TenantRole.TENANT_ADMIN)

    assert result.status == "awaiting_approval", result.error
    assert ran == [_OFF]
    _, second = await _requests()
    assert second.op_id == _OFF
    assert second.params == {"name": "vm-b"}
    assert second.principal_kind == PrincipalKind.SERVICE.value
    row = await _request_row(second)
    assert row.payload["wait_reason"] == _NOT_ON_THE_CARD
    assert row.policy_rule == "model:waits_for_person"


@pytest.mark.parametrize(
    "connector_id", [_CONNECTOR, "vaultother-1.x"], ids=["same-connector", "another-connector"]
)
async def test_a_step_s_own_approval_covers_its_call_once(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    stub_embedding_service: AsyncMock,
    connector_id: str,
) -> None:
    """The same call again, on the same or another connector, waits for its own approval."""
    monkeypatch.setitem(
        governed_subops._REGISTRY, (_CONNECTOR, _RUN), GovernedSubopSurface(_CONNECTOR, (_CHILD,))
    )
    await _register_safe_run(session, stub_embedding_service)
    service = h.operator(sub=_SERVICE, principal_kind=PrincipalKind.SERVICE)
    await give_service_a_known_person(h.TENANT_ID, _SERVICE)
    again = [connector_id, _OFF, "dangerous", {"name": "vm-a"}]
    steps = [_step(_OFF, "dangerous", name="vm-a"), again]
    first = await dispatch(
        operator=service, connector_id=_CONNECTOR, op_id=_RUN, target=None, params={"steps": steps}
    )
    assert first.status == "awaiting_approval", first.error
    [own] = await _requests()

    result = await _go_on(await _approve(own, TenantRole.TENANT_ADMIN), TenantRole.TENANT_ADMIN)

    assert result.status == "awaiting_approval", result.error
    assert ran == [_OFF]
    _, second = await _requests()
    assert (second.op_id, second.connector_id) == (_OFF, connector_id)
    row = await _request_row(second)
    assert row.payload["wait_reason"] == _NOT_ON_THE_CARD
