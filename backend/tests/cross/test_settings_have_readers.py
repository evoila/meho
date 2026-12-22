# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every field of ``Settings`` has code that reads it.

A setting that nothing reads looks like a switch, but does nothing. This
test fails when a field of :class:`meho_backplane.settings.Settings` has no
reader in the product code.

The test reads the source files, not the running product. A field is read
when one of these holds:

* A product file outside the settings modules reads an attribute with the
  name of the field (``settings.<field>``), or holds the name as a whole
  text (``getattr(settings, "<field>")``, or a table of field names). A
  comment, a docstring or a keyword argument does not count.
* A product file outside the settings modules reads the variable of the field
  from the environment itself (``os.environ.get("<FIELD>")``). Some switches
  that an agent sees are read that way, and ``GET /version`` shows the field.
* A property or method of a settings class reads the field, and that
  property or method is read in turn, by the same rule.

There is no list of allowed fields.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

from meho_backplane.settings import Settings

_SRC = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"

_WHAT_TO_DO = (
    "These fields of Settings have no reader. For each one, remove the field, its text in "
    "the docstring of its settings class and its line in the env reader, or add the code "
    "that reads it: "
)


def _settings_files() -> set[Path]:
    return {_SRC / "settings.py", *(_SRC / "_settings").glob("*.py")}


_VALIDATOR_DECORATORS = frozenset({"field_validator", "model_validator"})


def _docstring_ids(tree: ast.AST) -> set[int]:
    """Object ids of docstring string nodes on modules, classes and functions."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _decorator_name(decorator: ast.expr) -> str | None:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _is_validator(node: ast.FunctionDef) -> bool:
    return any(_decorator_name(dec) in _VALIDATOR_DECORATORS for dec in node.decorator_list)


def _env_name(node: ast.AST) -> str | None:
    """The variable that *node* reads with ``os.environ.get``, ``os.getenv`` or ``os.environ[]``."""
    if isinstance(node, ast.Call) and node.args:
        reader, name = ast.unparse(node.func), node.args[0]
        if reader not in ("os.environ.get", "os.getenv"):
            return None
    elif (
        isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Load)
        and ast.unparse(node.value) == "os.environ"
    ):
        name = node.slice
    else:
        return None
    return name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None


def _names_read(tree: ast.AST) -> set[str]:
    """What *tree* reads: attribute names, whole texts, and variables in lower case."""
    docstrings = _docstring_ids(tree)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            names.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                names.add(node.value)
        elif (variable := _env_name(node)) is not None:
            names.add(variable.lower())
    return names


def _fields_and_methods(settings_texts: Iterable[str]) -> tuple[set[str], dict[str, set[str]]]:
    """The fields of the settings classes, and what each property or method reads."""
    fields: set[str] = set()
    methods: dict[str, set[str]] = {}
    for text in settings_texts:
        for cls in ast.parse(text).body:
            if not isinstance(cls, ast.ClassDef):
                continue
            for item in cls.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    fields.add(item.target.id)
                elif isinstance(item, ast.FunctionDef) and not _is_validator(item):
                    body = ast.Module(body=item.body, type_ignores=[])
                    methods.setdefault(item.name, set()).update(_names_read(body))
    return fields, methods


def _unread_fields(settings_texts: Iterable[str], product_texts: Iterable[str]) -> list[str]:
    fields, methods = _fields_and_methods(settings_texts)
    read: set[str] = set()
    for text in product_texts:
        read |= _names_read(ast.parse(text))
    waiting = dict(methods)
    while reached := [name for name in waiting if name in read]:
        for name in reached:
            read |= waiting.pop(name)
    return sorted(fields - read)


def _texts(paths: Iterable[Path]) -> list[str]:
    return [path.read_text(encoding="utf-8") for path in sorted(paths)]


def test_every_setting_has_a_reader() -> None:
    settings_files = _settings_files()
    product_files = set(_SRC.rglob("*.py")) - settings_files
    unread = _unread_fields(_texts(settings_files), _texts(product_files))
    assert not unread, _WHAT_TO_DO + ", ".join(unread)


def test_the_search_finds_every_field_of_settings() -> None:
    """The search is not empty by mistake: it sees the same fields as the model."""
    fields, _ = _fields_and_methods(_texts(_settings_files()))
    assert fields == set(Settings.model_fields)


# ---------------------------------------------------------------------------
# The rule itself, on made-up files
# ---------------------------------------------------------------------------

_CLASS = """
class PartSettings(BaseModel):
    \"\"\"Text that names old_field.\"\"\"

    old_field: str = ""

    @field_validator("old_field")
    @classmethod
    def _check(cls, value: str) -> str:
        return value
"""

_PROPERTY = """
    @property
    def old_field_as_list(self) -> list[str]:
        return self._split()

    def _split(self) -> list[str]:
        return self.old_field.split(",")
"""


def test_a_field_that_nothing_reads_is_named() -> None:
    assert _unread_fields([_CLASS], ["print('hello')"]) == ["old_field"]


def test_an_attribute_or_a_whole_text_is_a_read() -> None:
    assert _unread_fields([_CLASS], ["x = get_settings().old_field"]) == []
    assert _unread_fields([_CLASS], ["x = getattr(settings, 'old_field')"]) == []


def test_a_direct_read_of_the_variable_is_a_read() -> None:
    assert _unread_fields([_CLASS], ['x = os.environ.get("OLD_FIELD", "")']) == []
    assert _unread_fields([_CLASS], ['x = os.getenv("OLD_FIELD")']) == []
    assert _unread_fields([_CLASS], ['x = os.environ["OLD_FIELD"]']) == []


def test_a_mention_is_not_a_read() -> None:
    mentions = [
        "# settings.old_field\n",
        '"""See :attr:`Settings.old_field`."""\n',
        '"""old_field"""\n',
        'class C:\n    """old_field"""\n',
        'def f() -> None:\n    """old_field"""\n',
        'async def g() -> None:\n    """old_field"""\n',
        "Settings(old_field='x')\n",
        "settings.old_field = 'x'\n",
        "settings.old_field_two\n",
        'os.environ["OLD_FIELD"] = "1"\n',
        'del os.environ["OLD_FIELD"]\n',
        "REMOVED = {'OLD_FIELD': 'nothing replaces it'}\n",
        "x = other.get('OLD_FIELD')\n",
    ]
    assert _unread_fields([_CLASS], mentions) == ["old_field"]


def test_a_validator_never_marks_a_field_as_read() -> None:
    with_validators = (
        _CLASS
        + """
    @model_validator(mode="after")
    def _validate_all(self) -> Self:
        _ = self.old_field
        return self

    @pydantic.field_validator("old_field")
    @classmethod
    def _check_again(cls, value: str) -> str:
        _ = cls.old_field
        return value
"""
    )
    assert _unread_fields([with_validators], ["x._validate_all()", "x._check_again('a')"]) == [
        "old_field"
    ]


def test_a_read_through_a_property_counts_only_when_the_property_is_read() -> None:
    with_property = _CLASS + _PROPERTY
    assert _unread_fields([with_property], ["settings.old_field_as_list"]) == []
    assert _unread_fields([with_property], ["settings.other"]) == ["old_field"]
    assert _unread_fields([_CLASS], ["settings.old_field_as_list"]) == ["old_field"]


def test_a_method_that_only_calls_itself_is_no_reader() -> None:
    loop = _CLASS + "\n    def again(self) -> str:\n        return self.again() + self.old_field\n"
    assert _unread_fields([loop], [""]) == ["old_field"]
