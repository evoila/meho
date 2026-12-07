#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answers that the repo's tests pin, read from one data file.

A "who approves" cell is "proven by test" only when the plan's answer for it
equals the answer that the named test expects. This module reads that
answer from ``policy_plan_pinned.json`` next to it. The file holds two
tables:

* ``approve_table``: the levels, roles and relations that
  ``backend/tests/test_policy_approve_rule.py``
  (``test_every_cell_of_the_approve_table``) loops over, and the answer
  it expects for every cell (``may_approve``: role, then level, then
  relation);
* ``default_grid``: the levels of ``backend/tests/test_policy_model.py``
  (``test_every_cell_of_the_default_grid``) and the answer of every cell of
  its ``DEFAULT_GRID`` (``run`` or ``wait``: level, then caller).

The file is made from the tests' own tables.
``backend/tests/test_policy_plan_pinned_file.py`` fails when the file and
the tables differ, and its message holds the command that writes the file.

A test proves a cell only when it checks that cell: :func:`approve_covers`
and :func:`grid_covers` say so from the file. A file that is missing, is
not JSON, or does not have the shape above raises an error; the runner
writes the cell as "differs from the test". This module uses no network.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

DATA_FILE = Path(__file__).resolve().with_suffix(".json")


class PinnedTableError(Exception):
    """The data file does not have the shape this module reads."""


def _words(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _shape_faults(data: Any) -> list[str]:
    """What in *data* is not the shape of the data file (an empty list when all is well)."""
    if not isinstance(data, dict):
        return ["the file is not a table"]
    approve, grid = data.get("approve_table"), data.get("default_grid")
    if not isinstance(approve, dict) or not isinstance(grid, dict):
        return ["no approve_table or no default_grid"]
    faults = [
        f"approve_table.{key} is not a list of words"
        for key in ("levels", "roles", "relations")
        if not _words(approve.get(key))
    ]
    if not _words(grid.get("levels")):
        faults.append("default_grid.levels is not a list of words")
    may_approve = approve.get("may_approve")
    if not isinstance(may_approve, dict) or not all(
        isinstance(row, dict)
        and all(
            isinstance(cells, dict) and all(isinstance(v, bool) for v in cells.values())
            for cells in row.values()
        )
        for row in may_approve.values()
    ):
        faults.append("approve_table.may_approve is not role -> level -> relation -> true/false")
    answer = grid.get("answer")
    if not isinstance(answer, dict) or not all(
        isinstance(row, dict) and all(v in ("run", "wait") for v in row.values())
        for row in answer.values()
    ):
        faults.append("default_grid.answer is not level -> caller -> run/wait")
    return faults


@cache
def _data() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    if faults := _shape_faults(data):
        raise PinnedTableError(f"{DATA_FILE.name}: {'; '.join(faults)}")
    return data


def approve_covers(role: str, level: str, relation: str) -> bool:
    """Does the approve table test check the cell *role*, *level*, *relation*?"""
    table = _data()["approve_table"]
    return (
        role in table["roles"]
        and role in table["may_approve"]
        and level in table["levels"]
        and relation in table["relations"]
    )


def grid_covers(level: str, caller: str) -> bool:
    """Does the default grid test check the cell *level*, *caller*?"""
    grid = _data()["default_grid"]
    return level in grid["levels"] and caller in grid["answer"].get(level, {})


def approve_answer(role: str, level: str, relation: str) -> bool:
    """May *role* approve at *level* with *relation*, as the approve table test expects."""
    return bool(_data()["approve_table"]["may_approve"][role][level][relation])


def grid_answer(level: str, caller: str) -> str:
    """``run`` or ``wait`` for *caller* at *level*, as the default grid test expects."""
    return str(_data()["default_grid"]["answer"][level][caller])
