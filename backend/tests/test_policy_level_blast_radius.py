# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of an operation that cannot be undone (``policy/level.py``).

Pure: no database and no call path. A row stored below ``destructive`` that
cannot be undone is ``destructive`` when its preview gives the "what else is
affected" block, and ``dangerous`` with every call waiting for a person when
it does not. A row stored as ``destructive`` stays ``destructive``.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.level_exceptions import NO_BLAST_RADIUS_PREVIEW_YET
from meho_backplane.policy.level import LevelInForce, Step, level_in_force
from meho_backplane.policy.meho_itself import MEHO_OWN_CONNECTORS
from meho_backplane.policy.model import AgentLimits, ModelAnswer, PolicyCells, column_of, decide

_TABLE = Path(__file__).parent / "snapshots" / "approval_table.json"

#: Every fact declared as no, for an operation that changes something.
_FACTS: dict[str, Any] = {
    "effect": "change",
    "credential": "none",
    "changes_rights": False,
    "caller_address": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}


def _row(
    level: str,
    *,
    op_id: str = "pkg.widget.purge",
    source_kind: str = "typed",
    **facts: Any,
) -> EndpointDescriptor:
    """A row of a made-up connector package, with every fact declared."""
    return EndpointDescriptor(
        product="pkg",
        version="1.x",
        impl_id="pkg",
        op_id=op_id,
        source_kind=source_kind,
        safety_level=level,
        requires_approval=level in ("dangerous", "destructive"),
        parameter_schema={"type": "object", "properties": {}},
        tags=[],
        **{**_FACTS, **facts},
    )


def _purge(level: str = "dangerous", **facts: Any) -> EndpointDescriptor:
    return _row(level, deletes=True, cannot_be_undone=True, **facts)


def _answer_for_an_agent(answer: LevelInForce) -> ModelAnswer:
    """What a service agent with every cell on "run" and a standing grant gets."""
    column = column_of("service_agent")
    assert column is not None
    cells = PolicyCells(
        personal_agent_caution="run",
        personal_agent_dangerous="run",
        service_agent_caution="run",
        service_agent_dangerous="run",
    )
    limits = AgentLimits(personal_agent="dangerous", service_agent="dangerous")
    return decide(
        answer.level,
        column,
        "operator",
        cells,
        limits,
        None,
        "standing_grant",
        always_waits=answer.always_waits,
    )


def test_a_package_row_that_cannot_be_undone_is_destructive_with_the_block() -> None:
    answer = level_in_force(_purge(), high_risk=False, has_preview=True)
    assert answer == LevelInForce("destructive", ("cannot_be_undone",))
    assert _answer_for_an_agent(answer) == ModelAnswer("wait", "model:destructive_waits")


def test_a_package_row_that_cannot_be_undone_is_dangerous_and_waits_without_the_block() -> None:
    answer = level_in_force(_purge(), high_risk=False, has_preview=False)
    assert answer == LevelInForce(
        "dangerous", ("cannot_be_undone", "no_blast_radius_preview"), always_waits=True
    )
    assert _answer_for_an_agent(answer) == ModelAnswer("wait", "model:always_waits")


@pytest.mark.parametrize("stored", ["safe", "caution", "dangerous"])
def test_the_rule_never_goes_below_the_registered_level(stored: str) -> None:
    for has_preview in (True, False):
        answer = level_in_force(_purge(stored), high_risk=False, has_preview=has_preview)
        assert answer.level in ("dangerous", "destructive"), (stored, has_preview)


@pytest.mark.parametrize("source_kind", ["typed", "composite", "ingested"])
def test_a_row_stored_as_destructive_stays_destructive_with_and_without_the_block(
    source_kind: str,
) -> None:
    for has_preview in (True, False):
        answer = level_in_force(
            _purge("destructive", source_kind=source_kind),
            high_risk=False,
            has_preview=has_preview,
        )
        assert answer.level == "destructive", (source_kind, has_preview)
        assert answer.always_waits is False


def test_a_row_that_can_be_undone_keeps_its_level() -> None:
    row = _row("dangerous", deletes=True)
    for has_preview in (True, False):
        assert level_in_force(row, high_risk=False, has_preview=has_preview) == LevelInForce(
            "dangerous", ("code_level",)
        )


def test_an_imported_row_raised_by_its_facts_gives_the_same_two_answers() -> None:
    row = _purge(source_kind="ingested", op_id="DELETE:/widgets/{id}")
    assert level_in_force(row, high_risk=False, has_preview=True) == LevelInForce(
        "destructive", ("imported_by_table",)
    )
    assert level_in_force(row, high_risk=False, has_preview=False) == LevelInForce(
        "dangerous", ("imported_by_table", "imported_no_preview"), always_waits=True
    )


def test_a_multi_step_operation_with_such_a_step() -> None:
    flow = _row("caution", op_id="pkg.flow.cleanup", source_kind="composite")
    marked = level_in_force(
        flow,
        high_risk=False,
        steps=[("pkg.widget.purge", Step(_purge(), high_risk=False, has_preview=True))],
    )
    assert marked == LevelInForce("destructive", ("code_level", "highest_step:pkg.widget.purge"))
    unmarked = level_in_force(
        flow,
        high_risk=False,
        steps=[("pkg.widget.purge", Step(_purge(), high_risk=False, has_preview=False))],
    )
    assert unmarked == LevelInForce(
        "dangerous",
        (
            "code_level",
            "highest_step:pkg.widget.purge",
            "step_always_waits:pkg.widget.purge",
        ),
        always_waits=True,
    )
    assert _answer_for_an_agent(unmarked) == ModelAnswer("wait", "model:always_waits")


