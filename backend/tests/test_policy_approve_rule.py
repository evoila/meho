# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who may approve (``policy/approve_rule.py``): every cell of the approve table.

The table is one dict in this file (:data:`APPROVE_TABLE`). The test checks
every cell (4 roles x 4 levels x 5 relations) against it, and checks that
the table in ``docs/codebase/policy.md`` says the same.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.policy.approvals_part import ROLES, OperationRule, Stricter
from meho_backplane.policy.approve_rule import RELATIONS, ApproveAnswer, may_approve

_LEVELS = ("safe", "caution", "dangerous", "destructive")

#: Role -> the levels it approves, and the rule of its row.
APPROVE_TABLE: dict[str, tuple[tuple[str, ...], str]] = {
    "Reader": ((), "approve:reader_never"),
    "Operator": (("safe", "caution", "dangerous"), "approve:operator_up_to_dangerous"),
    "Admin": (_LEVELS, "approve:admin_all"),
    "Platform Admin": (_LEVELS, "approve:admin_all"),
}

_DOCS = Path(__file__).resolve().parents[2] / "docs" / "codebase" / "policy.md"


def _expected(role: str, level: str, relation: str) -> ApproveAnswer:
    levels, rule = APPROVE_TABLE[role]
    counted = "destructive" if relation == "unknown_requester" else level
    return ApproveAnswer(counted in levels, rule)


@pytest.mark.parametrize("relation", RELATIONS)
@pytest.mark.parametrize("level", _LEVELS)
@pytest.mark.parametrize("role", ROLES)
def test_every_cell_of_the_approve_table(role: Any, level: str, relation: Any) -> None:
    assert may_approve(role, level, relation=relation) == _expected(role, level, relation)


def test_the_docs_table_is_the_approve_table() -> None:
    text = _DOCS.read_text()
    part = text[text.index("### Who approves") :]
    rows = re.findall(r"^\| (Reader|Operator|Admin|Platform Admin) \|(.+)\|$", part, re.MULTILINE)
    found = {}
    for role, cells in rows[:4]:
        *answers, rule = [cell.strip() for cell in cells.split("|")]
        levels = tuple(
            level for level, answer in zip(_LEVELS, answers, strict=True) if answer == "yes"
        )
        found[role] = (levels, rule.strip("`"))
    assert found == APPROVE_TABLE


def test_the_named_cells() -> None:
    assert may_approve("Operator", "dangerous", relation="own").yes is True
    assert may_approve("Operator", "destructive", relation="any_agent").yes is False
    assert may_approve("Operator", "caution", relation="unknown_requester").yes is False
    assert may_approve("Admin", "caution", relation="unknown_requester").yes is True


def test_an_unknown_level_counts_as_destructive() -> None:
    assert may_approve("Operator", "weird", relation="own").yes is False
    assert may_approve("Admin", "weird", relation="own").yes is True


def test_a_stricter_level_refuses_an_operator() -> None:
    stricter = Stricter(levels={"dangerous": "Admin"})
    assert may_approve("Operator", "dangerous", relation="own", stricter=stricter) == (
        ApproveAnswer(False, "approve:stricter_level")
    )
    assert may_approve("Admin", "dangerous", relation="own", stricter=stricter) == (
        ApproveAnswer(True, "approve:stricter_level")
    )
    assert may_approve("Operator", "caution", relation="own", stricter=stricter).yes is True


def test_an_unknown_requester_keeps_the_stricter_entry_of_its_own_level() -> None:
    stricter = Stricter(levels={"dangerous": "Platform Admin"})
    assert may_approve(
        "Admin", "dangerous", relation="unknown_requester", stricter=stricter
    ) == ApproveAnswer(False, "approve:stricter_level")
    assert may_approve(
        "Platform Admin", "dangerous", relation="unknown_requester", stricter=stricter
    ) == ApproveAnswer(True, "approve:stricter_level")


def test_a_stricter_operation_refuses_an_operator_at_caution() -> None:
    stricter = Stricter(operation=OperationRule("kb.create", "Admin", True))
    assert may_approve("Operator", "caution", relation="other_person", stricter=stricter) == (
        ApproveAnswer(False, "approve:stricter_operation")
    )
    top = Stricter(
        levels={"caution": "Admin"}, operation=OperationRule("x.y", "Platform Admin", False)
    )
    assert may_approve("Admin", "caution", relation="own", stricter=top) == ApproveAnswer(
        False, "approve:stricter_operation"
    )


def test_a_stricter_entry_never_lowers_the_needed_role() -> None:
    reader = Stricter(
        levels={"destructive": "Reader"}, operation=OperationRule("kb.create", "Reader", False)
    )
    assert may_approve("Operator", "destructive", relation="own", stricter=reader) == (
        ApproveAnswer(False, "approve:operator_up_to_dangerous")
    )
    assert may_approve("Reader", "safe", relation="own", stricter=reader) == ApproveAnswer(
        False, "approve:reader_never"
    )
    assert may_approve("Operator", "caution", relation="own", stricter=reader).yes is True
