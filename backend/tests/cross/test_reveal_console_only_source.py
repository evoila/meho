# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The source keeps one way to get secret values back: a console value page.

This test reads the backplane source and fails when:

* a function other than the page function of the three console value
  pages sets the argument ``console_value_page``; in each of the three route
  files only the one named page function may set it. Everywhere else the
  mark reaches a call only as a parameter that defaults to ``False``,
  passed on by name
  (``console_value_page=console_value_page``). A parameter with any other
  default, and any assignment to the name, is a problem. So is the mark
  kept on an object, in a mapping, in a context variable, as a field, or
  under another name;
* the function that puts values back (``reveal_hidden_values``) has more
  than one caller, or that caller is not ``_protect_secret_values``;
* any function other than ``_secret_view`` picks the ``"revealed"`` view,
  or ``_secret_view`` does not ask ``may_return_secret_values``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

import pytest

_MARK: Final[str] = "console_value_page"
_SOURCE: Final[Path] = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"
_DISPATCHER: Final[str] = "operations/dispatcher.py"

#: The page function of each console value page: the only functions that may set the mark.
_PAGE_FUNCTIONS: Final[dict[str, str]] = {
    "ui/routes/operations/routes.py": "_render_call_result",  # the Operations page
    "ui/routes/vault/routes.py": "_dispatch",  # the Vault page
    "ui/routes/secret_values/routes.py": "_try_show",  # the value page of an approved request
}
_CONSOLE_VALUE_PAGES: Final[frozenset[str]] = frozenset(_PAGE_FUNCTIONS)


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


def _mark_parameter(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[bool, ast.expr | None]:
    """Whether *function* has a parameter named like the mark, and its default."""
    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    defaults: list[ast.expr | None] = [None] * (len(positional) - len(arguments.defaults))
    pairs = list(zip(positional, [*defaults, *arguments.defaults], strict=True))
    pairs += list(zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True))
    for argument, default in pairs:
        if argument.arg == _MARK:
            return True, default
    return False, None


def _defaults_to_false(default: ast.expr | None) -> bool:
    return isinstance(default, ast.Constant) and default.value is False


def _passed_on(tree: ast.AST) -> set[int]:
    """The ids of the keywords that pass on a parameter that defaults to ``False``."""
    found: set[int] = set()
    for function in _functions(tree):
        has_mark, default = _mark_parameter(function)
        if not (has_mark and _defaults_to_false(default)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.keyword) and node.arg == _MARK and _passes_through(node):
                found.add(id(node))
    return found


def _sets_true(node: ast.keyword) -> bool:
    return isinstance(node.value, ast.Constant) and node.value.value is True


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """The name of the innermost function around each node of *tree*, by node id."""
    found: dict[int, str] = {}

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if function is not None:
            found[id(node)] = function
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


def _page_sets_it(relative: str, node: ast.keyword, enclosing: dict[int, str]) -> bool:
    """True when *node* sets the mark inside the page function of a console value page."""
    page = _PAGE_FUNCTIONS.get(relative)
    return page is not None and enclosing.get(id(node)) == page and _sets_true(node)


def _mark_problems(relative: str, tree: ast.AST) -> list[str]:
    problems: list[str] = []
    docstrings = _docstrings(tree)
    passed_on = _passed_on(tree)
    enclosing = _enclosing_functions(tree)
    fields: set[int] = set()
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.keyword) and node.arg == _MARK:
            if id(node) not in passed_on and not _page_sets_it(relative, node, enclosing):
                problems.append(f"{relative}:{line}: sets the mark")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            has_mark, default = _mark_parameter(node)
            if has_mark and not _defaults_to_false(default):
                problems.append(f"{relative}:{line}: the mark does not default to False")
        elif (
            isinstance(node, ast.Name)
            and node.id == _MARK
            and isinstance(node.ctx, ast.Store)
            and id(node) not in fields
        ):
            problems.append(f"{relative}:{line}: assigns the mark")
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
                    fields.add(id(target))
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


def test_the_mark_check_finds_a_mark_set_outside_the_page_function() -> None:
    """In a route file of a value page, only its page function may set the mark."""
    vault = _SOURCE / "ui" / "routes" / "vault" / "routes.py"
    source = vault.read_text(encoding="utf-8") + (
        "\nasync def _render_versions(operator, arguments):\n"
        "    return await call_operation(operator, arguments, console_value_page=True)\n"
    )

    problems = _mark_problems("ui/routes/vault/routes.py", ast.parse(source))

    assert [problem.split(": ", 1)[1] for problem in problems] == ["sets the mark"]


def test_the_mark_check_finds_a_mark_set_in_a_local_name() -> None:
    source = (
        "def run():\n"
        "    console_value_page = True\n"
        "    dispatch(console_value_page=console_value_page)\n"
    )

    problems = _mark_problems("operations/other.py", ast.parse(source))

    assert sorted(problem.split(": ", 1)[1] for problem in problems) == [
        "assigns the mark",
        "sets the mark",
    ]


@pytest.mark.parametrize(
    "parameter",
    [
        "*, console_value_page=True",
        "console_value_page=True",
        "*, console_value_page",
        "*, console_value_page=None",
    ],
)
def test_the_mark_check_finds_a_parameter_that_does_not_default_to_false(
    parameter: str,
) -> None:
    source = f"def run({parameter}):\n    dispatch(console_value_page=console_value_page)\n"

    problems = _mark_problems("operations/other.py", ast.parse(source))

    assert sorted(problem.split(": ", 1)[1] for problem in problems) == [
        "sets the mark",
        "the mark does not default to False",
    ]


def test_the_mark_check_lets_a_parameter_that_defaults_to_false_pass_on() -> None:
    source = (
        "async def run(op, *, console_value_page: bool = False):\n"
        "    await dispatch(op, console_value_page=console_value_page)\n"
    )

    assert _mark_problems("operations/other.py", ast.parse(source)) == []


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
