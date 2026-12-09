# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A multi-step operation uses the step list of its own connector, at the final step level.

* **The level of a step.** The step gate decides at the level of the shared
  step check (:func:`~meho_backplane.operations.step_level.step_check`): the
  highest of the step's rows and its level in force. A step declared at
  ``caution`` whose built-in row says ``destructive`` is not run at once,
  also when the run itself went ahead with no approval.
* **Two connectors, one operation id.** Two connectors publish the same
  multi-step operation and the same step id, one of them with no version
  (dispatch names it by its product). The approval card, the level in
  force, the check before an agent's call and the role check of a Reader
  each read the list of the connector of the call, in every order of
  registration.
* **The same step on two connectors.** Both walks over the steps (the card
  and the write steps) visit a step once per connector and operation id,
  so the steps of each copy count.

The operations are made up. The handler is in this test file, outside
MEHO's own code, as for a connector package. All names and values are made
up.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import declared_effects, dispatch, governed_subops
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations._preview_steps import has_steps_to_check
from meho_backplane.operations.approved_run_rights import card_steps_of
from meho_backplane.operations.call_level import call_level
from meho_backplane.operations.composite import enforce_subop_policy
from meho_backplane.operations.governed_subops import (
    GovernedSubopSurface,
    register_governed_subops,
)
from meho_backplane.operations.role_floors import asks_for_change
from meho_backplane.operations.step_level import step_check
from meho_backplane.operations.typed_register import register_composite_operation
from meho_backplane.operations.write_steps import WriteStep, declared_write_steps
from meho_backplane.settings import get_settings
from tests import test_card_level_is_the_step_gate_level as g
from tests.test_card_level_is_the_step_gate_level import (
    _env,
    _packs,
    _reset_state,
    stub_embedding_service,
)

#: The fixtures of the shared module, used here by name.
__all__ = ["_env", "_packs", "_reset_state", "stub_embedding_service"]

_RUN = "pack.composite.tidy"
_STEP = "pack.disk.trim"
#: A connector with a version, and one with none: dispatch names it by its product.
_VERSIONED = g._CONNECTOR
_PLAIN = "flatpack"
#: Every step that ran.
_RUNS: list[str] = []


@pytest.fixture(autouse=True)
def _no_runs() -> None:
    _RUNS.clear()


# ---------------------------------------------------------------------------
# The step gate decides at the final level of the step check
# ---------------------------------------------------------------------------


async def _tidy(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Any
) -> Any:
    """One step on ``sidepack`` that the handler declares at ``caution``."""
    del params, dispatch_child
    gated = await enforce_subop_policy(
        operator=operator,
        connector_id=g._OTHER_CONNECTOR,
        op_id=_STEP,
        safety_level="caution",
        requires_approval=False,
        target=target,
        params={"name": "disk-1"},
    )
    if gated is not None:
        return gated
    _RUNS.append(_STEP)
    return {"done": True}


async def _store_row(
    connector_id: str,
    op_id: str,
    level: str,
    *,
    tenant_id: uuid.UUID | None = None,
    kind: str = "typed",
    effect: str = "change",
) -> None:
    """A stored row that declares every fact: built in, or of one tenant."""
    product, version, impl_id = parse_connector_id(connector_id)
    row = EndpointDescriptor(
        tenant_id=tenant_id,
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
        source_kind=kind,
        summary="Made-up operation.",
        description="Made-up operation.",
        parameter_schema={"type": "object"},
        safety_level=level,
        # MEHO registers a ``destructive`` operation only with the approval mark.
        requires_approval=level == "destructive",
        **{**g._FACTS, "effect": effect},
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(row)


async def test_the_step_gate_decides_at_the_final_level_of_the_step_check(
    monkeypatch: pytest.MonkeyPatch, stub_embedding_service: AsyncMock
) -> None:
    """The run goes ahead at once; its step is checked at ``destructive`` and does not run.

    The handler declares the step at ``caution`` and the tenant's row says
    ``caution``, but the built-in row of the step says ``destructive``. The
    run declares no step list, so its own level stays ``caution`` and the
    person runs it with no approval: only the step gate decides the step.
    """
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    await register_composite_operation(
        product="cardpack",
        version="1.x",
        impl_id="cardpack",
        op_id=_RUN,
        handler=_tidy,
        summary="Made-up multi-step operation.",
        description="Runs one step.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution",
        requires_approval=False,
        embedding_service=stub_embedding_service,
        **g._FACTS,
    )
    # The step is on ``sidepack``: the tenant's own row there does not hide the run on ``cardpack``.
    await _store_row(g._OTHER_CONNECTOR, _STEP, "destructive")
    await _store_row(g._OTHER_CONNECTOR, _STEP, "caution", tenant_id=g._TENANT)
    person = g._person("tidier", TenantRole.OPERATOR)

    check = await step_check(
        g._TENANT,
        g._OTHER_CONNECTOR,
        _STEP,
        None,
        machine=False,
        declared=("caution", False),
        params={"name": "disk-1"},
    )
    assert (check.in_force.level, check.level) == ("caution", "destructive")

    result = await dispatch(
        operator=person, connector_id=_VERSIONED, op_id=_RUN, target=None, params={}
    )

    # A ``destructive`` step has no preview binding here, so it is refused, not held.
    assert result.status == "denied", result.error
    assert _RUNS == []
    assert [r.op_id for r in await g._requests() if r.op_id == _STEP] == []


# ---------------------------------------------------------------------------
# Two connectors publish the same operation id, one of them with no version
# ---------------------------------------------------------------------------


async def _two_connectors(monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]) -> None:
    """Both connectors publish the run and its one step, with the same ids.

    On the versioned connector the step changes something. On the connector
    with no version its registration declared it as a read (the record a
    registration writes, under the connector id dispatch uses).
    """
    for connector_id in order:
        register_governed_subops(
            composite_op_id=_RUN, connector_id=connector_id, sub_op_ids=(_STEP,)
        )
    monkeypatch.setitem(declared_effects._READS, (_PLAIN, _STEP), True)
    for connector_id in (_VERSIONED, _PLAIN):
        await _store_row(connector_id, _RUN, "caution", kind="composite", effect="read")
    await _store_row(_VERSIONED, _STEP, "caution")
    await _store_row(_PLAIN, _STEP, "safe", effect="read")


