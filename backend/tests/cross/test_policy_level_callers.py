# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Calls of the level code (``policy/level.py``) in every module in the package."""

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


def test_no_caller_in_meho_passes_has_preview() -> None:
    """``level.py`` does not read the switch ``CUSTOM_POLICY``.

    So with the switch off, MEHO answers as on main only while no caller
    passes *has_preview*. A caller that passes it makes this test fail: then
    decide whether the no-preview rule counts with the switch off.
    """
    source = Path(level_in_force.__code__.co_filename).resolve().parents[1]
    found = []
    for path in sorted(source.rglob("*.py")):
        for call in _calls_of_level_in_force(ast.parse(path.read_text(encoding="utf-8"))):
            if any(keyword.arg in ("has_preview", None) for keyword in call.keywords):
                found.append(f"{path.relative_to(source)}:{call.lineno}")
    assert found == [], f"a caller passes has_preview: {found}"
