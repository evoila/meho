# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The card and the step gate ask one function for the level of a step.

:func:`~meho_backplane.operations.step_level.step_check` works out the level
a step is checked at. The step gate calls it when the step runs, and the
level in force of a multi-step operation calls it for each declared step.
So the approval card shows what each step is checked at:

* **Two connectors, one operation id.** Both connectors declare the same
  step, and only one marks it "a person approves each call". The steps of
  both lists count for a run on either connector, and each step is checked
  on both connectors: it is not left off the card, because it does not
  wait on every call on the other connector. In every order of
  registration.
* **A built-in row and a tenant row.** With ``CUSTOM_POLICY`` on the step
  check reads both rows of a step, and the card says the highest level.
* **A policy rule for a step with no stored row.** A classification that
  raises the step raises the card.
* **A step on another connector.** The preview checks each step on the
  connector its list names and on the connector of the call.

Each case runs through the real park, approve and resume. The operations
are made up. Their handlers are in this test file, outside MEHO's own code,
as for a connector package. All names and values are made up.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict, TenantPolicy
from meho_backplane.op_classes import declare_per_call_approval
from meho_backplane.operations import dispatch
from meho_backplane.operations._preview_steps import preview_step_verdict
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.approval_queue import ApprovalError
from meho_backplane.operations.call_level import call_level
from meho_backplane.operations.composite import enforce_subop_policy
from meho_backplane.operations.governed_subops import register_governed_subops
from meho_backplane.operations.typed_register import register_composite_operation
from meho_backplane.operations.write_steps import (
    WRITE_STEP_LEVEL,
    WriteStep,
    declared_write_steps,
)
from meho_backplane.policy.stamp import take_rule
from meho_backplane.settings import get_settings
from tests import test_card_level_is_the_step_gate_level as g
from tests._people_behind_helpers import give_service_a_known_person
from tests.test_card_level_is_the_step_gate_level import (
    _env,
    _packs,
    _reset_state,
    stub_embedding_service,
)

#: The fixtures of the shared module, used here by name.
__all__ = ["_env", "_packs", "_reset_state", "stub_embedding_service"]

_RUN = "pack.composite.resize"
_STEP = "PUT:/v1/disks/{id}"
_CONNECTORS = {"cardpack": g._CONNECTOR, "sidepack": g._OTHER_CONNECTOR}
#: Every step that ran, with the connector it ran on.
_RUNS: list[tuple[str, str]] = []


async def _run_step(operator: Operator, target: Any, connector_id: str) -> Any:
    """One write step on *connector_id*, checked at the level a connector package passes."""
    gated = await enforce_subop_policy(
        operator=operator,
        connector_id=connector_id,
        op_id=_STEP,
        safety_level=WRITE_STEP_LEVEL,
        requires_approval=False,
        target=target,
        params={"name": "disk-1"},
    )
    if gated is not None:
        return gated
    _RUNS.append((connector_id, _STEP))
    return {"done": True}


async def _step_on_cardpack(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Any
) -> Any:
    del params, dispatch_child
    return await _run_step(operator, target, g._CONNECTOR)


async def _step_on_sidepack(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Any
) -> Any:
    del params, dispatch_child
    return await _run_step(operator, target, g._OTHER_CONNECTOR)


_HANDLERS = {"cardpack": _step_on_cardpack, "sidepack": _step_on_sidepack}


@pytest.fixture(autouse=True)
def _no_runs() -> None:
    _RUNS.clear()


async def _register_run(stub: AsyncMock, product: str, *, steps_on: str | None = None) -> None:
    """The run at ``caution`` on *product*; its handler runs the step on *steps_on*."""
    await register_composite_operation(
        product=product,
        version="1.x",
        impl_id=product,
        op_id=_RUN,
        handler=_HANDLERS[steps_on or product],
        summary="Made-up multi-step operation.",
        description="Runs one step.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution",
        requires_approval=False,
        embedding_service=stub,
        **g._FACTS,
    )


async def _add_step_row(product: str, level: str, tenant_id: uuid.UUID | None = None) -> None:
    """A stored row of the step that declares every fact: built in, or of one tenant."""
    row = EndpointDescriptor(
        tenant_id=tenant_id,
        product=product,
        version="1.x",
        impl_id=product,
        op_id=_STEP,
        source_kind="typed",
        summary="Made-up step.",
        description="Changes something.",
        parameter_schema={"type": "object"},
        safety_level=level,
        # MEHO registers a ``destructive`` operation only with the approval mark.
        requires_approval=level == "destructive",
        **g._FACTS,
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(row)


async def _run_row(product: str) -> EndpointDescriptor:
    async with get_sessionmaker()() as session:
        row = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.op_id == _RUN, EndpointDescriptor.product == product
            )
        )
        assert row is not None
        session.expunge(row)
        return row