async def _run_row(connector_id: str) -> EndpointDescriptor:
    product, version, impl_id = parse_connector_id(connector_id)
    async with get_sessionmaker()() as session:
        row = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.op_id == _RUN,
                EndpointDescriptor.product == product,
                EndpointDescriptor.version == version,
                EndpointDescriptor.impl_id == impl_id,
            )
        )
        assert row is not None
        session.expunge(row)
        return row


@pytest.mark.parametrize(
    "order", [(_VERSIONED, _PLAIN), (_PLAIN, _VERSIONED)], ids=["plain-last", "plain-first"]
)
async def test_each_connector_gets_its_own_step_list(
    monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    await _two_connectors(monkeypatch, order)
    versioned, plain = await _run_row(_VERSIONED), await _run_row(_PLAIN)

    # The card.
    assert card_steps_of(_RUN, _VERSIONED) == [[_VERSIONED, _STEP]]
    assert card_steps_of(_RUN, _PLAIN) == [[_PLAIN, _STEP]]
    # The level in force: only the versioned run has a write step.
    assert (await call_level(g._TENANT, versioned, None)).level == "dangerous"
    assert (await call_level(g._TENANT, plain, None)).level == "caution"
    # The preview and the check before an agent's call read the same lists.
    assert declared_write_steps(_RUN, _VERSIONED) == [WriteStep(_VERSIONED, _STEP)]
    assert declared_write_steps(_RUN, _PLAIN) == []
    assert has_steps_to_check(versioned) is True
    assert has_steps_to_check(plain) is False
    # The role check of a Reader: the run with only read steps is no change.
    assert asks_for_change(versioned, {}) is True
    assert asks_for_change(plain, {}) is False


# ---------------------------------------------------------------------------
# The same step on two connectors, in one run
# ---------------------------------------------------------------------------


def test_both_walks_visit_a_step_once_per_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two branches each run ``shared`` on another connector; each copy has its own child."""
    hub = "hub-1.x"
    lists = {
        (hub, _RUN): GovernedSubopSurface(hub, ("pack.branch.one", "pack.branch.two")),
        (hub, "pack.branch.one"): GovernedSubopSurface("one-1.x", ("pack.shared",)),
        (hub, "pack.branch.two"): GovernedSubopSurface("two-1.x", ("pack.shared",)),
        ("one-1.x", "pack.shared"): GovernedSubopSurface("one-1.x", ("pack.child.one",)),
        ("two-1.x", "pack.shared"): GovernedSubopSurface("two-1.x", ("pack.child.two",)),
    }
    for key, surface in lists.items():
        monkeypatch.setitem(governed_subops._REGISTRY, key, surface)

    card = card_steps_of(_RUN, hub)
    writes = declared_write_steps(_RUN, hub)

    expected = [
        [hub, "pack.branch.one"],
        [hub, "pack.branch.two"],
        ["one-1.x", "pack.shared"],
        ["two-1.x", "pack.shared"],
        ["one-1.x", "pack.child.one"],
        ["two-1.x", "pack.child.two"],
    ]
    assert sorted(card) == sorted(expected)
    assert sorted(writes) == sorted(WriteStep(*step) for step in expected)
