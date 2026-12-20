# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A hosted agent run that a person started is judged by two rules.

MEHO asks the rule of the acting agent (the ``service_agent`` column) and the
rule of the person's own kind of session (the web console or a token), and
the stricter answer counts. The approval request keeps the person's kind of
session, so the run after an approval asks both rules again.

The tests drive the real ``dispatch``, the approval and the resume. A tenant
lets one kind of caller run ``caution`` calls at once and makes the other
wait:

* a hosted run that a person started with a token waits for a ``caution``
  call, at the first send and for a step that the approval card does not
  list, both ways round;
* a hosted run that a person started in the web console runs what the
  agent's rule lets it run, as before;
* a hosted run that an agent login started, with no person behind it, gets
  the agent's own answer, as before;
* a request with no readable record of the person's kind of session asks
  both of a person's rules;
* a person of another tenant finds no request to approve;
* each row of ``hosted_run`` in ``tests/policy_plan/plan_tables.yaml``
  gives the answer of a first call.

All names and values are made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, nullcontext
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import structlog
from scripts.write_policy_plan_tables import load_plan
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.delegation import ACTOR_SUB_KEY, delegated_operator
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, TenantPolicy
from meho_backplane.operations import dispatch
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    ResumeRequester,
    _with_caller_kind,
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.approval_rerun import rerun_failed_request
from meho_backplane.operations.composite import DispatchChild, run_governed_subop
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.policy.document import document_of, parse_policy_file
from tests import _composite_wait_audit_helpers as h
from tests import _custom_policy_run_steps_helpers as c
from tests._people_behind_helpers import give_agent_a_known_person
from tests._step_lists import declare_steps

pytestmark = pytest.mark.asyncio

_RUN = "vault.composite.two_rules"
_LISTED = "vault.tworules.listed"
_OFF = "vault.tworules.off_card"
_CONNECTOR = h.CONNECTOR_ID
_AGENT = "agent:two-rules-helper"
_PERSON = "person-two-rules-4"
_APPROVER = "admin-two-rules-7"
_OTHER_TENANT = UUID("00000000-0000-0000-0000-00000000a002")
_STARTER_KEY = "starter_caller_kind"

#: The facts of a ``caution`` change that declares all nine, so the agent rules count.
_CAUTION_FACTS: dict[str, Any] = {
    "effect": "change",
    "credential": "none",
    "changes_rights": False,
    "caller_address": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
    "cannot_be_undone": False,
}

_LIMITS = "policy: v1\nlimits: {personal_agent: caution, service_agent: caution}\n"
#: Service agents run ``caution`` at once; a person's token waits.
_AGENTS_RUN = (
    "policy: v1\nagents:\n"
    "  - {name: bots, caller: service_agent, roles: [Operator, Admin], up_to: caution}\n"
)
#: A person's token runs ``caution`` at once; service agents wait.
_TOKENS_RUN = (
    "policy: v1\nagents:\n"
    "  - {name: tools, caller: personal_agent, roles: [Operator, Admin], up_to: caution}\n"
)

#: Every step and direct call that ran, in order.
ran: list[str] = []
#: Holds ``True`` while the multi-step operation fails before its first step.
down: list[bool] = []


async def two_steps(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: DispatchChild
) -> Any:
    """Each op id of ``params["steps"]`` through the step gate, as a ``caution`` step."""
    del dispatch_child
    if down:
        raise ConnectionRefusedError("the made-up product is down")
    for op_id in params["steps"]:

        async def _send(op_id: str = op_id) -> dict[str, Any]:
            ran.append(op_id)
            return {"ok": True}

        step = await run_governed_subop(
            operator=operator,
            connector_id=_CONNECTOR,
            op_id=op_id,
            safety_level="caution",
            requires_approval=False,
            target=target,
            params={"name": "box-1"},
            call=_send,
        )
        if step.stopped is not None:
            return step.stopped
    return {"done": True}


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    ran.append("direct")
    return {"done": True}


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ran.clear()
    down.clear()
    yield from c.reset(monkeypatch)
    ran.clear()
    down.clear()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


