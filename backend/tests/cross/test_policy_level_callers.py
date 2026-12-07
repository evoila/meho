# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Calls of the level code (``policy/level.py``) and of the policy gate in the package."""

from __future__ import annotations

import ast
from pathlib import Path

from meho_backplane.policy.level import level_in_force


def _calls_of_level_in_force(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "level_in_force")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "level_in_force")
        )
    ]


def _is_server_fact(node: ast.expr) -> bool:
    """True for ``has_blast_radius_preview(...)``: a fact from the registered preview."""
    func = node.func if isinstance(node, ast.Call) else None
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name == "has_blast_radius_preview"


def test_every_caller_takes_has_preview_from_the_server() -> None:
    """The call path passes *has_preview* (release 0.50), and only as a fact of the server.

    It comes from the registered preview (``has_blast_radius_preview``),
    never from a field or a parameter of the call.
    """
    source = Path(level_in_force.__code__.co_filename).resolve().parents[1]
    passing, wrong = [], []
    for path in sorted(source.rglob("*.py")):
        for call in _calls_of_level_in_force(ast.parse(path.read_text(encoding="utf-8"))):
            for keyword in call.keywords:
                if keyword.arg == "has_preview":
                    where = f"{path.relative_to(source)}:{call.lineno}"
                    passing.append(where)
                    if not _is_server_fact(keyword.value):
                        wrong.append(where)
    assert passing, "no caller passes has_preview"
    assert wrong == [], f"has_preview must come from has_blast_radius_preview: {wrong}"


#: Every module that asks ``policy_gate``. A new caller fails this test until
#: it is added here and its answer is checked by a cell.
_GATE_CALLERS = {
    "connectors/azure/_subscription_set.py",
    "operations/_composite_preview.py",
    "operations/_preview_steps.py",
    "operations/_request_preview.py",
    "operations/approved_run_rights.py",
    "operations/composite.py",
    "operations/dispatcher.py",
    "operations/gateway_commands.py",
    "operations/secondary_target_policy.py",
}


def test_every_caller_of_the_policy_gate_is_known() -> None:
    root = Path(level_in_force.__code__.co_filename).resolve().parents[1]
    callers = {
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "policy_gate(" in path.read_text() and path.name != "_validate.py"
    }
    assert callers == _GATE_CALLERS
