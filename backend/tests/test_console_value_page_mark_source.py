# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only the three console value pages set the mark ``console_value_page``.

The mark lets a ``reveal_secret`` call get the values. It is an argument of
one call. This test reads the backplane source and fails when:

* a module other than the three console value pages passes the mark with a
  value of its own (a pass-through ``console_value_page=console_value_page``
  is allowed everywhere);
* the mark is put on an object (``x.console_value_page``), into a mapping or
  a context variable (the string ``"console_value_page"``), or kept under
  another name;
* a class declares a field with that name.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

_MARK: Final[str] = "console_value_page"
_SOURCE: Final[Path] = Path(__file__).resolve().parents[1] / "src" / "meho_backplane"

#: The modules that may set the mark: one line each.
_CONSOLE_VALUE_PAGES: Final[frozenset[str]] = frozenset(
    {
        "ui/routes/operations/routes.py",  # the Operations page
        "ui/routes/vault/routes.py",  # the Vault page
        "ui/routes/secret_values/routes.py",  # the value page of an approved request
    }
)


def _problems(relative: str, tree: ast.AST) -> list[str]:
    problems: list[str] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.keyword) and node.arg == _MARK:
            passes_through = isinstance(node.value, ast.Name) and node.value.id == _MARK
            if not passes_through and relative not in _CONSOLE_VALUE_PAGES:
                problems.append(f"{relative}:{line}: sets the mark")
        elif isinstance(node, ast.Attribute) and node.attr == _MARK:
            problems.append(f"{relative}:{line}: the mark on an object")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _MARK in node.value:
            if not _in_text(node, tree):
                problems.append(f"{relative}:{line}: the mark as a key or a name")
        elif isinstance(node, ast.Name) and _MARK in node.id and node.id != _MARK:
            problems.append(f"{relative}:{line}: the mark under another name")
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                target = item.target if isinstance(item, ast.AnnAssign) else None
                if isinstance(target, ast.Name) and target.id == _MARK:
                    problems.append(f"{relative}:{item.lineno}: the mark as a field")
    return problems


def _in_text(constant: ast.Constant, tree: ast.AST) -> bool:
    """True when *constant* is a docstring: text for people, not a key."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and first.value is constant:
                return True
    return False


def test_only_the_three_console_value_pages_set_the_mark() -> None:
    problems: list[str] = []
    setters: set[str] = set()
    for path in sorted(_SOURCE.rglob("*.py")):
        relative = path.relative_to(_SOURCE).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        problems.extend(_problems(relative, tree))
        for node in ast.walk(tree):
            passes_through = isinstance(node, ast.keyword) and (
                isinstance(node.value, ast.Name) and node.value.id == _MARK
            )
            if isinstance(node, ast.keyword) and node.arg == _MARK and not passes_through:
                setters.add(relative)

    assert problems == []
    assert setters == _CONSOLE_VALUE_PAGES


def test_the_check_finds_a_setter_a_field_and_a_context_variable() -> None:
    """The check itself fails on each way the mark could leave the call."""
    source = (
        "import contextvars\n"
        "class Caller:\n"
        "    console_value_page: bool = False\n"
        "def run(op):\n"
        "    dispatch(console_value_page=True)\n"
        "    op.console_value_page = True\n"
        "    op.model_copy(update={'console_value_page': True})\n"
        "    contextvars.ContextVar('console_value_page')\n"
        "    kept_console_value_page = True\n"
    )

    problems = _problems("operations/other.py", ast.parse(source))

    assert sorted(problem.split(": ", 1)[1] for problem in problems) == sorted(
        [
            "the mark as a field",
            "sets the mark",
            "the mark on an object",
            "the mark as a key or a name",
            "the mark as a key or a name",
            "the mark under another name",
        ]
    )
