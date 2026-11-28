# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, a call that a fixed rule covers waits, for every kind of caller.

A table of made-up operations goes through the real dispatcher, with
sandbox mode on and off: each sign of a fixed rule (each delete name, the
HTTP verb ``DELETE``, ``hard_to_undo``, an address the caller gives, a
change of rights in a target system, the level ``destructive``) and one
shape with no sign, at each risk level, with and without the approval
flag. Each shape is called by a person in the web console, a person with a
token, an agent login and a service login: as a direct call, as the one
step of a multi-step operation, and as a preview.

* With the switch on, no call that a fixed rule covers runs at once. A
  direct call and a step give the same answer, and a waiting request names
  the rule ``floor:<id>``.
* In every cell, nothing waits less than with the switch off, and a
  refusal stays a refusal.
* The preview gives the same answer as the call. The call sends the hash
  of the preview, as a real caller does for a ``destructive`` call. Such a
  call is then refused after the gate, because the made-up operation
  states no blast radius; the gate's answer was a wait, as in the preview.
* A ``destructive`` step has no preview: the step gate refuses it before
  any wait, with the switch in both states. Every other step gets the
  answer of the direct call.

All names and values are made up.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.policy.fixed_rules import FIXED_RULES, fixed_rule_for
from tests import _fixed_rules_table_helpers as t
from tests._hard_to_undo_helpers import custom_policy, finish, start
from tests._sandbox_mode_helpers import turn_sandbox_mode_off, turn_sandbox_mode_on

pytestmark = pytest.mark.asyncio

_TABLE = t.shapes()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    start(monkeypatch)
    reset_dispatcher_caches()
    t.CURRENT.clear()
    t.RAN.clear()
    yield
    turn_sandbox_mode_off(monkeypatch)
    reset_dispatcher_caches()
    t.CURRENT.clear()
    t.RAN.clear()
    finish()


async def _rule_of(shape: t.Shape, kind: str) -> str | None:
    """The fixed rule of *shape* for *kind*, read from its stored row with the switch as set."""
    row = await lookup_descriptor(
        tenant_id=t.TENANT,
        product=t.PRODUCT,
        version=t.VERSION,
        impl_id=t.PRODUCT,
        op_id=shape.op_id,
    )
    assert row is not None
    return fixed_rule_for(row, t.caller(kind))


async def _cells() -> dict[tuple[str, str, str], tuple[str, str | None]]:
    """Every cell of the table: (caller, op id, how) -> (status, rule of the waiting request)."""
    cells: dict[tuple[str, str, str], tuple[str, str | None]] = {}
    for shape in _TABLE:
        for kind in t.CALLERS:
            previewed, preview_hash = await t.preview(kind, shape.op_id)
            cells[(kind, shape.op_id, "preview")] = (previewed, None)
            for how in ("direct", "step"):
                t.CURRENT[:] = [shape]
                if how == "direct":
                    status, request_id = await t.call(kind, shape.op_id, preview_hash)
                else:
                    status, request_id = await t.call(kind, t.RUN_OP)
                rule = await t.request_rule(request_id) if request_id else None
                cells[(kind, shape.op_id, how)] = (status, rule)
    return cells


@pytest.mark.parametrize("sandbox", [False, True], ids=["sandbox_off", "sandbox_on"])
async def test_each_fixed_rule_holds_for_every_caller_and_nothing_waits_less(
    monkeypatch: pytest.MonkeyPatch, sandbox: bool
) -> None:
    if sandbox:
        turn_sandbox_mode_on(monkeypatch)
    custom_policy(monkeypatch, on=True)
    await t.register_all(_TABLE)

    custom_policy(monkeypatch, on=False)
    off = await _cells()
    custom_policy(monkeypatch, on=True)
    on = await _cells()
    rules = {
        (kind, shape.op_id): await _rule_of(shape, kind) for shape in _TABLE for kind in t.CALLERS
    }

    problems: list[str] = []
    for (kind, op_id, how), (status, request_rule) in on.items():
        cell = f"caller={kind} op={op_id} how={how}"
        before = off[(kind, op_id, how)][0]
        if t.RANK[status] < t.RANK[before] or (before == "denied" and status != "denied"):
            problems.append(f"{cell}: waits less with the switch on ({before} -> {status})")
        rule = rules[(kind, op_id)]
        if rule is None:
            continue
        if status == "ok":
            problems.append(f"{cell}: runs at once although floor:{rule} holds")
        if how != "preview" and status == "awaiting_approval" and request_rule != f"floor:{rule}":
            problems.append(f"{cell}: the request names {request_rule}, not floor:{rule}")
        direct = on[(kind, op_id, "direct")][0]
        # The preview shows the gate's wait of a call that is refused after the gate.
        gate_waited = (status, direct) == ("awaiting_approval", t.AFTER_GATE)
        if how == "preview" and status != direct and not gate_waited:
            problems.append(f"{cell}: the preview says {status}, the call {direct}")
        # A destructive step has no preview, so the step gate refuses it
        # before any wait, with the switch in both states: stricter.
        refused_step = status == "denied" and direct == t.AFTER_GATE
        same = on[(kind, op_id, "direct")] == (status, request_rule)
        if how == "step" and not same and not refused_step:
            problems.append(f"{cell}: the step gets {status}, the direct call {direct}")
    assert not problems, f"{len(problems)} cells differ:\n" + "\n".join(problems[:30])

    signed = [
        shape for shape in _TABLE if shape.name != "box.resize" or shape.level == "destructive"
    ]
    assert all(rules[(kind, s.op_id)] for s in signed for kind in t.CALLERS)
    assert not any(rules[(kind, s.op_id)] for s in _TABLE if s not in signed for kind in t.CALLERS)
    # A destructive call is refused after the gate here (see above), so no
    # request names floor:destructive_waits; the cells check that it never runs.
    assert {on[key][1] for key in on if on[key][1]} >= {
        "floor:delete_waits",
        "floor:caller_address_waits",
        "floor:target_rights_waits",
    }
    assert set(rules.values()) - {None} <= set(FIXED_RULES)
