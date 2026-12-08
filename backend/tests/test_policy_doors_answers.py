# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Answers of the policy plan beyond the grid, through the real routes.

Each cell names the line of the owner's policy plan (29 November 2026,
``plan.md``) or planning's decision that gives its answer, in the test id:

* A Reader is refused only for a change (L39). A read stays a read at any
  level (L63): ``vault.kv.read`` reads a secret value, so it is
  ``dangerous`` (L82) and waits for a person (L26); until #7977 the call
  doors refuse a Reader first. ``targets.probe`` declares a change, so a
  Reader is refused.
* A machine login below the role an operation needs waits for a person
  with that role, as on main (planning's decision for the switch); a person
  below it is refused (L39). An agent rule of the policy file does not
  change that.
* A call that only its target raises to ``destructive`` waits for an
  Admin, also with no preview (the project owner's decision of
  8 December 2026): an Operator's approve is refused, an Admin's is taken.

The operations are the built-in ones (``vault.kv.read``, ``targets.probe``,
``spaces.assign``) and one made-up change of rights.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select, update

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor, Target, TenantPolicy
from meho_backplane.policy.document import document_of, parse_policy_file
from meho_backplane.policy.store import connector_id_of
from tests._hard_to_undo_helpers import TENANT, add_connector, seed_target
from tests._policy_doors_helpers import CALLER_KIND, Doors, audit_rows, doors_env, seed_tenant
from tests.approval_table import register_all_descriptors
from tests.test_policy_doors_grid import READER_DOOR_REFUSAL_UNTIL_7977
from tests.test_policy_doors_grid import _grid as grid_cells
from tests.test_policy_switch_cells import _CONNECTOR, _NONE, _PRODUCT, _register

_VAULT = "cell-vault-01"
_BOX = "cell-box-01"
_RIGHTS = "cellbox.member.add"


@pytest.fixture
def built_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Every built-in operation, a Vault target and a made-up box target.

    Gives the connector id of each operation the cells use.
    """
    with doors_env(monkeypatch):
        seed_tenant()
        rows = asyncio.run(register_all_descriptors())
        wanted = {"vault.kv.read", "targets.probe", "spaces.assign"}
        ids: dict[str, str] = {}
        for row in rows:
            if row.op_id in wanted and row.tenant_id is None:
                ids[row.op_id] = connector_id_of(row)
                add_connector(row.product, row.version, row.impl_id)
        assert set(ids) == wanted, ids

        async def _targets() -> None:
            await seed_target(_VAULT, product="vault", version="1.x")
            await seed_target(_BOX, product="cellbox", version="1.x")

        asyncio.run(_targets())
        yield ids


def _call(ids: dict[str, str], op_id: str) -> dict[str, Any]:
    if op_id == "vault.kv.read":
        return {
            "connector_id": ids[op_id],
            "op_id": op_id,
            "target": _VAULT,
            "params": {"path": "app/config"},
        }
    if op_id == "targets.probe":
        return {"connector_id": ids[op_id], "op_id": op_id, "params": {"name": _BOX}}
    params = {
        "space_id": "00000000-0000-0000-0000-00000000c311",
        "kind": "fact",
        "name": "cell fact",
        "reason": "the cells of the policy plan",
    }
    return {"connector_id": ids[op_id], "op_id": op_id, "params": params}


# -- a Reader and reads above safe -------------------------------------------


_READER_READS = [
    pytest.param(op_id, column, door, id=f"Reader_reads_above_safe-{op_id}-{column}-{door}-{lines}")
    for op_id, lines in (
        ("vault.kv.read", "L39+L63+L82+L26-door_refuses_until_7977"),
        # It declares a change, so a Reader is refused.
        ("targets.probe", "L39"),
    )
    for column, door in (
        ("person", "console_call"),
        ("personal_agent", "rest_call"),
        ("personal_agent", "mcp_call"),
    )
]


@pytest.mark.parametrize(("op_id", "column", "door"), _READER_READS)
def test_a_reader_s_read_above_safe(
    built_in: dict[str, str], op_id: str, column: str, door: str
) -> None:
    got = Doors(column, "Reader").ask(door, _call(built_in, op_id))
    if (
        op_id,
        column,
        "Reader",
        door,
    ) in READER_DOOR_REFUSAL_UNTIL_7977 or op_id == "targets.probe":
        assert got == "refuse"
        return
    assert got == "wait"
    rows = audit_rows(op_id)
    assert rows, "a call writes an audit row"
    assert {(row.caller_kind, row.policy_rule) for row in rows} == {
        (CALLER_KIND[column], "model:waits_for_person")
    }


def test_the_list_of_reader_cells_that_wait_for_7977_holds_21_cells_of_the_tables() -> None:
    """The list names only real cells of the tables, and all 21 of them."""
    built = {tuple(cell.values[:4]) for cell in grid_cells()}
    built |= {(p.values[0], p.values[1], "Reader", p.values[2]) for p in _READER_READS}
    assert len(READER_DOOR_REFUSAL_UNTIL_7977) == 21
    assert built >= READER_DOOR_REFUSAL_UNTIL_7977


# -- below the role an operation needs ---------------------------------------


_AGENT_RULE = (
    "policy: v1\nagents:\n"
    "  - {name: bots, caller: service_agent, roles: [Admin, Operator], up_to: dangerous}\n"
)


_INSTALL_LIMITS = "policy: v1\nlimits: {personal_agent: dangerous, service_agent: caution}\n"


def _document(text: str) -> dict[str, Any]:
    parsed = parse_policy_file(text.encode())
    assert parsed.model is not None, parsed.mistakes
    return document_of(parsed.model)


def _store_agent_rule() -> None:
    """The install lets agents reach ``caution``; the tenant lets service agents run it."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                TenantPolicy(
                    tenant_id=None, document=_document(_INSTALL_LIMITS), set_by_sub="admin"
                )
            )
            session.add(
                TenantPolicy(tenant_id=TENANT, document=_document(_AGENT_RULE), set_by_sub="admin")
            )

    asyncio.run(_do())


