# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval card of a run names the steps that ask for their own approval.

A service login starts a made-up multi-step operation like a VM deploy. The
whole run waits once, and its card lists under ``card_steps_ask_again``:

* a step whose name MEHO counts as a delete: "will";
* a step whose stored class can show or change a secret (the row a child
  call is checked with): "may";
* a step stored at ``destructive`` that the handler can run lower: "may";
* a step whose values can make it wait: "may".

With one entry or more, the card carries the sentence about the later write
steps. Through the real approve and resume, after the delete step's own
approval, a later write step that a standing grant covers runs at once, and
an uncovered one asks for a new approval. The delete step's own card gets
no note. A run whose steps all go ahead under the card has no note. The REST
and MCP approval reads carry the note, and a card stored without it has none.

The operations are made up. Their handlers are in this test file, outside
MEHO's own code, as for a connector package. All names and values are made
up.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, ServicePrincipalGrant
from meho_backplane.op_classes import declare_wait_when_set
from meho_backplane.operations import dispatch
from meho_backplane.operations._preview import proposed_effect_for_agent
from meho_backplane.operations.card_ask_again import (
    ASK_AGAIN_KEY,
    ASK_AGAIN_NOTE,
    ASK_AGAIN_NOTE_KEY,
)
from meho_backplane.operations.composite import composite_resume_state, enforce_subop_policy
from meho_backplane.operations.typed_register import register_composite_operation
from meho_backplane.operations.write_steps import WRITE_STEP_LEVEL
from tests import test_card_level_is_the_step_gate_level as g
from tests._grant_rows import seed_grant_row, soon
from tests._people_behind_helpers import give_service_a_known_person
from tests.test_card_level_is_the_step_gate_level import (
    _env,
    _packs,
    _reset_state,
    stub_embedding_service,
)

#: The fixtures of the shared module, used here by name.
__all__ = ["_env", "_packs", "_reset_state", "stub_embedding_service"]

_DEPLOY = "cardpack.composite.vm_deploy"
_DELETE = "cardpack.vm.delete"
_WRITE = "cardpack.vm.configure"
_TAG = "cardpack.vm.tag"
_GRANTED = "cardpack.vm.label"
_RESIZE = "cardpack.vm.resize"
_CLIENTS = "GET:/clients"
#: The steps the run sends, in order, the level the handler gives each, and the steps that ran.
_STEPS: list[str] = []
_LEVELS: dict[str, str] = {}
_RAN: list[str] = []


@pytest.fixture(autouse=True)
def _clear() -> None:
    _STEPS.clear()
    _LEVELS.clear()
    _RAN.clear()


async def _deploy(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Any
) -> Any:
    """Each step of :data:`_STEPS` through the step gate, in order.

    A run after a step's approval goes on at that step; a step after the
    first one comes after the main effect.
    """
    del params, dispatch_child
    state = composite_resume_state(_DEPLOY)
    start = int(state["at"]) if state else 0
    for at, step in enumerate(_STEPS[start:], start):
        gated = await enforce_subop_policy(
            operator=operator,
            connector_id=g._CONNECTOR,
            op_id=step,
            safety_level=_LEVELS.get(step, WRITE_STEP_LEVEL),
            requires_approval=False,
            target=target,
            params={"name": "vm-1"},
            resume_state={"at": at},
            after_main_effect=at > 0,
        )
        if gated is not None:
            return gated
        _RAN.append(step)
    return {"done": True}


async def _register(stub: AsyncMock, monkeypatch: pytest.MonkeyPatch, *steps: str) -> None:
    """The run at ``caution`` that declares *steps*, each with a stored row at ``caution``."""
    g._declare(monkeypatch, _DEPLOY, *steps)
    _STEPS.extend(steps)
    await register_composite_operation(
        product="cardpack",
        version="1.x",
        impl_id="cardpack",
        op_id=_DEPLOY,
        handler=_deploy,
        summary="Made-up deploy.",
        description="Runs its steps.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution",
        requires_approval=False,
        embedding_service=stub,
        **g._FACTS,
    )
    for step in steps:
        if step != _CLIENTS:
            await g._store_step(stub, step, "dangerous" if step == _RESIZE else "caution")


async def _start(target: Any = None) -> uuid.UUID:
    """A service login starts the run on *target*; the whole run waits once."""
    await give_service_a_known_person(g._TENANT, g._SERVICE)
    first = await dispatch(
        operator=g._service(), connector_id=g._CONNECTOR, op_id=_DEPLOY, target=target, params={}
    )
    assert first.status == "awaiting_approval", first.error
    return uuid.UUID(first.extras["approval_request_id"])


