# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The source keeps one way to get secret values back: a console value page.

This test reads the backplane source and fails when:

* a function other than the page function of the three console value
  pages sets the argument ``console_value_page``; in each of the three route
  files only the one named page function may set it: the top-level function
  itself, not another function with the same short name. Everywhere else the
  mark reaches a call only as a parameter that defaults to ``False``,
  passed on by name
  (``console_value_page=console_value_page``). A parameter with any other
  default, and any assignment to the name, is a problem. So is the mark
  kept on an object, in a mapping, in a context variable, as a field, or
  under another name;
* a function other than the one asker of a console value page asks that
  page for a value. The asker is the function that the audit row of the
  try is written around: the top-level function itself, not another
  function with the same short name. On the Vault page, asking is a call
  of the run function ``_dispatch`` with ``reveal_secret`` set to anything
  other than the constant ``False``; on the other two pages it is any call
  of the page function. The check first finds which function a name refers
  to: the definition in the page's own file, or an import of it, also
  through another module. A function that only has the same short name is
  not read;
* a page function is named without a direct call: it gets another name, or
  goes on as a value. The check reads direct calls only, so it does not
  follow such a name;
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
_PACKAGE: Final[str] = _SOURCE.name
_DISPATCHER: Final[str] = "operations/dispatcher.py"

#: The page function of each console value page: the only functions that may set the mark.
_PAGE_FUNCTIONS: Final[dict[str, str]] = {
    "ui/routes/operations/routes.py": "_try_reveal_call",  # the Operations page
    "ui/routes/vault/routes.py": "_dispatch",  # the Vault page
    "ui/routes/secret_values/routes.py": "_try_show",  # the value page of an approved request
}
_CONSOLE_VALUE_PAGES: Final[frozenset[str]] = frozenset(_PAGE_FUNCTIONS)

_ASK: Final[str] = "reveal_secret"
_VAULT_PAGE: Final[str] = "ui/routes/vault/routes.py"
#: The run function of the Vault page. It also runs reads that ask for no value.
_VAULT_RUN: Final[str] = _PAGE_FUNCTIONS[_VAULT_PAGE]
#: The asker of each page function: the one function that may ask it for a
#: value, as (file, function). The audit row of the try is written around it.
_ASKERS: Final[dict[str, tuple[str, str]]] = {
    "_try_reveal_call": ("ui/routes/operations/routes.py", "_render_reveal_call"),
    _VAULT_RUN: ("ui/routes/vault/value_read.py", "_try_read"),
    "_try_show": ("ui/routes/secret_values/routes.py", "_show"),
}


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