@pytest.fixture
async def ops(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    embedding = AsyncMock()
    embedding.encode_one.return_value = h.EMBEDDING
    embedding.encode.return_value = [h.EMBEDDING]
    embedding.dimension = 384
    declare_steps(monkeypatch, _RUN, _CONNECTOR, (_LISTED,))
    for op_id in (_LISTED, _OFF):
        await register_typed_operation(
            product="vault",
            version="1.x",
            impl_id="vault",
            op_id=op_id,
            handler=_handler,
            summary="Change a box.",
            description="Changes one box of a made-up product.",
            parameter_schema={"type": "object"},
            when_to_use=None,
            safety_level="caution",
            embedding_service=embedding,
            **_CAUTION_FACTS,
        )
    await h.register_composite(session, _RUN, "two_steps", safety_level="caution", module=__name__)
    await give_agent_a_known_person(h.TENANT_ID, _AGENT)


async def _store_policy(tenant_file: str) -> None:
    def _doc(text: str) -> dict[str, Any]:
        parsed = parse_policy_file(text.encode())
        assert parsed.model is not None, parsed.mistakes
        return document_of(parsed.model)

    async with get_sessionmaker()() as s, s.begin():
        s.add(TenantPolicy(tenant_id=None, document=_doc(_LIMITS), set_by_sub="admin"))
        s.add(TenantPolicy(tenant_id=h.TENANT_ID, document=_doc(tenant_file), set_by_sub="admin"))


def _person(*, web: bool) -> Operator:
    who = h.operator(sub=_PERSON)
    return who.model_copy(update={"web_session": True} if web else {"token_checked": True})


def _hosted(starter: Operator) -> tuple[Operator, AbstractContextManager[Any]]:
    """The run's login and the binding of its agent, as a hosted run that *starter* started."""
    return delegated_operator(starter), structlog.contextvars.bound_contextvars(
        **{ACTOR_SUB_KEY: _AGENT}
    )


def _approver(tenant_id: UUID = h.TENANT_ID) -> Operator:
    return h.operator(sub=_APPROVER, tenant_id=tenant_id).model_copy(
        update={"tenant_role": TenantRole.TENANT_ADMIN, "web_session": True}
    )


async def _call(operator: Operator, binding: AbstractContextManager[Any], op_id: str) -> Any:
    params: dict[str, Any] = {"steps": [_LISTED, _OFF]} if op_id == _RUN else {"name": "box-1"}
    with binding:
        return await dispatch(
            operator=operator, connector_id=_CONNECTOR, op_id=op_id, target=None, params=params
        )


async def _approve_and_go_on(request_id: UUID) -> Any:
    async with get_sessionmaker()() as s:
        await approve_request(s, request_id, operator=_approver(), params=None)
        await s.commit()
    return await resume_dispatch_after_approval(
        operator=_approver(), request=await h.request(request_id), params=None
    )


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as s:
        stmt = select(ApprovalRequest).order_by(ApprovalRequest.created_at)
        return list((await s.execute(stmt)).scalars().all())


async def _waiting_run(starter: Operator) -> UUID:
    first = await _call(*_hosted(starter), _RUN)
    assert first.status == "awaiting_approval", first.error
    return UUID(first.extras["approval_request_id"])


_BOTH_WAYS = pytest.mark.parametrize(
    "tenant_file", [_AGENTS_RUN, _TOKENS_RUN], ids=["agents-run", "tokens-run"]
)


@_BOTH_WAYS
async def test_a_caution_call_of_a_hosted_run_a_person_started_with_a_token_waits(
    ops: None, tenant_file: str
) -> None:
    await _store_policy(tenant_file)

    result = await _call(*_hosted(_person(web=False)), _LISTED)

    assert result.status == "awaiting_approval", result.error
    assert ran == []


@_BOTH_WAYS
async def test_a_step_not_on_the_card_waits_after_the_approval_of_a_token_started_run(
    ops: None, tenant_file: str
) -> None:
    await _store_policy(tenant_file)
    request_id = await _waiting_run(_person(web=False))

    result = await _approve_and_go_on(request_id)

    assert result.status == "awaiting_approval", result.error
    assert ran == [_LISTED]
    first, own = await _requests()
    assert own.op_id == _OFF
    assert (own.principal_sub, own.principal_act) == (_PERSON, _AGENT)
    assert first.proposed_effect[_STARTER_KEY] == "personal_agent"
    assert own.proposed_effect[_STARTER_KEY] == "personal_agent"


async def test_a_step_not_on_the_card_waits_in_the_rerun_of_a_token_started_run(
    ops: None,
) -> None:
    await _store_policy(_AGENTS_RUN)
    starter = _person(web=False)
    request_id = await _waiting_run(starter)
    down.append(True)
    failed = await _approve_and_go_on(request_id)
    down.clear()
    assert failed.status == "error", failed
    assert ran == []

    outcome = await rerun_failed_request(operator=starter, request_id=request_id)

    assert outcome.result.status == "awaiting_approval", outcome.result.error
    assert ran == [_LISTED]


async def test_a_hosted_run_a_person_started_in_the_console_runs_what_the_agent_may_run(
    ops: None,
) -> None:
    await _store_policy(_AGENTS_RUN)

    result = await _call(*_hosted(_person(web=True)), _LISTED)

    assert result.status == "ok", result.error
    assert ran == ["direct"]


async def test_a_step_not_on_the_card_runs_after_the_approval_of_a_console_started_run(
    ops: None,
) -> None:
    await _store_policy(_AGENTS_RUN)
    request_id = await _waiting_run(_person(web=True))
    assert (await h.request(request_id)).proposed_effect[_STARTER_KEY] == "person"

    result = await _approve_and_go_on(request_id)

    assert result.status == "ok", result.error
    assert ran == [_LISTED, _OFF]


async def test_a_hosted_run_with_no_person_behind_it_gets_the_agent_s_own_answer(
    ops: None,
) -> None:
    await _store_policy(_AGENTS_RUN)
    agent = h.operator(sub=_AGENT, principal_kind=PrincipalKind.AGENT)

    result = await _call(agent, nullcontext(), _LISTED)

    assert result.status == "ok", result.error
    assert ran == ["direct"]


@pytest.mark.parametrize(
    "stored", [None, "service_agent", "", 7], ids=["missing", "agent-kind", "empty", "number"]
)
async def test_a_request_with_no_readable_record_of_the_starter_asks_both_rules_of_a_person(
    ops: None, stored: Any
) -> None:
    """With no readable record the person counts as both a token and the console: it waits."""
    await _store_policy(_AGENTS_RUN)
    request_id = await _waiting_run(_person(web=True))
    effect = dict((await h.request(request_id)).proposed_effect)
    if stored is None:
        effect.pop(_STARTER_KEY)
    else:
        effect[_STARTER_KEY] = stored
    async with get_sessionmaker()() as s, s.begin():
        await s.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == request_id)
            .values(proposed_effect=effect)
        )

    result = await _approve_and_go_on(request_id)

    assert result.status == "awaiting_approval", result.error
    assert ran == [_LISTED]