async def test_the_card_names_the_step_that_will_ask_again_and_the_later_write_steps(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    await _register(stub_embedding_service, monkeypatch, _DELETE, _WRITE)

    card = (await g._request(await _start())).proposed_effect

    assert card["card_steps"] == [[g._CONNECTOR, _DELETE], [g._CONNECTOR, _WRITE]]
    assert card[ASK_AGAIN_KEY] == [
        [g._CONNECTOR, _DELETE, "will", "MEHO counts it as a delete, by its name"]
    ]
    assert card[ASK_AGAIN_NOTE_KEY] == ASK_AGAIN_NOTE


async def test_a_delete_and_a_stored_credential_class_on_one_card(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    """The credential class is only on the stored row, so the card says "may"."""
    await _register(stub_embedding_service, monkeypatch, _DELETE, _CLIENTS)
    await _store_row(_CLIENTS, "safe", op_class="credential_mint")

    card = (await g._request(await _start())).proposed_effect

    assert card[ASK_AGAIN_KEY] == [
        [g._CONNECTOR, _DELETE, "will", "MEHO counts it as a delete, by its name"],
        [g._CONNECTOR, _CLIENTS, "may", "it can show or change a secret"],
    ]


async def test_a_stored_destructive_step_that_can_run_lower_may_ask(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    await _register(stub_embedding_service, monkeypatch, _RESIZE)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _RESIZE)
            .values(safety_level="destructive", requires_approval=True)
        )

    card = (await g._request(await _start())).proposed_effect

    assert card[ASK_AGAIN_KEY] == [[g._CONNECTOR, _RESIZE, "may", "MEHO rates it destructive"]]


async def test_after_the_step_s_own_approval_the_later_write_step_asks_again(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    """The sentence of the card holds for a covered and an uncovered later write step."""
    _LEVELS[_GRANTED] = "caution"
    await _register(stub_embedding_service, monkeypatch, _DELETE, _GRANTED, _WRITE)
    await seed_grant_row(
        model=ServicePrincipalGrant,
        tenant_id=g._TENANT,
        principal_sub=g._SERVICE,
        op_id=_GRANTED,
        connector_id=g._CONNECTOR,
        expires_at=soon(),
    )
    run_id = await _start()
    await g._approve(run_id, TenantRole.TENANT_ADMIN)

    waits = await g._resume(run_id)

    assert waits.status == "awaiting_approval", waits.error
    _, own = await g._requests()
    assert own.op_id == _DELETE
    assert ASK_AGAIN_KEY not in own.proposed_effect
    assert ASK_AGAIN_NOTE_KEY not in own.proposed_effect
    await g._approve(own.id, TenantRole.TENANT_ADMIN)

    again = await g._resume(own.id)

    assert again.status == "awaiting_approval", again.error
    assert _RAN == [_DELETE, _GRANTED]
    assert [r.op_id for r in await g._requests()] == [_DEPLOY, _DELETE, _WRITE]


async def test_a_step_whose_values_can_make_it_wait_may_ask_again(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    declare_wait_when_set(_TAG, ["force"])
    await _register(stub_embedding_service, monkeypatch, _TAG, _WRITE)

    card = (await g._request(await _start())).proposed_effect

    assert card[ASK_AGAIN_KEY] == [
        [g._CONNECTOR, _TAG, "may", "some values of the call can make it wait for a person"]
    ]
    assert card[ASK_AGAIN_NOTE_KEY] == ASK_AGAIN_NOTE


async def test_a_run_whose_steps_all_go_ahead_under_the_card_has_no_note(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    await _register(stub_embedding_service, monkeypatch, _WRITE)

    card = (await g._request(await _start())).proposed_effect

    assert card["card_steps"] == [[g._CONNECTOR, _WRITE]]
    assert ASK_AGAIN_KEY not in card
    assert ASK_AGAIN_NOTE_KEY not in card


async def test_the_rest_and_mcp_reads_carry_the_note_and_an_old_card_has_none(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    from meho_backplane.api.v1.approvals import _proposed_effect_for

    await _register(stub_embedding_service, monkeypatch, _DELETE, _WRITE)
    request = await g._request(await _start())
    person = g._person("reader-of-cards", TenantRole.TENANT_ADMIN)

    for shown in (
        _proposed_effect_for(person, request),
        _proposed_effect_for(g._service(), request),
        proposed_effect_for_agent(
            request.op_id,
            request.proposed_effect,
            params=None,
            connector_id=g._CONNECTOR,
            tenant=str(request.tenant_id),
        ),
    ):
        assert shown[ASK_AGAIN_KEY] == request.proposed_effect[ASK_AGAIN_KEY]
        assert shown[ASK_AGAIN_NOTE_KEY] == ASK_AGAIN_NOTE

    request.proposed_effect = {
        key: value
        for key, value in request.proposed_effect.items()
        if key not in (ASK_AGAIN_KEY, ASK_AGAIN_NOTE_KEY)
    }
    for shown in (
        _proposed_effect_for(person, request),
        proposed_effect_for_agent(
            request.op_id,
            request.proposed_effect,
            params=None,
            connector_id=g._CONNECTOR,
            tenant=str(request.tenant_id),
        ),
    ):
        assert ASK_AGAIN_KEY not in shown
        assert ASK_AGAIN_NOTE_KEY not in shown


async def _store_row(op_id: str, level: str, *, op_class: str) -> None:
    """A stored row of *op_id* on the run's connector, with a stored class."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                tenant_id=None,
                product="cardpack",
                version="1.x",
                impl_id="cardpack",
                op_id=op_id,
                source_kind="ingested",
                summary="Made-up step.",
                description="Reads something.",
                parameter_schema={"type": "object"},
                safety_level=level,
                requires_approval=False,
                op_class=op_class,
                **g._FACTS,
            )
        )


@pytest.mark.parametrize("high_risk", [True, False], ids=["marked", "not-marked"])
async def test_a_run_on_a_high_risk_target_lists_every_write_step(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock, high_risk: bool
) -> None:
    """The mark of the request's target lists a write step that the rules alone do not."""
    await _register(stub_embedding_service, monkeypatch, _DELETE, _WRITE)
    target = await g._target(high_risk=high_risk)

    card = (await g._request(await _start(target))).proposed_effect

    delete = [g._CONNECTOR, _DELETE, "will", "MEHO counts it as a delete, by its name"]
    if high_risk:
        write = [g._CONNECTOR, _WRITE, "may", "the target is marked high risk"]
        assert card[ASK_AGAIN_KEY] == [delete, write]
    else:
        assert card[ASK_AGAIN_KEY] == [delete]