def _top_level_function(
    tree: ast.Module, name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The top-level function *name* of *tree*; ``None`` unless there is exactly one."""
    found = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    return found[0] if len(found) == 1 else None


def _inside(tree: ast.Module, name: str | None) -> set[int]:
    """The ids of the nodes inside the top-level function *name* of *tree*.

    It is the function itself: a method or an inner function with the same
    short name is not it.
    """
    function = _top_level_function(tree, name) if name is not None else None
    return {id(node) for node in ast.walk(function)} if function is not None else set()


def _mark_problems(relative: str, tree: ast.Module) -> list[str]:
    problems: list[str] = []
    docstrings = _docstrings(tree)
    passed_on = _passed_on(tree)
    page_function = _inside(tree, _PAGE_FUNCTIONS.get(relative))
    fields: set[int] = set()
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.keyword) and node.arg == _MARK:
            page_sets_it = id(node) in page_function and _sets_true(node)
            if id(node) not in passed_on and not page_sets_it:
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


def _module_name(relative: str) -> str:
    """The dotted name of the source file *relative*."""
    parts = relative.removesuffix(".py").split("/")
    return ".".join([_PACKAGE, *parts]).removesuffix(".__init__")


def _imported_from(relative: str, node: ast.ImportFrom) -> str:
    """The dotted name of the module that *node* imports from, in the file *relative*."""
    if not node.level:
        return node.module or ""
    package = [_PACKAGE, *relative.split("/")[:-1]]
    package = package[: len(package) - node.level + 1]
    return ".".join([*package, *([node.module] if node.module else [])])


def _page_function_names(modules: list[tuple[str, ast.Module]]) -> dict[tuple[str, str], str]:
    """Each name that refers to a page function, as (module, name), with that function.

    A page function has its own name in its own file. An import gives it a
    name in another module, also when it imports from a module that itself
    imported the function.
    """
    names = {(_module_name(file), function): function for file, function in _PAGE_FUNCTIONS.items()}
    imports = [
        (_module_name(relative), _imported_from(relative, node), alias)
        for relative, tree in modules
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    ]
    grew = True
    while grew:
        grew = False
        for module, source, alias in imports:
            if alias.name == "*":
                given = {name: names[owner, name] for owner, name in list(names) if owner == source}
            elif (source, alias.name) in names:
                given = {alias.asname or alias.name: names[source, alias.name]}
            else:
                continue
            for local, function in given.items():
                if (module, local) not in names:
                    names[module, local] = function
                    grew = True
    return names


def _module_aliases(relative: str, tree: ast.Module) -> dict[str, str]:
    """The local names that an import of *tree* gives a module, with its dotted name."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({a.asname: a.name for a in node.names if a.asname})
        elif isinstance(node, ast.ImportFrom):
            source = _imported_from(relative, node)
            aliases.update({a.asname or a.name: f"{source}.{a.name}" for a in node.names})
    return aliases


def _dotted(node: ast.expr) -> str | None:
    """``a.b.c`` for a name or a chain of attributes, else ``None``."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def _page_function_uses(
    relative: str, tree: ast.Module, names: dict[tuple[str, str], str]
) -> list[tuple[str, ast.expr, ast.Call | None]]:
    """Each use of a page function in *tree*: (page function, name or attribute, its call).

    The check first finds which function a name refers to: *names* holds the
    names of this module that refer to a page function. A function that only
    has the same short name is not a use. The call is ``None`` when the name
    is not called there: it gets another name, or goes on as a value.
    """
    module = _module_name(relative)
    aliases = _module_aliases(relative, tree)
    calls = {id(call.func): call for call in ast.walk(tree) if isinstance(call, ast.Call)}
    uses: list[tuple[str, ast.expr, ast.Call | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            key = (module, node.id)
        elif isinstance(node, ast.Attribute) and (base := _dotted(node.value)) is not None:
            head, dot, rest = base.partition(".")
            key = (aliases.get(head, head) + dot + rest, node.attr)
        else:
            continue
        if key in names:
            uses.append((names[key], node, calls.get(id(node))))
    return sorted(uses, key=lambda use: (use[1].lineno, use[1].col_offset))


def _asks_for_a_value(call: ast.Call) -> bool:
    """True when *call* can carry ``reveal_secret`` other than the constant ``False``."""
    for keyword in call.keywords:
        if keyword.arg is None:
            # ``**mapping``: the mapping can hold the keyword.
            return True
        if keyword.arg == _ASK and not _defaults_to_false(keyword.value):
            return True
    return False


def _value_asks(
    relative: str, tree: ast.Module, names: dict[tuple[str, str], str]
) -> list[tuple[str, int, bool]]:
    """Each ask for a value in *tree*: (page function, line, whether its asker makes it)."""
    asks: list[tuple[str, int, bool]] = []
    for page_function, _, call in _page_function_uses(relative, tree, names):
        # The Vault run function also runs reads that ask for no value.
        if call is None or (page_function == _VAULT_RUN and not _asks_for_a_value(call)):
            continue
        asker_file, asker = _ASKERS[page_function]
        by_the_asker = relative == asker_file and id(call) in _inside(tree, asker)
        asks.append((page_function, call.lineno, by_the_asker))
    return asks


def _value_ask_problems(
    relative: str, tree: ast.Module, names: dict[tuple[str, str], str]
) -> list[str]:
    problems: list[tuple[int, str]] = []
    for page_function, use, call in _page_function_uses(relative, tree, names):
        if call is None:
            problems.append(
                (
                    use.lineno,
                    f"names {page_function} without calling it; the check reads direct "
                    "calls only, so a page function gets no other name and is not handed on",
                )
            )
    for page_function, line, by_the_asker in _value_asks(relative, tree, names):
        if not by_the_asker:
            asker_file, asker = _ASKERS[page_function]
            problems.append(
                (line, f"asks {page_function} for a value; only {asker} in {asker_file} may")
            )
    return [f"{relative}:{line}: {problem}" for line, problem in sorted(problems)]


def _vault_run_parameter_problems(tree: ast.Module) -> list[str]:
    """Problems of the ``reveal_secret`` parameter of the Vault page's run function.

    The parameter is keyword-only and defaults to ``False``, so a call asks
    for a value only by the keyword that :func:`_asks_for_a_value` reads.
    """
    function = _top_level_function(tree, _VAULT_RUN)
    if function is None:
        return [f"{_VAULT_PAGE}:0: not exactly one top-level function {_VAULT_RUN}"]
    arguments = function.args
    keyword_only = dict(
        zip((a.arg for a in arguments.kwonlyargs), arguments.kw_defaults, strict=True)
    )
    if _ASK in keyword_only and _defaults_to_false(keyword_only[_ASK]):
        return []
    return [
        f"{_VAULT_PAGE}:{function.lineno}: {_ASK} of {_VAULT_RUN} "
        "is not keyword-only with the default False"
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


def test_the_mark_check_finds_a_mark_set_in_another_function_named_like_the_page_function() -> None:
    """The page function is the top-level function itself, not a method with its short name."""
    vault = _SOURCE / "ui" / "routes" / "vault" / "routes.py"
    source = vault.read_text(encoding="utf-8") + (
        "\nclass OtherPage:\n"
        "    async def _dispatch(self, operator, arguments):\n"
        "        return await call_operation(operator, arguments, console_value_page=True)\n"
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


def test_only_the_asker_of_each_console_value_page_asks_for_a_value() -> None:
    modules = _modules()
    names = _page_function_names(modules)
    problems: list[str] = []
    asked: set[str] = set()
    for relative, tree in modules:
        problems.extend(_value_ask_problems(relative, tree, names))
        asked.update(
            page_function
            for page_function, _, by_the_asker in _value_asks(relative, tree, names)
            if by_the_asker
        )
        if relative == _VAULT_PAGE:
            problems.extend(_vault_run_parameter_problems(tree))

    assert problems == []
    assert asked == set(_ASKERS)


_IMPORT_RUN: Final[str] = "from meho_backplane.ui.routes.vault.routes import _dispatch\n"
_NOT_CALLED: Final[str] = (
    "without calling it; the check reads direct calls only, "
    "so a page function gets no other name and is not handed on"
)


def _copy_with(relative: str, added: str) -> tuple[ast.Module, int]:
    """A test copy of the source file *relative* with *added* at its end, and the first new line."""
    source = (_SOURCE / relative).read_text(encoding="utf-8")
    return ast.parse(source + added), len(source.splitlines()) + 1


def _ask_problems(relative: str, tree: ast.Module, *others: tuple[str, ast.Module]) -> list[str]:
    """The problems of *tree* as the file *relative*, read together with *others*."""
    return _value_ask_problems(relative, tree, _page_function_names([(relative, tree), *others]))


@pytest.mark.parametrize(
    "relative",
    [
        "ui/routes/connectors/credential_plan.py",  # another module that imports the run function
        "ui/routes/vault/routes.py",  # the file of the run function
        "ui/routes/vault/value_read.py",  # the file of the asker: a second function
    ],
)
def test_the_ask_check_finds_a_second_function_that_asks_the_vault_page(relative: str) -> None:
    tree, first = _copy_with(
        relative,
        "async def _read_again(operator, connector_id, mount, path):\n"
        "    return await _dispatch(\n"
        "        operator, connector_id, 'vault.kv.read', '', mount, path, reveal_secret=True\n"
        "    )\n",
    )

    assert _ask_problems(relative, tree) == [
        f"{relative}:{first + 1}: asks _dispatch for a value; "
        "only _try_read in ui/routes/vault/value_read.py may"
    ]


@pytest.mark.parametrize(
    "argument",
    [
        "reveal_secret=flag",  # a variable
        "reveal_secret=not hidden",
        "reveal_secret=None",
        "reveal_secret=1",
        "reveal_secret='False'",
        "**options",  # a mapping can hold the keyword
    ],
)
def test_the_ask_check_finds_an_ask_that_is_not_the_constant_false(argument: str) -> None:
    source = _IMPORT_RUN + (
        "async def _read(operator, connector_id, flag, hidden, options):\n"
        f"    return await _dispatch(operator, connector_id, 'op', '', '', '', {argument})\n"
    )

    problems = _ask_problems("ui/routes/other.py", ast.parse(source))

    assert problems == [
        "ui/routes/other.py:3: asks _dispatch for a value; "
        "only _try_read in ui/routes/vault/value_read.py may"
    ]


def test_the_ask_check_finds_an_ask_from_a_function_named_like_the_asker_in_another_file() -> None:
    source = _IMPORT_RUN + (
        "async def _try_read(operator):\n"
        "    await _dispatch(operator, 'c', 'op', '', '', '', reveal_secret=True)\n"
    )

    problems = _ask_problems("ui/routes/other.py", ast.parse(source))

    assert problems == [
        "ui/routes/other.py:3: asks _dispatch for a value; "
        "only _try_read in ui/routes/vault/value_read.py may"
    ]


@pytest.mark.parametrize("page_function", sorted(_ASKERS))
@pytest.mark.parametrize(
    "holder",
    [
        "class OtherPage:",  # a method with the short name of the asker
        "def _other_page():",  # an inner function with the short name of the asker
    ],
)
def test_the_ask_check_finds_an_ask_from_another_function_with_the_short_name_of_the_asker(
    holder: str, page_function: str
) -> None:
    asker_file, asker = _ASKERS[page_function]
    tree, first = _copy_with(
        asker_file,
        f"{holder}\n"
        f"    async def {asker}(*arguments):\n"
        f"        return await {page_function}(*arguments, reveal_secret=True)\n",
    )

    assert _ask_problems(asker_file, tree) == [
        f"{asker_file}:{first + 2}: asks {page_function} for a value; "
        f"only {asker} in {asker_file} may"
    ]


def test_the_ask_check_takes_no_asker_that_is_defined_twice() -> None:
    relative = "ui/routes/vault/value_read.py"
    asker = (
        "async def _try_read(operator):\n    return await _dispatch(operator, reveal_secret=True)\n"
    )

    once = _ask_problems(relative, ast.parse(_IMPORT_RUN + asker))
    twice = _ask_problems(relative, ast.parse(_IMPORT_RUN + asker + asker))

    assert once == []
    assert [problem.split(":")[1] for problem in twice] == ["3", "5"]


@pytest.mark.parametrize(
    ("added", "line"),
    [
        ("show = _try_show\n", 0),
        ("show: object = _try_show\n", 0),
        ("shows = {'show': _try_show}\n", 0),
        ("show = partial(_try_show)\n", 0),
        ("show = getattr(_try_show, '__call__')\n", 0),
        ("def _keep():\n    show = _try_show\n    return show\n", 1),  # a local name
        ("def _keep(show=_try_show):\n    return show\n", 0),
        ("def _keep():\n    return _try_show\n", 1),
    ],
)
def test_the_ask_check_finds_a_page_function_that_gets_another_name(added: str, line: int) -> None:
    """The second function calls the page under the other name; the check fails the name."""
    relative = "ui/routes/secret_values/routes.py"
    tree, first = _copy_with(
        relative,
        added + "async def _again(*arguments):\n    return await show(*arguments)\n",
    )

    assert _ask_problems(relative, tree) == [
        f"{relative}:{first + line}: names _try_show {_NOT_CALLED}"
    ]


def test_the_ask_check_finds_another_name_for_a_page_function_in_the_asker_too() -> None:
    relative = "ui/routes/secret_values/routes.py"
    source = (
        "async def _try_show(request):\n"
        "    return None\n"
        "async def _show(request):\n"
        "    show = _try_show\n"
        "    return await show(request)\n"
    )

    assert _ask_problems(relative, ast.parse(source)) == [
        f"{relative}:4: names _try_show {_NOT_CALLED}"
    ]


def test_the_ask_check_finds_another_name_for_a_page_function_of_an_imported_module() -> None:
    source = (
        "import meho_backplane.ui.routes.vault.routes as page\n"
        "run = page._dispatch\n"
        "async def _read(operator):\n"
        "    return await run(operator, reveal_secret=True)\n"
    )

    assert _ask_problems("ui/routes/other.py", ast.parse(source)) == [
        f"ui/routes/other.py:2: names _dispatch {_NOT_CALLED}"
    ]


@pytest.mark.parametrize(
    ("relative", "imports", "callee"),
    [
        (
            "ui/routes/other.py",
            "from meho_backplane.ui.routes.vault.routes import _dispatch as run_vault",
            "run_vault",
        ),
        (
            "ui/routes/other.py",
            "import meho_backplane.ui.routes.vault.routes as vault_routes",
            "vault_routes._dispatch",
        ),
        (
            "ui/routes/other.py",
            "from meho_backplane.ui.routes.vault import routes",
            "routes._dispatch",
        ),
        (
            "ui/routes/other.py",
            "import meho_backplane.ui.routes.vault.routes",
            "meho_backplane.ui.routes.vault.routes._dispatch",
        ),
        ("ui/routes/vault/other.py", "from .routes import _dispatch as run_vault", "run_vault"),
        ("ui/routes/vault/other.py", "from . import routes as page", "page._dispatch"),
        ("ui/routes/vault/__init__.py", "from .routes import _dispatch", "_dispatch"),
        ("ui/routes/operations/other.py", "from ..vault.routes import _dispatch", "_dispatch"),
    ],
)
def test_the_ask_check_finds_an_ask_under_an_imported_name(
    relative: str, imports: str, callee: str
) -> None:
    source = (
        f"{imports}\n"
        "async def _read(operator):\n"
        f"    await {callee}(operator, 'c', 'op', '', '', '', reveal_secret=True)\n"
    )

    assert _ask_problems(relative, ast.parse(source)) == [
        f"{relative}:3: asks _dispatch for a value; "
        "only _try_read in ui/routes/vault/value_read.py may"
    ]


@pytest.mark.parametrize(
    ("imports", "callee"),
    [
        ("from meho_backplane.ui.routes.middle import run_vault", "run_vault"),
        ("from meho_backplane.ui.routes.middle import run_vault as run", "run"),
        ("from meho_backplane.ui.routes import middle", "middle.run_vault"),
        ("from meho_backplane.ui.routes.middle import *", "run_vault"),
    ],
)
@pytest.mark.parametrize("middle_file", ["ui/routes/middle.py", "ui/routes/middle/__init__.py"])
def test_the_ask_check_finds_an_ask_under_a_name_from_a_module_that_imported_it(
    middle_file: str, imports: str, callee: str
) -> None:
    middle = ast.parse("from meho_backplane.ui.routes.vault.routes import _dispatch as run_vault\n")
    source = (
        f"{imports}\n"
        "async def _read(operator):\n"
        f"    await {callee}(operator, 'c', 'op', '', '', '', reveal_secret=True)\n"
    )

    problems = _ask_problems("ui/routes/other.py", ast.parse(source), (middle_file, middle))

    assert problems == [
        "ui/routes/other.py:3: asks _dispatch for a value; "
        "only _try_read in ui/routes/vault/value_read.py may"
    ]


@pytest.mark.parametrize(
    ("relative", "call"),
    [
        # The audit routes have their own ``_dispatch``: it runs an audit query.
        ("api/v1/audit.py", "_dispatch(filters, **{'operator': operator})"),
        # The Vault status page has its own ``_dispatch`` too.
        ("ui/routes/vault/status.py", "_dispatch(operator, 'c', 'op', **filters)"),
    ],
)
def test_the_ask_check_lets_another_function_with_the_name_of_the_run_function_pass(
    relative: str, call: str
) -> None:
    tree, _ = _copy_with(
        relative, f"async def _again(filters, operator):\n    return await {call}\n"
    )

    assert _ask_problems(relative, tree) == []


def test_the_ask_check_reads_no_function_that_only_has_the_name_of_a_page_function() -> None:
    source = (
        "async def _dispatch(filters, *, reveal_secret=False):\n"
        "    return filters\n"
        "class Page:\n"
        "    async def _try_show(self, **options):\n"
        "        return options\n"
        "    async def read(self, client, options):\n"
        "        await _dispatch(options, reveal_secret=True)\n"
        "        await self._try_show(**options)\n"
        "        await client._dispatch(reveal_secret=True)\n"
        "        await client._try_reveal_call()\n"
        "        return self._try_show\n"
    )

    assert _ask_problems("ui/routes/other.py", ast.parse(source)) == []


def test_the_ask_check_lets_a_vault_read_without_a_value_pass() -> None:
    source = _IMPORT_RUN + (
        "async def _versions(operator):\n"
        "    await _dispatch(operator, 'c', 'op', '', '', '')\n"
        "    await _dispatch(operator, 'c', 'op', '', '', '', reveal_secret=False)\n"
    )

    assert _ask_problems("ui/routes/other.py", ast.parse(source)) == []


@pytest.mark.parametrize(
    "parameters",
    [
        "operator, reveal_secret=False",  # a call can set it by position
        "operator, *, reveal_secret=True",
        "operator, *, reveal_secret",
        "operator, *, reveal_secret=None",
        "operator",
        "operator, **options",
    ],
)
def test_the_ask_check_finds_a_run_function_parameter_that_is_not_keyword_only_false(
    parameters: str,
) -> None:
    source = f"async def _dispatch({parameters}):\n    return {{}}\n"

    assert _vault_run_parameter_problems(ast.parse(source)) == [
        "ui/routes/vault/routes.py:1: reveal_secret of _dispatch "
        "is not keyword-only with the default False"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "async def _run(operator):\n    return {}\n",
        # A method with the short name is not the run function.
        "class Page:\n    async def _dispatch(self, *, reveal_secret=False):\n        return {}\n",
        "async def _dispatch(operator, *, reveal_secret=False):\n    return {}\n" * 2,
    ],
)
def test_the_ask_check_finds_a_vault_page_without_its_one_run_function(source: str) -> None:
    problems = _vault_run_parameter_problems(ast.parse(source))

    assert problems == ["ui/routes/vault/routes.py:0: not exactly one top-level function _dispatch"]


@pytest.mark.parametrize(
    ("page_function", "relative"),
    [
        ("_try_reveal_call", "ui/routes/operations/routes.py"),  # its own file: a second function
        ("_try_reveal_call", "ui/routes/vault/routes.py"),
        ("_try_show", "ui/routes/secret_values/routes.py"),  # its own file: a second function
        ("_try_show", "ui/routes/vault/routes.py"),
    ],
)
def test_the_ask_check_finds_a_second_caller_of_the_page_function_of_the_other_pages(
    page_function: str, relative: str
) -> None:
    home = _module_name({name: file for file, name in _PAGE_FUNCTIONS.items()}[page_function])
    tree, first = _copy_with(
        relative,
        f"from {home} import {page_function}\n"
        "async def _again(request, session, operator, form, attempt):\n"
        f"    return await {page_function}(request, session, operator, form, attempt)\n",
    )

    asker_file, asker = _ASKERS[page_function]
    assert _ask_problems(relative, tree) == [
        f"{relative}:{first + 2}: asks {page_function} for a value; "
        f"only {asker} in {asker_file} may"
    ]
