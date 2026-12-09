# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A declared step with no stored row, in the level code (``policy/level.py``).

The expected levels come from the plan's data file
(``tests/policy_plan/plan_tables.yaml``, ``step_no_stored_row``), the project
owner's decision of 9 December 2026:

* in a multi-step operation of a connector package, such a step counts as
  ``dangerous`` (``step_row_missing_in_package``);
* in an imported operation it counts as ``destructive``
  (``unknown_is_destructive``), and so it does in an operation of MEHO's own
  code and in a row that names no handler.

A package operation is a typed or multi-step row whose handler is outside
MEHO's own code. Pure: no database. All names are made up.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from scripts.write_policy_plan_tables import load_plan

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.policy.level import LevelInForce, Step, level_in_force

_LEVELS = ("safe", "caution", "dangerous", "destructive")
_GONE = "lvl.step.gone"
#: A handler outside MEHO's own code, as a connector package has it.
_PACKAGE_HANDLER = "made_up_package.flows.run"
#: A handler in MEHO's own code.
_OWN_HANDLER = "meho_backplane.operations.made_up.run"
#: Every fact declared, so the stored level of an imported row is its level.
_ALL_NO: dict[str, Any] = {
    "effect": "read",
    "changes_rights": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}
_REASONS = ("step_row_missing_in_package", "unknown_is_destructive")


def _row(level: str, op_id: str = "lvl.flow.run", **columns: Any) -> EndpointDescriptor:
    values: dict[str, Any] = {
        "product": "lvl",
        "version": "1.x",
        "impl_id": "lvl",
        "op_id": op_id,
        "source_kind": "composite",
        "safety_level": level,
        "requires_approval": False,
        "parameter_schema": {"type": "object", "properties": {}},
        "tags": [],
        "changes_rights": False,
        "credential": "none",
    }
    values.update(columns)
    return EndpointDescriptor(**values)


def _package(level: str, op_id: str = "lvl.flow.run") -> EndpointDescriptor:
    return _row(level, op_id, handler_ref=_PACKAGE_HANDLER)


def _imported(level: str) -> EndpointDescriptor:
    return _row(level, "POST:/lvl/flows", source_kind="ingested", **_ALL_NO)


def _plan_rows() -> list[Any]:
    return [
        pytest.param(row, id=f"{row['kind']}-{row['registered']}")
        for row in load_plan()["step_no_stored_row"]["rows"]
    ]


@pytest.mark.parametrize("row", _plan_rows())
def test_every_row_of_the_plan_is_what_the_level_code_gives(row: dict[str, Any]) -> None:
    make = _package if row["kind"] == "package" else _imported
    answer = level_in_force(make(row["registered"]), high_risk=False, steps=[(_GONE, None)])

    assert answer.level == row["level"]
    assert answer.always_waits is False
    named = [reason for reason in answer.reasons if reason in _REASONS]
    assert named == ([] if row["reason"] == "none" else [row["reason"]])


def test_a_package_operation_raised_by_the_step_names_the_step_and_the_reason() -> None:
    answer = level_in_force(_package("caution"), high_risk=False, steps=[(_GONE, None)])
    assert answer == LevelInForce(
        "dangerous", ("code_level", f"highest_step:{_GONE}", "step_row_missing_in_package")
    )


def test_a_package_operation_registered_dangerous_names_the_reason_once() -> None:
    steps = [(_GONE, None), ("lvl.step.gone_too", None)]
    answer = level_in_force(_package("dangerous"), high_risk=False, steps=steps)
    assert answer == LevelInForce("dangerous", ("code_level", "step_row_missing_in_package"))


def test_an_imported_operation_raised_by_the_step_names_the_step_and_the_reason() -> None:
    answer = level_in_force(_imported("dangerous"), high_risk=False, steps=[(_GONE, None)])
    assert answer == LevelInForce(
        "destructive",
        ("imported_stored_level", f"highest_step:{_GONE}", "unknown_is_destructive"),
    )


@pytest.mark.parametrize(
    "columns",
    [
        pytest.param({"handler_ref": _OWN_HANDLER}, id="own-code"),
        pytest.param({"handler_ref": None}, id="no-handler"),
        pytest.param({"handler_ref": _OWN_HANDLER, "source_kind": "typed"}, id="own-typed"),
    ],
)
@pytest.mark.parametrize("level", _LEVELS[:3])
def test_only_a_package_operation_gets_the_lower_level(columns: dict[str, Any], level: str) -> None:
    answer = level_in_force(_row(level, **columns), high_risk=False, steps=[(_GONE, None)])
    assert answer == LevelInForce(
        "destructive", ("code_level", f"highest_step:{_GONE}", "unknown_is_destructive")
    )


def test_a_typed_package_operation_counts_as_a_package_operation() -> None:
    row = _row("caution", source_kind="typed", handler_ref=_PACKAGE_HANDLER)
    answer = level_in_force(row, high_risk=False, steps=[(_GONE, None)])
    assert answer.level == "dangerous"
    assert "step_row_missing_in_package" in answer.reasons


def test_a_higher_step_still_wins_over_the_step_with_no_row() -> None:
    stored = Step(_package("destructive", "lvl.step.wipe"), high_risk=False, has_preview=True)
    steps = [(_GONE, None), ("lvl.step.wipe", stored)]
    for order in itertools.permutations(steps):
        answer = level_in_force(_package("caution"), high_risk=False, steps=list(order))
        assert answer.level == "destructive"
        assert "highest_step:lvl.step.wipe" in answer.reasons
        assert "step_row_missing_in_package" not in answer.reasons


def test_a_raise_of_the_install_to_destructive_still_wins() -> None:
    class _Raise:
        tenant_id = None
        safety_level = "destructive"

    answer = level_in_force(
        _package("caution"), high_risk=False, overrides=[_Raise()], steps=[(_GONE, None)]
    )
    assert answer == LevelInForce("destructive", ("code_level", "raised_by_install"))


def test_the_high_risk_raise_still_counts_on_top() -> None:
    row = _row("caution", handler_ref=_PACKAGE_HANDLER, changes_rights=True)
    answer = level_in_force(row, high_risk=True, steps=[(_GONE, None)])
    assert answer.level == "destructive"
    assert answer.reasons[-1] == "high_risk_target"


def test_a_step_of_a_step_with_no_row_is_named_on_the_operation_too() -> None:
    inner = Step(
        _package("safe", "lvl.step.inner"),
        high_risk=False,
        has_preview=True,
        steps=[(_GONE, None)],
    )
    answer = level_in_force(_package("safe"), high_risk=False, steps=[("lvl.step.inner", inner)])
    assert answer == LevelInForce(
        "dangerous", ("code_level", "highest_step:lvl.step.inner", "step_row_missing_in_package")
    )


def test_the_kind_of_the_parent_of_each_step_decides() -> None:
    """A package step under an imported operation, and the other way round."""
    package_step = Step(
        _package("safe", "lvl.step.inner"),
        high_risk=False,
        has_preview=True,
        steps=[(_GONE, None)],
    )
    under_import = level_in_force(
        _imported("safe"), high_risk=False, steps=[("lvl.step.inner", package_step)]
    )
    assert under_import.level == "dangerous"

    imported_step = Step(
        _imported("safe"), high_risk=False, has_preview=True, steps=[(_GONE, None)]
    )
    under_package = level_in_force(
        _package("safe"), high_risk=False, steps=[("POST:/lvl/flows", imported_step)]
    )
    assert under_package.level == "destructive"
