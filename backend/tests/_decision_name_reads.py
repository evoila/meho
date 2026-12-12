# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find the places where a module reads a name to decide.

The policy model (``docs/decisions/2026-11-29-policy-model.md``, decision
1, "The double check") says: nothing is guessed from a name or an HTTP
verb. :func:`name_reads` reads the source of one module with :mod:`ast`
and returns every place that breaks one of the five rules below. A comment
or a docstring is not code, so it never counts.

It finds a read that stands in the module itself. It does not follow a
call into another module, and it knows an op id by its name: ``op_id``, a
name that ends in ``_op_id``, a value read under such a key
(``row["op_id"]``, ``row.get("op_id")``, ``getattr(row, "op_id")``), or a
name that was set from one.

Each read carries its expression (:attr:`NameRead.code`), so an allowed
case can name the one expression it is for. The expression is the
comparison around the read. With no comparison it is the call around the
read, and with no call it is the read alone. ``and``, ``or``,
``if ... else``, a comprehension and a lambda end the search. An import is
one line for each imported name.

``tests/test_decisions_read_no_names.py`` runs it over the modules that
decide "run, wait or refuse".
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Final

from meho_backplane import delete_names
from meho_backplane.broadcast import events
from tests import _write_words

#: The op id is matched against a pattern, or a part of it is cut out.
NAME_PATTERN: Final = "name-pattern"
#: An HTTP verb is read: from an op id (``GET:``) or from the stored method.
HTTP_VERB: Final = "http-verb"
#: A list of names is imported or read.
NAME_LIST: Final = "name-list"
#: A function that guesses a class from an op id is imported or read.
GUESSED_CLASS: Final = "guessed-class"
#: The old mark ``hard_to_undo`` is read.
HARD_TO_UNDO: Final = "hard-to-undo"

#: What each rule forbids, in the words of the failure message.
RULE_TEXT: Final[dict[str, str]] = {
    NAME_PATTERN: (
        "a decision matches no op id against a pattern, a name start, a name "
        "ending or another part of the name"
    ),
    HTTP_VERB: "a decision reads no HTTP verb, from an op id or from the stored method",
    NAME_LIST: "a decision imports and reads no list of names",
    GUESSED_CLASS: (
        "a decision does not read resolve_op_class, classify_op or "
        "resolve_operation_op_class: they guess a class from the name of an operation"
    ),
    HARD_TO_UNDO: "a decision does not read hard_to_undo",
}

ALL_RULES: Final[frozenset[str]] = frozenset(RULE_TEXT)

#: The scope name of code that is in no function.
MODULE_SCOPE: Final = "<module>"

#: Modules that hold lists of names: the delete names, and the write words
#: that only tests read.
NAME_LIST_MODULES: Final[frozenset[str]] = frozenset(
    module.__name__.rpartition(".")[2] for module in (delete_names, _write_words)
)

#: The lists of names, and the functions that read an op id with them: every
#: public name of the delete names module and of the write words module, and
#: the lists of name endings that the class guess uses.
NAME_LIST_NAMES: Final[frozenset[str]] = (
    frozenset(delete_names.__all__)
    | frozenset(_write_words.__all__)
    | frozenset(name for name in vars(events) if name.endswith("_SUFFIXES"))
)

#: The functions that guess a class from an op id.
GUESSING_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        events.classify_op.__name__,
        events.resolve_op_class.__name__,
        events.resolve_operation_op_class.__name__,
    }
)

_HTTP_VERBS: Final[tuple[str, ...]] = (
    "GET",
    "HEAD",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "OPTIONS",
)
_VERB_AT_START: Final[re.Pattern[str]] = re.compile(rf"(?:{'|'.join(_HTTP_VERBS)}):")
#: A whole op id of an imported operation: a verb, a colon and a path, with
#: no pattern sign in it.
_WHOLE_VERB_OP_ID: Final[re.Pattern[str]] = re.compile(
    rf"(?:{'|'.join(_HTTP_VERBS)}):/[^*?\[\]\s]*"
)
_METHOD_FIELDS: Final[frozenset[str]] = frozenset({"method", "http_method"})