async def _start(product: str, target: Any = None) -> uuid.UUID:
    """A service login starts the run on *product*; the whole run waits once."""
    await give_service_a_known_person(g._TENANT, g._SERVICE)
    first = await dispatch(
        operator=g._service(),
        connector_id=_CONNECTORS[product],
        op_id=_RUN,
        target=target,
        params={},
    )
    assert first.status == "awaiting_approval", first.error
    return uuid.UUID(first.extras["approval_request_id"])


# ---------------------------------------------------------------------------
# Two connectors publish the same operation id
# ---------------------------------------------------------------------------


async def _two_connectors(stub: AsyncMock, order: tuple[str, str]) -> None:
    """Both connectors publish the run and the step; only ``sidepack`` marks the step."""
    declare_per_call_approval([_STEP], product="sidepack", impl_id="sidepack")
    for product in order:
        register_governed_subops(
            composite_op_id=_RUN, connector_id=_CONNECTORS[product], sub_op_ids=(_STEP,)
        )
    for product in _CONNECTORS:
        await _register_run(stub, product)
        await _add_step_row(product, "caution")


_ORDERS = pytest.mark.parametrize(
    "order", [("cardpack", "sidepack"), ("sidepack", "cardpack")], ids=["marked-last", "marked-1st"]
)


@_ORDERS
async def test_a_run_on_either_connector_counts_the_step_of_both_lists_at_the_stricter_check(
    stub_embedding_service: AsyncMock, order: tuple[str, str]
) -> None:
    await _two_connectors(stub_embedding_service, order)

    plain = await call_level(g._TENANT, await _run_row("cardpack"), None)
    marked = await call_level(g._TENANT, await _run_row("sidepack"), None)

    # The step counts on both runs, at ``dangerous``. On ``sidepack`` every call of
    # it waits for a person, and on the same level that check counts: every call
    # of the run waits for a person too.
    assert (plain.level, plain.reasons) == (
        "dangerous",
        (
            "code_level",
            f"highest_step:{_STEP}",
            f"step_always_waits:{_STEP}",
            "declared_write_step",
        ),
    )
    assert plain.always_waits
    assert marked.level == "dangerous"
    assert f"step_always_waits:{_STEP}" in marked.reasons
    assert marked.always_waits
    assert sorted(declared_write_steps(_RUN)) == sorted(
        WriteStep(connector_id, _STEP) for connector_id in _CONNECTORS.values()
    )


@_ORDERS
async def test_one_approval_covers_the_step_on_the_connector_that_did_not_mark_it(
    stub_embedding_service: AsyncMock, order: tuple[str, str]
) -> None:
    await _two_connectors(stub_embedding_service, order)

    run_id = await _start("cardpack")

    card = (await g._request(run_id)).proposed_effect
    assert card["safety_level"] == "dangerous"
    assert sorted(card["card_steps"]) == [[g._CONNECTOR, _STEP], [g._OTHER_CONNECTOR, _STEP]]
    await g._approve(run_id, TenantRole.OPERATOR)

    second = await g._resume(run_id)

    assert second.status == "ok", second.error
    assert _RUNS == [(g._CONNECTOR, _STEP)]
    # No step waited for a second approval.
    assert [r.id for r in await g._requests()] == [run_id]


@_ORDERS
async def test_the_marked_step_waits_once_for_its_own_approval_on_its_connector(
    stub_embedding_service: AsyncMock, order: tuple[str, str]
) -> None:
    await _two_connectors(stub_embedding_service, order)

    run_id = await _start("sidepack")

    # The card counts the step: on ``cardpack`` it does not wait on every call.
    card = (await g._request(run_id)).proposed_effect
    assert card["safety_level"] == "dangerous"
    assert sorted(card["card_steps"]) == [[g._CONNECTOR, _STEP], [g._OTHER_CONNECTOR, _STEP]]
    await g._approve(run_id, TenantRole.OPERATOR)

    second = await g._resume(run_id)

    assert second.status == "awaiting_approval", second.error
    assert _RUNS == []
    [_, own] = await g._requests()
    assert (own.op_id, own.connector_id) == (_STEP, g._OTHER_CONNECTOR)
    await g._approve(own.id, TenantRole.OPERATOR)

    third = await g._resume(own.id)

    assert third.status == "ok", third.error
    assert _RUNS == [(g._OTHER_CONNECTOR, _STEP)]
    assert len(await g._requests()) == 2


