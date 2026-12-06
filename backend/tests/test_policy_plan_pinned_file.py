# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The policy plan runner's data file holds the answers the two tests pin.

``scripts/acceptance/policy_plan_pinned.json`` gives the policy plan runner
(``scripts/acceptance/policy_plan_e2e.py``) the answer of every cell that two
tests check:

* the approve table of ``tests/test_policy_approve_rule.py``: its levels, the
  roles and relations it loops over, and what ``_expected`` gives for each
  cell;
* the default grid of ``tests/test_policy_model.py``: its levels, and the
  answer (``run`` or ``wait``) of each cell of ``DEFAULT_GRID``.

This test builds the same data from those tables and fails when the file
differs, with the command that writes the file. Write a fresh file, from
``backend/``::

    MEHO_WRITE_POLICY_PLAN_PINNED=1 uv run pytest tests/test_policy_plan_pinned_file.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from meho_backplane.policy.approvals_part import ROLES
from meho_backplane.policy.approve_rule import RELATIONS
from tests import test_policy_approve_rule as approve_test
from tests import test_policy_model as grid_test

WRITE_ENV = "MEHO_WRITE_POLICY_PLAN_PINNED"
WRITE_COMMAND = f"{WRITE_ENV}=1 uv run pytest tests/test_policy_plan_pinned_file.py"

_FILE = Path(__file__).resolve().parents[2] / "scripts" / "acceptance" / "policy_plan_pinned.json"


def build() -> dict[str, Any]:
    """The data of the file, from the two tests' own tables."""
    levels = list(approve_test._LEVELS)
    may_approve = {
        role: {
            level: {
                relation: approve_test._expected(role, level, relation).yes
                for relation in RELATIONS
            }
            for level in levels
        }
        for role in ROLES
        if role in approve_test.APPROVE_TABLE
    }
    answer = {
        level: {caller: cell.answer for caller, cell in grid_test.DEFAULT_GRID[level].items()}
        for level in grid_test._LEVELS
    }
    return {
        "approve_table": {
            "levels": levels,
            "roles": list(ROLES),
            "relations": list(RELATIONS),
            "may_approve": may_approve,
        },
        "default_grid": {"levels": list(grid_test._LEVELS), "answer": answer},
    }


def render(data: dict[str, Any]) -> str:
    """The text of the file: two-space JSON and a line end."""
    return json.dumps(data, indent=2) + "\n"


def test_the_data_file_holds_the_tests_answers() -> None:
    text = render(build())
    if os.environ.get(WRITE_ENV) == "1":
        _FILE.write_text(text, encoding="utf-8")
    found = _FILE.read_text(encoding="utf-8") if _FILE.is_file() else "(no file)"
    assert found == text, (
        f"{_FILE.name} differs from the tables of test_policy_approve_rule.py and "
        f"test_policy_model.py. Write a fresh file, from backend/, and commit it:\n"
        f"  {WRITE_COMMAND}"
    )


def test_every_cell_the_tests_check_is_in_the_file() -> None:
    data = build()
    cells = data["approve_table"]["may_approve"]
    assert sum(len(relations) for row in cells.values() for relations in row.values()) == (
        len(ROLES) * len(approve_test._LEVELS) * len(RELATIONS)
    )
    assert data["default_grid"]["answer"].keys() == set(grid_test._LEVELS)