_BELOW_ROLE = [
    pytest.param(
        column,
        door,
        rule,
        answer,
        id=f"below_role-spaces.assign-{column}-Operator-{door}-{rule}-{lines}",
    )
    for rule in ("no_agent_rule", "agent_rule")
    for column, door, answer, lines in (
        ("person", "console_call", "refuse", "L39"),
        ("personal_agent", "rest_call", "refuse", "L39"),
        ("personal_agent", "mcp_call", "refuse", "L39"),
        ("agent_login", "rest_call", "wait", "decision_waits_as_on_main"),
        ("agent_login", "mcp_call", "wait", "decision_waits_as_on_main"),
        ("service_login", "rest_call", "wait", "decision_waits_as_on_main"),
        ("service_login", "mcp_call", "wait", "decision_waits_as_on_main"),
    )
]


@pytest.mark.parametrize(("column", "door", "rule", "answer"), _BELOW_ROLE)
def test_a_caller_below_the_operation_s_role(
    built_in: dict[str, str], column: str, door: str, rule: str, answer: str
) -> None:
    """``spaces.assign`` needs the Admin role; an Operator asks for it."""
    if rule == "agent_rule":
        _store_agent_rule()
    got = Doors(column, "Operator").ask(door, _call(built_in, "spaces.assign"))
    assert got == answer
    if answer == "wait":
        rows = audit_rows("spaces.assign")
        assert rows, "a call writes an audit row"
        assert {row.caller_kind for row in rows} == {CALLER_KIND[column]}
        assert all(row.policy_rule is not None for row in rows)


# -- raised to destructive by a high-risk target ------------------------------


@pytest.fixture
def rights_box(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A made-up ``dangerous`` change of rights, and the box target marked high risk."""
    with doors_env(monkeypatch):
        add_connector(_PRODUCT["product"], _PRODUCT["version"], _PRODUCT["impl_id"])
        seed_tenant()

        async def _seed() -> None:
            await _register(
                _RIGHTS, "dangerous", **{**_NONE, "effect": "change", "changes_rights": True}
            )
            target_id = await seed_target(_BOX, product="cellbox", version="1.x")
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(
                    update(Target).where(Target.id == target_id).values(high_risk=True)
                )

        asyncio.run(_seed())
        yield


# A call that only its target raises to destructive waits for an Admin, also with no preview
# (the project owner's decision of 8 December 2026).
_RAISED = [
    pytest.param(
        column,
        role,
        door,
        id=f"raised_to_destructive-high_risk-no_preview-{column}-{role}-{door}-owner_8_Dec".replace(
            " ", "_"
        ),
    )
    for column, role, door in (
        ("person", "Admin", "console_call"),
        ("personal_agent", "Admin", "rest_call"),
        ("personal_agent", "Admin", "mcp_call"),
        ("service_login", "Admin", "rest_call"),
        ("service_login", "Admin", "mcp_call"),
        ("agent_login", "Operator", "rest_call"),
    )
]


def _request_ids() -> list[str]:
    async def _read() -> list[str]:
        async with get_sessionmaker()() as session:
            return [str(row.id) for row in (await session.scalars(select(ApprovalRequest))).all()]

    return asyncio.run(_read())


@pytest.mark.parametrize(("column", "role", "door"), _RAISED)
def test_a_call_its_target_raises_to_destructive_waits_for_an_admin_also_with_no_preview(
    rights_box: None, column: str, role: str, door: str
) -> None:
    del rights_box
    body = {"connector_id": _CONNECTOR, "op_id": _RIGHTS, "target": _BOX, "params": {}}
    assert Doors(column, role).ask(door, body) == "wait"
    rows = audit_rows(_RIGHTS)
    assert rows, "a call writes an audit row"
    assert {row.policy_rule for row in rows} == {"model:destructive_waits"}
    (request_id,) = _request_ids()
    assert Doors("person", "Operator").approve(request_id) == 403
    assert Doors("person", "Admin").approve(request_id) == 200


def test_the_cells_use_the_stored_rows(built_in: dict[str, str]) -> None:
    """A control: the built-in operations of the cells are stored with their levels."""

    async def _levels() -> dict[str, str]:
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(select(EndpointDescriptor))).all()
        return {
            r.op_id: r.safety_level for r in rows if r.op_id in built_in and r.tenant_id is None
        }

    assert asyncio.run(_levels()) == {
        "vault.kv.read": "dangerous",
        "targets.probe": "caution",
        "spaces.assign": "caution",
    }