# ---------------------------------------------------------------------------
# A built-in row and a tenant row of one step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("built_in", "card_level"), [("destructive", "destructive"), ("caution", "dangerous")]
)
async def test_the_card_says_the_highest_level_of_the_rows_the_step_check_reads(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    built_in: str,
    card_level: str,
) -> None:
    """The tenant's own row says ``caution``; the built-in row of the same step counts too.

    The step is on ``sidepack``, so the tenant's own row there does not
    hide the run on ``cardpack``.
    """
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    register_governed_subops(
        composite_op_id=_RUN, connector_id=g._OTHER_CONNECTOR, sub_op_ids=(_STEP,)
    )
    await _register_run(stub_embedding_service, "cardpack", steps_on="sidepack")
    await _add_step_row("sidepack", built_in)
    await _add_step_row("sidepack", "caution", g._TENANT)

    run_id = await _start("cardpack")

    card = (await g._request(run_id)).proposed_effect
    assert card["safety_level"] == card_level
    assert card["registered_level"] == "caution"
    if card_level == "destructive":
        # An Operator may not approve what the step is checked at.
        with pytest.raises(ApprovalError):
            await g._approve(run_id, TenantRole.OPERATOR)
        assert _RUNS == []
        return
    await g._approve(run_id, TenantRole.OPERATOR)

    second = await g._resume(run_id)

    assert second.status == "ok", second.error
    assert _RUNS == [(g._OTHER_CONNECTOR, _STEP)]
    assert [r.id for r in await g._requests()] == [run_id]


# ---------------------------------------------------------------------------
# A policy rule that raises a step with no stored row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("rule", "card_level"), [(True, "destructive"), (False, "dangerous")])
async def test_a_policy_rule_that_raises_a_step_with_no_stored_row_raises_the_card(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    rule: bool,
    card_level: str,
) -> None:
    """A rule of the install that matches only the step sets it to ``destructive``."""
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    if rule:
        document = {"classifications": [{"match": {"op": _STEP}, "risk": "destructive"}]}
        async with get_sessionmaker()() as session, session.begin():
            session.add(TenantPolicy(tenant_id=None, document=document, set_by_sub="fixture"))
    register_governed_subops(composite_op_id=_RUN, connector_id=g._CONNECTOR, sub_op_ids=(_STEP,))
    await _register_run(stub_embedding_service, "cardpack")
    target = await g._target(high_risk=False)

    run_id = await _start("cardpack", target)

    card = (await g._request(run_id)).proposed_effect
    assert card["safety_level"] == card_level
    assert card["registered_level"] == "caution"
    if rule:
        with pytest.raises(ApprovalError):
            await g._approve(run_id, TenantRole.OPERATOR)
        assert _RUNS == []
        return
    await g._approve(run_id, TenantRole.OPERATOR)

    second = await g._resume(run_id)

    assert second.status == "ok", second.error
    assert _RUNS == [(g._CONNECTOR, _STEP)]
    assert [r.id for r in await g._requests()] == [run_id]


# ---------------------------------------------------------------------------
# A step on another connector than the run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("marked_on", ["sidepack", "cardpack"])
async def test_the_preview_checks_a_step_on_the_connector_of_its_list_and_of_the_call(
    stub_embedding_service: AsyncMock, marked_on: str
) -> None:
    """The run is on ``cardpack``; its list names the step on ``sidepack``.

    The step is checked on both connectors. On the same level, the check
    that waits on every call counts, on either connector.
    """
    declare_per_call_approval([_STEP], product=marked_on, impl_id=marked_on)
    register_governed_subops(
        composite_op_id=_RUN, connector_id=g._OTHER_CONNECTOR, sub_op_ids=(_STEP,)
    )
    await _register_run(stub_embedding_service, "cardpack", steps_on="sidepack")
    for product in _CONNECTORS:
        await _add_step_row(product, "caution")
    person = g._person("previewer", TenantRole.OPERATOR)
    assert declared_write_steps(_RUN) == [WriteStep(g._OTHER_CONNECTOR, _STEP)]

    found = await preview_step_verdict(
        operator=person, op_id=_RUN, connector_id=g._CONNECTOR, target=None
    )
    kept = take_rule()

    assert found is not None
    assert found[0] is PermissionVerdict.NEEDS_APPROVAL
    assert kept is not None
    assert kept.label() == "model:always_waits"


async def test_the_preview_and_the_call_wait_for_the_run_when_one_connector_marks_its_step(
    stub_embedding_service: AsyncMock,
) -> None:
    """The step counts for the run: it does not wait on every call on ``cardpack``.

    So the whole run waits for a person, in the preview and in the call.
    """
    declare_per_call_approval([_STEP], product="sidepack", impl_id="sidepack")
    register_governed_subops(
        composite_op_id=_RUN, connector_id=g._OTHER_CONNECTOR, sub_op_ids=(_STEP,)
    )
    await _register_run(stub_embedding_service, "cardpack", steps_on="sidepack")
    for product in _CONNECTORS:
        await _add_step_row(product, "caution")
    person = g._person("previewer", TenantRole.OPERATOR)

    preview = await preview_dispatch(
        operator=person, connector_id=g._CONNECTOR, op_id=_RUN, target=None, params={}
    )

    assert preview["policy_verdict"] == "needs-approval"

    # The call does what the preview said: the run waits before any step runs.
    first = await dispatch(
        operator=person, connector_id=g._CONNECTOR, op_id=_RUN, target=None, params={}
    )

    assert first.status == "awaiting_approval", first.error
    assert _RUNS == []
    [own] = await g._requests()
    assert (own.op_id, own.connector_id) == (_RUN, g._CONNECTOR)