def test_a_step_uses_its_own_fact_not_the_one_of_the_operation() -> None:
    flow = _row("caution", op_id="pkg.flow.cleanup", source_kind="composite")
    answer = level_in_force(
        flow,
        high_risk=False,
        steps=[("pkg.widget.purge", Step(_purge(), high_risk=False, has_preview=True))],
        has_preview=False,
    )
    assert answer.level == "destructive"
    assert answer.always_waits is False


def test_a_raise_and_the_high_risk_mark_still_reach_a_row_without_the_block() -> None:
    row = _purge(changes_rights=True)
    assert level_in_force(row, high_risk=True, has_preview=False) == LevelInForce(
        "destructive",
        ("cannot_be_undone", "no_blast_radius_preview", "high_risk_target"),
        always_waits=True,
    )


@cache
def _table() -> tuple[dict[str, Any], ...]:
    return tuple(json.loads(_TABLE.read_text(encoding="utf-8")))


def _key(table_row: dict[str, Any]) -> tuple[str, str]:
    return table_row["connector_id"], table_row["op_id"]


#: The facts a table row declares, by the name of the column.
_FACT_COLUMNS: tuple[str, ...] = tuple(_FACTS)

#: The members of the "no block yet" list that end at ``destructive`` on a
#: normal target, each with the declared facts that let the existing raise
#: inside MEHO (``inside_meho``: a change of rights, or a credential write)
#: reach it.
_RAISED_INSIDE_MEHO: dict[tuple[str, str], tuple[str, ...]] = {
    ("policy-registry-1.x", "policy.apply"): ("changes_rights",),
    ("policy-registry-1.x", "policy.classify"): ("changes_rights",),
    ("secret-broker-1.x", "secret.handoff.import"): ("credential_write",),
    ("secret-broker-1.x", "secret.move"): ("changes_rights", "credential_write"),
    ("targets-registry-1.x", "targets.remove"): ("changes_rights",),
    ("targets-registry-1.x", "targets.update"): ("changes_rights",),
}


def _row_of(table_row: dict[str, Any]) -> EndpointDescriptor:
    """The row of *table_row*, with its registered level and its declared facts."""
    impl_id, version = table_row["connector_id"].rsplit("-", 1)
    return EndpointDescriptor(
        product=impl_id,
        version=version,
        impl_id=impl_id,
        op_id=table_row["op_id"],
        source_kind="typed",
        safety_level=table_row["risk_level"],
        requires_approval=table_row["needs_approval"],
        parameter_schema={"type": "object", "properties": {}},
        tags=[],
        **{column: table_row[column] for column in _FACT_COLUMNS},
    )


def _declared_raise_facts(table_row: dict[str, Any]) -> tuple[str, ...]:
    facts = ("changes_rights",) if table_row["changes_rights"] is True else ()
    if table_row["credential"] in ("write", "mint"):
        facts += ("credential_write",)
    return facts


def _no_block_yet_rows() -> list[dict[str, Any]]:
    waits = [table_row for table_row in _table() if table_row["level_in_force"]["every_call_waits"]]
    assert {_key(table_row) for table_row in waits} == NO_BLAST_RADIUS_PREVIEW_YET
    return waits


def test_every_member_of_the_no_block_yet_list_is_dangerous_and_waits_by_the_new_rule() -> None:
    """Each of the members gets ``dangerous`` with every call waiting from the no-block rule."""
    rows = _no_block_yet_rows()
    assert len(rows) == 109
    for table_row in rows:
        answer = level_in_force(_row_of(table_row), high_risk=False, has_preview=False)
        assert answer.reasons[:2] == ("cannot_be_undone", "no_blast_radius_preview"), (
            table_row["op_id"],
            answer,
        )
        assert answer.always_waits is True, table_row["op_id"]
        assert answer.level == table_row["level_in_force"]["normal"], table_row["op_id"]


def test_exactly_six_members_end_at_destructive_on_a_normal_target_by_the_raise_inside_meho() -> (
    None
):
    """Only the six named members end at ``destructive``, each by the raise inside MEHO."""
    ends_destructive: dict[tuple[str, str], tuple[str, ...]] = {}
    for table_row in _no_block_yet_rows():
        answer = level_in_force(_row_of(table_row), high_risk=False, has_preview=False)
        if answer.level == "dangerous":
            assert answer.reasons == ("cannot_be_undone", "no_blast_radius_preview"), (
                table_row["op_id"],
                answer,
            )
            continue
        assert answer.reasons[2:] == ("inside_meho",), (table_row["op_id"], answer)
        assert table_row["connector_id"] in MEHO_OWN_CONNECTORS, table_row["op_id"]
        ends_destructive[_key(table_row)] = _declared_raise_facts(table_row)
    assert ends_destructive == _RAISED_INSIDE_MEHO


def test_no_built_in_row_is_below_its_registered_level() -> None:
    order = ("safe", "caution", "dangerous", "destructive")
    for table_row in _table():
        in_force = table_row["level_in_force"]
        stored = order.index(table_row["risk_level"])
        assert order.index(in_force["normal"]) >= stored, table_row["op_id"]
        assert order.index(in_force["high_risk"]) >= order.index(in_force["normal"])