_OP_ID_NAME: Final[re.Pattern[str]] = re.compile(r"(?:\w*_)?op_id|operation_id")
_GLOB_MODULE: Final = "fnmatch"
_GLOB_CALLS: Final[frozenset[str]] = frozenset({"fnmatch", "fnmatchcase"})
_REGEX_MODULE: Final = "re"
_NAME_PART_CALLS: Final[frozenset[str]] = frozenset(
    {
        "endswith",
        "find",
        "index",
        "partition",
        "removeprefix",
        "removesuffix",
        "rfind",
        "rindex",
        "rpartition",
        "rsplit",
        "split",
        "startswith",
    }
)
_REGEX_CALLS: Final[frozenset[str]] = frozenset(
    {"findall", "finditer", "fullmatch", "match", "search", "split", "sub", "subn"}
)
_SAME_TEXT_CALLS: Final[frozenset[str]] = frozenset(
    {"casefold", "lower", "lstrip", "rstrip", "strip", "upper"}
)
#: Where the search for the expression of a read ends.
_EXPRESSION_ENDS: Final = (
    ast.BoolOp,
    ast.IfExp,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


@dataclass(frozen=True)
class NameRead:
    """One place where a module reads a name."""

    module: str
    line: int
    function: str
    rule: str
    what: str
    #: The expression of the read, as :func:`ast.unparse` writes it.
    code: str

    def message(self) -> str:
        """Return the failure line: the module, the line and the rule it breaks."""
        return (
            f"{self.module}:{self.line} in {self.function}: {self.what}, in "
            f"`{self.code}`. Rule {self.rule!r}: {RULE_TEXT[self.rule]}."
        )


def _called_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_op_id_key(node: ast.expr) -> bool:
    """Return whether *node* is the text of a key that holds an op id, such as ``"op_id"``."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and bool(_OP_ID_NAME.fullmatch(node.value))
    )


def _whole_op_id_keys(key: ast.expr) -> list[ast.expr]:
    """Return the texts in the lookup key *key* that are a whole op id with a verb."""
    parts = key.elts if isinstance(key, ast.Tuple) else [key]
    return [
        part
        for part in parts
        if isinstance(part, ast.Constant)
        and isinstance(part.value, str)
        and _WHOLE_VERB_OP_ID.fullmatch(part.value)
    ]


class _Scanner(ast.NodeVisitor):
    def __init__(self, module: str, rules: frozenset[str]) -> None:
        self.reads: list[NameRead] = []
        self._module = module
        self._rules = rules
        self._scope: list[str] = []
        self._path: list[ast.AST] = []
        self._list_names: set[str] = set(NAME_LIST_NAMES)
        self._guess_names: set[str] = set(GUESSING_FUNCTIONS)
        self._glob_names: set[str] = {_GLOB_MODULE, *_GLOB_CALLS}
        self._regex_names: set[str] = set()
        self._lookup_keys: set[int] = set()
        self._op_id_names: list[set[str]] = [set()]

    def visit(self, node: ast.AST) -> None:
        self._path.append(node)
        try:
            super().visit(node)
        finally:
            self._path.pop()

    def _expression(self) -> str:
        """Return the expression of the node that is being read (see the module text)."""
        around: list[ast.expr] = []
        for node in reversed(self._path):
            if isinstance(node, ast.keyword):
                continue
            if isinstance(node, _EXPRESSION_ENDS) or not isinstance(node, ast.expr):
                break
            around.append(node)
        comparisons = [node for node in around if isinstance(node, ast.Compare)]
        calls = [node for node in around if isinstance(node, ast.Call)]
        if comparisons:
            return ast.unparse(comparisons[-1])
        if calls:
            return ast.unparse(calls[0])
        return ast.unparse(around[0] if around else self._path[-1])

    def _add(self, node: ast.AST, rule: str, what: str, code: str | None = None) -> None:
        if rule not in self._rules:
            return
        function = ".".join(self._scope) or MODULE_SCOPE
        self.reads.append(
            NameRead(
                self._module,
                getattr(node, "lineno", 0),
                function,
                rule,
                what,
                self._expression() if code is None else code,
            )
        )

    def _is_op_id(self, node: ast.expr) -> bool:
        """Return whether *node* is an op id, also after ``str()``, ``or`` or ``.strip()``."""
        if isinstance(node, ast.Name):
            return bool(_OP_ID_NAME.fullmatch(node.id)) or node.id in self._op_id_names[-1]
        if isinstance(node, ast.Attribute):
            return bool(_OP_ID_NAME.fullmatch(node.attr))
        if isinstance(node, ast.BoolOp):
            return any(self._is_op_id(value) for value in node.values)
        if isinstance(node, ast.IfExp):
            return self._is_op_id(node.body) or self._is_op_id(node.orelse)
        if isinstance(node, ast.Subscript):
            return self._is_op_id(node.value) or _is_op_id_key(node.slice)
        if isinstance(node, ast.Call):
            return self._is_op_id_call(node)
        return False

    def _is_op_id_call(self, node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "str" and node.args:
                return self._is_op_id(node.args[0])
            return func.id == "getattr" and len(node.args) > 1 and _is_op_id_key(node.args[1])
        if isinstance(func, ast.Attribute):
            if func.attr in _SAME_TEXT_CALLS:
                return self._is_op_id(func.value)
            return func.attr == "get" and bool(node.args) and _is_op_id_key(node.args[0])
        return False

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self._scope.append(node.name)
        self._op_id_names.append(set(self._op_id_names[-1]))
        self.generic_visit(node)
        self._op_id_names.pop()
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_Expr(self, node: ast.Expr) -> None:
        if not _is_text(node.value):
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            if NAME_LIST_MODULES.intersection(alias.name.split(".")):
                code = ast.unparse(ast.Import(names=[alias]))
                self._add(node, NAME_LIST, f"imports the name list module {alias.name}", code)
                self._list_names.add(local)
            elif alias.name == _GLOB_MODULE:
                self._glob_names.add(local)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        from_name_list = bool(NAME_LIST_MODULES.intersection((node.module or "").split(".")))
        for alias in node.names:
            local = alias.asname or alias.name
            code = ast.unparse(ast.ImportFrom(module=node.module, names=[alias], level=node.level))
            if alias.name in GUESSING_FUNCTIONS:
                self._add(node, GUESSED_CLASS, f"imports {alias.name}", code)
                self._guess_names.add(local)
            elif from_name_list or alias.name in NAME_LIST_MODULES | NAME_LIST_NAMES:
                self._add(node, NAME_LIST, f"imports {alias.name} from {node.module}", code)
                self._list_names.add(local)
            elif node.module == _GLOB_MODULE:
                self._glob_names.add(local)
            elif node.module == _REGEX_MODULE and alias.name in _REGEX_CALLS:
                self._regex_names.add(local)

    def _remember_op_id(self, target: ast.expr, value: ast.expr | None) -> None:
        if value is not None and isinstance(target, ast.Name) and self._is_op_id(value):
            self._op_id_names[-1].add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._remember_op_id(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._remember_op_id(node.target, node.value)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return
        if node.id in self._list_names:
            self._add(node, NAME_LIST, f"reads the name list {node.id}")
        elif node.id in self._guess_names:
            self._add(node, GUESSED_CLASS, f"reads {node.id}")
        elif node.id in self._glob_names and not self._is_glob_attribute(self._path[-2]):
            self._add(node, NAME_PATTERN, f"reads the pattern matcher {node.id}")
        elif node.id == "hard_to_undo":
            self._add(node, HARD_TO_UNDO, "reads hard_to_undo")

    @staticmethod
    def _is_glob_attribute(node: ast.AST) -> bool:
        return isinstance(node, ast.Attribute) and node.attr in _GLOB_CALLS

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            if node.attr in GUESSING_FUNCTIONS:
                self._add(node, GUESSED_CLASS, f"reads {node.attr}")
            elif node.attr in _GLOB_CALLS:
                self._add(node, NAME_PATTERN, f"reads the pattern matcher {node.attr}")
            elif node.attr == "hard_to_undo":
                self._add(node, HARD_TO_UNDO, "reads the field hard_to_undo")
            elif node.attr in _METHOD_FIELDS:
                self._add(node, HTTP_VERB, f"reads the HTTP verb field .{node.attr}")
            elif node.attr in NAME_LIST_NAMES:
                self._add(node, NAME_LIST, f"reads the name list {node.attr}")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if not isinstance(node.value, str) or id(node) in self._lookup_keys:
            return
        if _VERB_AT_START.match(node.value):
            self._add(node, HTTP_VERB, f"the text {node.value!r} starts with an HTTP verb")
        elif node.value in _HTTP_VERBS:
            self._add(node, HTTP_VERB, f"the text {node.value!r} is an HTTP verb")
        elif node.value == "hard_to_undo":
            self._add(node, HARD_TO_UNDO, "reads hard_to_undo by its name")

    def _reads_op_id_text(self, node: ast.Call) -> bool:
        """Return whether a text method such as ``.endswith()`` is called on an op id."""
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in _NAME_PART_CALLS:
            return False
        if isinstance(func.value, ast.Name) and func.value.id == "str" and node.args:
            return self._is_op_id(node.args[0])
        return self._is_op_id(func.value)

    def _is_regex_call(self, node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in self._regex_names
        return isinstance(func, ast.Attribute) and func.attr in _REGEX_CALLS

    def visit_Call(self, node: ast.Call) -> None:
        called = _called_name(node.func)
        values = [*node.args, *(keyword.value for keyword in node.keywords)]
        if self._reads_op_id_text(node):
            self._add(node, NAME_PATTERN, f"calls .{called}() on an op id")
        elif self._is_regex_call(node) and any(self._is_op_id(value) for value in values):
            self._add(node, NAME_PATTERN, f"calls {called}() with an op id")
        if isinstance(node.func, ast.Attribute) and called == "get" and node.args:
            self._lookup_keys.update(id(key) for key in _whole_op_id_keys(node.args[0]))
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        left = node.left
        for operator, right in zip(node.ops, node.comparators, strict=True):
            inside = isinstance(operator, ast.In | ast.NotIn)
            if inside and _is_text(left) and self._is_op_id(right):
                self._add(node, NAME_PATTERN, "looks for a text inside an op id")
            left = right
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.slice, ast.Slice) and self._is_op_id(node.value):
            self._add(node, NAME_PATTERN, "cuts a part out of an op id")
        self._lookup_keys.update(id(key) for key in _whole_op_id_keys(node.slice))
        self.generic_visit(node)


def name_reads(source: str, module: str, rules: frozenset[str] = ALL_RULES) -> tuple[NameRead, ...]:
    """Return every place in *source* that breaks one of *rules*, in line order.

    *module* is the path the failure message names. A source that Python
    cannot parse raises :class:`SyntaxError`: an unread module must never
    look like a clean one.
    """
    scanner = _Scanner(module, rules)
    scanner.visit(ast.parse(source, filename=module))
    return tuple(sorted(scanner.reads, key=lambda read: (read.line, read.rule, read.what)))