@pytest.mark.parametrize("handed_in", ["person", "personal_agent", "service_agent"])
async def test_a_card_handed_in_with_a_kind_of_session_keeps_only_meho_s_own(
    handed_in: str,
) -> None:
    """A run that no person started stores no starter kind, whatever the card brought."""
    card = {"caller_kind": handed_in, _STARTER_KEY: handed_in, "op_id": _LISTED}
    agent = h.operator(sub=_AGENT, principal_kind=PrincipalKind.AGENT)

    stored = _with_caller_kind(card, agent, None)
    again = _with_caller_kind(card, _approver(), ResumeRequester(_PERSON, _AGENT, None))

    assert stored == {"op_id": _LISTED, "caller_kind": "service_agent"}
    assert again == {"op_id": _LISTED}


async def test_a_person_of_another_tenant_finds_no_request_to_approve(ops: None) -> None:
    await _store_policy(_AGENTS_RUN)
    request_id = await _waiting_run(_person(web=False))

    with pytest.raises(ApprovalNotFoundError):
        async with get_sessionmaker()() as s:
            await approve_request(s, request_id, operator=_approver(_OTHER_TENANT), params=None)

    assert ran == []


_POLICY_FILES = {
    "service_agents_run": _AGENTS_RUN,
    "personal_agents_run": _TOKENS_RUN,
}
_PLAN_CELLS = [
    (row["started_by"], policy, row[policy])
    for row in load_plan()["hosted_run"]["rows"]
    for policy in ("default", *_POLICY_FILES)
]


def _started_by(started_by: str) -> tuple[Operator, AbstractContextManager[Any]]:
    if started_by == "no_person":
        return h.operator(sub=_AGENT, principal_kind=PrincipalKind.AGENT), nullcontext()
    if started_by == "unknown":
        # Neither a web console session nor a checked token.
        return _hosted(h.operator(sub=_PERSON))
    return _hosted(_person(web=started_by == "person"))


@pytest.mark.parametrize(("started_by", "policy", "answer"), _PLAN_CELLS)
async def test_each_row_of_the_hosted_run_table(
    ops: None, started_by: str, policy: str, answer: str
) -> None:
    if policy in _POLICY_FILES:
        await _store_policy(_POLICY_FILES[policy])

    result = await _call(*_started_by(started_by), _LISTED)

    assert result.status == {"run": "ok", "wait": "awaiting_approval"}[answer], result.error
    assert ran == (["direct"] if answer == "run" else [])
