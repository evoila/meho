# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The source keeps one way to get secret values back: a console value page.

This test reads the backplane source and fails when:

* a module other than the three console value pages sets the argument
  ``console_value_page`` (a pass-through ``console_value_page=console_value_page``
  is allowed everywhere), or the mark is kept on an object, in a mapping,
  in a context variable, as a field, or under another name;
* the function that puts values back (``reveal_hidden_values``) has more
  than one caller, or that caller is not ``_protect_secret_values``;
* any function other than ``_secret_view`` picks the ``"revealed"`` view,
  or ``_secret_view`` does not ask ``may_return_secret_values``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

_MARK: Final[str] = "console_value_page"
_SOURCE: Final[Path] = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"
_DISPATCHER: Final[str] = "operations/dispatcher.py"

#: The modules that may set the mark: one line each.
_CONSOLE_VALUE_PAGES: Final[frozenset[str]] = frozenset(
    {
        "ui/routes/operations/routes.py",  # the Operations page
        "ui/routes/vault/routes.py",  # the Vault page
        "ui/routes/secret_values/routes.py",  # the value page of an approved request
    }
)


def _modules() -> list[tuple[str, ast.Module]]:
    return [
        (path.relative_to(_SOURCE).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted(_SOURCE.rglob("*.py"))
    ]


def _docstrings(tree: ast.AST) -> set[int]:
    """The ids of the docstring constants of *tree*: text for people, not a key."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def _passes_through(node: ast.keyword) -> bool:
    return isinstance(node.value, ast.Name) and node.value.id == _MARK


def _mark_problems(relative: str, tree: ast.AST) -> list[str]:
    problems: list[str] = []
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.keyword) and node.arg == _MARK:
            if not _passes_through(node) and relative not in _CONSOLE_VALUE_PAGES:
                problems.append(f"{relative}:{line}: sets the mark")
        elif isinstance(node, ast.Attribute) and node.attr == _MARK:
            problems.append(f"{relative}:{line}: the mark on an object")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _MARK in node.value:
            if id(node) not in docstrings:
                problems.append(f"{relative}:{line}: the mark as a key or a name")
        elif isinstance(node, ast.Name) and _MARK in node.id and node.id != _MARK:
            problems.append(f"{relative}:{line}: the mark under another name")
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                target = item.target if isinstance(item, ast.AnnAssign) else None
                if isinstance(target, ast.Name) and target.id == _MARK:
                    problems.append(f"{relative}:{item.lineno}: the mark as a field")
    return problems


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and (
            (isinstance(call.func, ast.Name) and call.func.id == name)
            or (isinstance(call.func, ast.Attribute) and call.func.attr == name)
        )
    ]


def test_only_the_three_console_value_pages_set_the_mark() -> None:
    problems: list[str] = []
    setters: set[str] = set()
    for relative, tree in _modules():
        problems.extend(_mark_problems(relative, tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == _MARK and not _passes_through(node):
                setters.add(relative)

    assert problems == []
    assert setters == _CONSOLE_VALUE_PAGES


def test_the_mark_check_finds_a_setter_a_field_and_a_context_variable() -> None:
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

    problems = _mark_problems("operations/other.py", ast.parse(source))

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


def test_the_function_that_puts_values_back_has_one_caller() -> None:
    callers: list[str] = []
    for relative, tree in _modules():
        for function in _functions(tree):
            if function.name == "reveal_hidden_values":
                continue
            if _calls(function, "reveal_hidden_values"):
                callers.append(f"{relative}:{function.name}")

    assert callers == [f"{_DISPATCHER}:_protect_secret_values"]


def test_one_place_picks_the_revealed_view_and_it_asks_the_function() -> None:
    pickers: list[str] = []
    for relative, tree in _modules():
        docstrings = _docstrings(tree)
        # A comparison (``secret_view == "revealed"``) reads the view; it does not pick it.
        read = {
            id(side)
            for compare in ast.walk(tree)
            if isinstance(compare, ast.Compare)
            for side in (compare.left, *compare.comparators)
        }
        for function in _functions(tree):
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Constant)
                    and node.value == "revealed"
                    and id(node) not in docstrings
                    and id(node) not in read
                ):
                    pickers.append(f"{relative}:{function.name}")

    assert pickers == [f"{_DISPATCHER}:_secret_view"]
    (view,) = [
        function
        for relative, tree in _modules()
        if relative == _DISPATCHER
        for function in _functions(tree)
        if function.name == "_secret_view"
    ]
    assert _calls(view, "may_return_secret_values")
