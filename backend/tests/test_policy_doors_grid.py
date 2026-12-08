# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The default policy of the policy plan, cell by cell, through every way in.

The expected answers come from the owner's policy plan (29 November 2026),
not from the code: each cell names the line of the plan that decides it
(``plan.md`` of the plan, written ``L<n>`` in the test id).

* The grid (L22-L27): ``safe`` runs for every caller; ``caution`` runs for a
  person in the web console and waits for an agent; ``dangerous`` and
  ``destructive`` wait.
* What is ``safe``, every caller may run, also an agent (L35).
* Refusals come from the role: a Reader may not run a change (L39).
* A ``destructive`` operation needs a preview first (L188). The made-up
  ``destructive`` operation has no preview, so its call is refused, and its
  preview says the call waits.
* A hosted agent run never does more than its person may do (L37), so it
  takes the agent column.

Each cell runs for four roles (Reader, Operator, Admin, Platform Admin) and
four logins: a person in the web console, the person's own token, an agent
login and a service login (the plan's three kinds of caller; the last two
are both the plan's service agent, L38 and L399). Each door is a real route:
REST call and preview, MCP ``call_operation`` and ``preview_operation``, the
explain route, and the console's call and preview. A hosted agent run and
the ``system`` caller have no route of their own; they ask the same
meta-tools in process. Each call's audit row names the rule that decided
and the kind of caller (L40).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
import structlog

from meho_backplane.auth.delegation import ACTOR_SUB_KEY, delegated_operator
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from tests._hard_to_undo_helpers import TENANT, add_connector, seed_target
from tests._policy_doors_helpers import (
    CALLER_KIND,
    DOORS,
    Doors,
    audit_rows,
    doors_env,
    preview_rows,
    seed_tenant,
)
from tests.test_policy_switch_cells import _CONNECTOR, _FACTS, _PRODUCT, _op_id, _register

_TARGET = "cell-box-01"
_LEVELS = ("safe", "caution", "dangerous", "destructive")
_ROLES = ("Reader", "Operator", "Admin", "Platform Admin")
_TENANT_ROLE = {
    "Reader": TenantRole.READ_ONLY,
    "Operator": TenantRole.OPERATOR,
    "Admin": TenantRole.TENANT_ADMIN,
    "Platform Admin": TenantRole.TENANT_ADMIN,
}


#: Expected until #7977: each of these Reader cells expects today's door refusal.
#: The call doors ask for the Operator role before the policy gate, so a
#: Reader is refused there: a ``safe`` read, which the plan says runs (L35),
#: and ``vault.kv.read``, which the plan says waits (L63, L82, L26). Each cell
#: is run and must give exactly this refusal; #7977 moves these cells to the
#: plan's answer and removes this list.
READER_DOOR_REFUSAL_UNTIL_7977: frozenset[tuple[str, str, str, str]] = frozenset(
    [("safe", column, "Reader", door) for column, doors in DOORS.items() for door in doors]
    + [
        ("vault.kv.read", "person", "Reader", "console_call"),
        ("vault.kv.read", "personal_agent", "Reader", "rest_call"),
        ("vault.kv.read", "personal_agent", "Reader", "mcp_call"),
    ]
)


def plan_answer(level: str, column: str, role: str) -> tuple[str, str]:
    """The answer of the plan for a call, and the plan lines that decide it."""
    if level == "safe":
        return "run", "L24-L35"
    if role == "Reader":
        return "refuse", "L39"
    if level == "caution":
        return ("run" if column == "person" else "wait"), "L25"
    if level == "dangerous":
        return "wait", "L26"
    return "wait", "L27-L33"


def door_answer(answer: str, level: str, door: str) -> tuple[str, str]:
    """What *door* shows for a call whose answer is *answer*, and the extra plan line."""
    if answer == "refuse":
        return "refuse", ""
    if level == "destructive" and door.endswith("_call"):
        # It needs a preview first; the call names none.
        return "refuse", "+L188"
    if door == "console_preview":
        # The console preview page shows the request, not the answer.
        return "shown", ""
    return answer, ""


def expected_rule(level: str, column: str, answer: str) -> str:
    """The rule id the audit row names for a call that runs or waits."""
    if level == "destructive":
        return "model:destructive_waits"
    if answer == "run":
        return "model:safe_runs" if level == "safe" else "model:person_runs_caution"
    return "model:waits_for_person"


def _grid() -> list[Any]:
    cells = []
    for level in _LEVELS:
        for column, doors in DOORS.items():
            for role in _ROLES:
                answer, lines = plan_answer(level, column, role)
                for door in doors:
                    if door == "rest_explain" and level == "destructive" and answer != "refuse":
                        # Not in the plan: explain knows no preview, and the call
                        # waits with one and is refused without one.
                        continue
                    expect = answer
                    shown, extra = door_answer(answer, level, door)
                    if (level, column, role, door) in READER_DOOR_REFUSAL_UNTIL_7977:
                        expect, shown, extra = "refuse", "refuse", "-door_refuses_until_7977"
                    cells.append(
                        pytest.param(
                            level,
                            column,
                            role,
                            door,
                            expect,
                            shown,
                            id=f"{level}-{column}-{role}-{door}-{lines}{extra}".replace(" ", "_"),
                        )
                    )
    return cells


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The made-up operations, one for each level, and a target that is not high risk."""
    with doors_env(monkeypatch):
        add_connector(_PRODUCT["product"], _PRODUCT["version"], _PRODUCT["impl_id"])
        seed_tenant()

        async def _seed() -> None:
            for level, facts in _FACTS.items():
                await _register(_op_id(level), level, **facts)
            await seed_target(_TARGET, product="cellbox", version="1.x")

        asyncio.run(_seed())
        yield


def _body(level: str) -> dict[str, Any]:
    return {"connector_id": _CONNECTOR, "op_id": _op_id(level), "target": _TARGET, "params": {}}


def _check_rows(rows: list[Any], kind: str | None, rule: str) -> None:
    for row in rows:
        if kind is not None:
            assert row.caller_kind == kind, (row.path, row.caller_kind, row.policy_rule)
        assert row.policy_rule == rule, (row.path, row.caller_kind, row.policy_rule)


@pytest.mark.parametrize(("level", "column", "role", "door", "answer", "shown"), _grid())
def test_each_cell_through_each_door(
    box: None, level: str, column: str, role: str, door: str, answer: str, shown: str
) -> None:
    del box
    got = Doors(column, role).ask(door, _body(level))
    assert got == shown
    if answer == "refuse":
        # L40 names the rule that let a call run; a refused call ran nothing.
        return
    kind = CALLER_KIND[column]
    rule = expected_rule(level, column, answer)
    if door.endswith("_call"):
        rows = audit_rows(_op_id(level))
        assert rows, "a call writes an audit row"
        _check_rows(rows, kind, rule)
    elif door in ("rest_preview", "mcp_preview"):
        _check_rows(preview_rows(), kind, rule)


# -- a hosted agent run and the system caller: the meta-tools in process ----


def _person(role: str) -> Operator:
    return Operator(
        sub=f"hosted-{role}".replace(" ", "-").lower(),
        raw_jwt=".".join(("header", "payload", "signature")),
        tenant_id=TENANT,
        tenant_role=_TENANT_ROLE[role],
        platform_admin=role == "Platform Admin",
        web_session=True,
        token_checked=True,
    )


def _in_process(operator: Operator, door: str, level: str, *, actor: str | None) -> str:
    async def _do() -> dict[str, Any]:
        if actor is None:
            return await _meta(operator, door, level)
        with structlog.contextvars.bound_contextvars(**{ACTOR_SUB_KEY: actor}):
            return await _meta(operator, door, level)

    answer = asyncio.run(_do())
    if door == "inproc_call":
        status = answer.get("status")
        return {"ok": "run", "awaiting_approval": "wait", "denied": "refuse"}.get(
            str(status), f"status {status}: {answer}"
        )
    verdict = answer.get("policy_verdict")
    if verdict is None and answer.get("status") == "denied":
        return "refuse"
    return {"auto-execute": "run", "needs-approval": "wait", "deny": "refuse"}.get(
        str(verdict), f"preview {verdict}: {answer}"
    )


async def _meta(operator: Operator, door: str, level: str) -> dict[str, Any]:
    if door == "inproc_call":
        return await call_operation(operator, _body(level))
    return await preview_operation(operator, _body(level))


def _hosted() -> list[Any]:
    cells = []
    for level in _LEVELS:
        for role in _ROLES:
            answer, lines = plan_answer(level, "service_login", role)
            for door in ("inproc_call", "inproc_preview"):
                shown, extra = door_answer(answer, level, door)
                cells.append(
                    pytest.param(
                        level,
                        role,
                        door,
                        answer,
                        shown,
                        id=f"{level}-hosted_run-{role}-{door}-{lines}+L37{extra}".replace(" ", "_"),
                    )
                )
    return cells


@pytest.mark.parametrize(("level", "role", "door", "answer", "shown"), _hosted())
def test_each_cell_of_a_hosted_agent_run(
    box: None, level: str, role: str, door: str, answer: str, shown: str
) -> None:
    del box
    operator = delegated_operator(_person(role))
    assert _in_process(operator, door, level, actor="agent:cell-helper") == shown
    if door == "inproc_call" and answer != "refuse":
        rows = audit_rows(_op_id(level))
        assert rows, "a call writes an audit row"
        # The plan does not name the kind of caller of a hosted run.
        _check_rows(rows, None, expected_rule(level, "service_login", answer))


@pytest.mark.parametrize("door", ["inproc_call", "inproc_preview"])
def test_the_system_caller_runs_a_safe_read(box: None, door: str) -> None:
    """L35: what is ``safe``, every caller may run. The other levels are not in the plan."""
    del box
    operator = Operator(
        sub="meho-system-job",
        raw_jwt=".".join(("header", "payload", "signature")),
        tenant_id=TENANT,
        tenant_role=TenantRole.OPERATOR,
    )
    assert _in_process(operator, door, "safe", actor=None) == "run"
