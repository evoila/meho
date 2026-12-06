#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answers that the repo's tests pin, read from the tests' own tables.

A "who approves" cell is "proven by test" only when the plan's answer for it
equals the answer that the named test expects. This module reads that
answer from the same table the test reads, so there is no second copy:

* :func:`approve_answer`: ``APPROVE_TABLE`` and ``_expected`` of
  ``backend/tests/test_policy_approve_rule.py``
  (``test_every_cell_of_the_approve_table``);
* :func:`grid_answer`: ``DEFAULT_GRID`` of ``backend/tests/test_policy_model.py``
  (``test_every_cell_of_the_default_grid``).

A test proves a cell only when it checks that cell: :func:`approve_covers` and
:func:`grid_covers` say so from the values the tests loop over (the roles and
relations come from the backend files the approve table test imports them
from).

It takes only these names from each file and runs them without MEHO's
code: the answer classes of the backend become a plain pair (the answer,
the rule). It uses no network.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
APPROVE_TEST = ROOT / "backend/tests/test_policy_approve_rule.py"
GRID_TEST = ROOT / "backend/tests/test_policy_model.py"
ROLES_SOURCE = ROOT / "backend/src/meho_backplane/policy/approvals_part.py"
RELATIONS_SOURCE = ROOT / "backend/src/meho_backplane/policy/approve_rule.py"

_APPROVE_NAMES = frozenset({"_LEVELS", "APPROVE_TABLE", "_expected"})
_GRID_NAMES = frozenset({"_LEVELS", "_RUN_SAFE", "_WAIT", "_DESTRUCTIVE", "DEFAULT_GRID"})


class PinnedTableError(Exception):
    """A test file no longer has the table this module reads."""


class _Answer(NamedTuple):
    """Stands in for ``ApproveAnswer`` and ``ModelAnswer``: the answer, then the rule."""

    answer: Any
    rule: str


def _names(node: ast.stmt) -> set[str]:
    if isinstance(node, ast.FunctionDef):
        return {node.name}
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return {node.target.id}
    if isinstance(node, ast.Assign):
        return {t.id for t in node.targets if isinstance(t, ast.Name)}
    return set()


def _load(path: Path, names: frozenset[str]) -> dict[str, Any]:
    """Run only the statements of *path* that define *names*; give their values."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    keep = [node for node in tree.body if _names(node) & names]
    found = set().union(*(_names(node) for node in keep))
    if missing := sorted(names - found):
        raise PinnedTableError(f"{path.relative_to(ROOT)} has no {', '.join(missing)}")
    code = compile(
        ast.Module(body=keep, type_ignores=[]),
        str(path),
        "exec",
        # The future import above binds ``annotations``: annotations stay unread.
        flags=annotations.compiler_flag,
        dont_inherit=True,
    )
    space: dict[str, Any] = {"ApproveAnswer": _Answer, "ModelAnswer": _Answer}
    exec(code, space)  # the repo's own test file, only the statements named above
    return space


@cache
def _approve() -> dict[str, Any]:
    return _load(APPROVE_TEST, _APPROVE_NAMES)


@cache
def _grid() -> dict[str, Any]:
    return _load(GRID_TEST, _GRID_NAMES)


@cache
def _roles() -> tuple[str, ...]:
    return tuple(_load(ROLES_SOURCE, frozenset({"ROLES"}))["ROLES"])


@cache
def _relations() -> tuple[str, ...]:
    return tuple(_load(RELATIONS_SOURCE, frozenset({"RELATIONS"}))["RELATIONS"])


def approve_covers(role: str, level: str, relation: str) -> bool:
    """Does the approve table test check the cell *role*, *level*, *relation*?"""
    table = _approve()
    return (
        role in _roles()
        and role in table["APPROVE_TABLE"]
        and level in table["_LEVELS"]
        and relation in _relations()
    )


def grid_covers(level: str, caller: str) -> bool:
    """Does the default grid test check the cell *level*, *caller*?"""
    grid = _grid()
    return level in grid["_LEVELS"] and caller in grid["DEFAULT_GRID"].get(level, {})


def approve_answer(role: str, level: str, relation: str) -> bool:
    """May *role* approve at *level* with *relation*, as the approve table test expects."""
    return bool(_approve()["_expected"](role, level, relation).answer)


def grid_answer(level: str, caller: str) -> str:
    """``run`` or ``wait`` for *caller* at *level*, as the default grid test expects."""
    return str(_grid()["DEFAULT_GRID"][level][caller].answer)
