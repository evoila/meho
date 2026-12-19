# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The package builds every ``httpx`` client with ``kit.build_http_client``.

``kit.build_http_client(...)`` returns an ``httpx.AsyncClient`` with the check
of the caller's block as its request hook, so the check runs right before each
request. It is the one supported way.

The test reads every file of the package with :mod:`ast`. It does not run
them. It looks up what each name means, so another name does not hide a
client:

- the file's imports: ``import httpx as hx``, ``from httpx import AsyncClient
  as C``, an import from a module under ``httpx`` (``from httpx._api import
  get``);
- the other files of the package: a name that a file brings in from another
  file of the package (``from .client import AsyncClient``, or the package's
  full path) means what it means in that file;
- a plain name set from a name with a meaning (``h = httpx``);
- ``getattr(httpx, "AsyncClient")``, ``importlib.import_module("httpx")`` and
  ``__import__("httpx")``. When the name in such a call is not a fixed text,
  the call is reported.

It reports each use of a name that builds an ``httpx`` client:

- ``httpx.AsyncClient`` and ``httpx.Client``: a call, a class that inherits
  from it, or any other use such as ``factory = httpx.AsyncClient``. A type
  annotation is fine.
- the request functions of ``httpx`` (``httpx.get``, ``httpx.post``,
  ``httpx.request``, ``httpx.stream``, ...), also under a module of ``httpx``
  (``httpx._api.get``): each builds a client for one request;
- ``from httpx import *``, also from a module of ``httpx``;
- a transport that retries by itself (``httpx.AsyncHTTPTransport(retries=3)``):
  its retries go out without the check.

It also reports each write to an attribute named ``event_hooks`` after a
client is built: httpx then replaces both hook lists, so the check can be
gone. That is an assignment, an item assignment, ``+=``, ``del``, and a call
of ``update``, ``clear``, ``pop``, ``popitem`` or ``setdefault`` on it (or of
``clear``, ``pop`` or ``remove`` on one of its lists). The one write it does
not report is an assignment of a dict literal, or ``dict(...)``, whose one
``"request"`` key holds a list or tuple that names ``kit.check_before_send``.
A write through ``setattr`` or through ``vars()`` is not seen.

A file that must use a blocking client goes into ``EXCEPTIONS``. The test
cannot see clients that are not ``httpx`` (a vendor library, a database
driver, an SSH connection): those call ``await kit.check_before_send()``
right before each call that sends, and each needs a test that runs it.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

#: The package's own folder, as a module name. Rename it with the folder.
PACKAGE = "meho_backplane.connectors.example_widget"

#: Files that use the blocking ``httpx.Client``. The key is the file's path
#: inside the package folder. The value is one line that says where the file
#: calls ``await kit.check_before_send()``. An entry leaves out only the uses of
#: ``httpx.Client`` in that file: every other client in it is still reported.
EXCEPTIONS: dict[str, str] = {}

_CLIENTS = {"AsyncClient", "Client"}
_BLOCKING_CLIENT = "Client"
_REQUEST_FUNCTIONS = {
    "request",
    "stream",
    "get",
    "options",
    "head",
    "post",
    "put",
    "patch",
    "delete",
}
_TRANSPORTS = {"AsyncHTTPTransport", "HTTPTransport"}


def _package_folder() -> Path:
    spec = importlib.util.find_spec(PACKAGE)
    assert spec is not None and spec.submodule_search_locations, f"{PACKAGE} not found"
    return Path(next(iter(spec.submodule_search_locations)))


#: Rounds of the name lookup over the whole package. Each round follows one
#: more step of a name that is set from another name.
_MAX_ROUNDS = 10

#: The longest full name the lookup builds, in parts. Names that files set
#: from each other can grow without end; the lookup stops there.
_MAX_PARTS = 30

Names = dict[str, set[str]]


def _is_httpx(module: str | None) -> bool:
    return module is not None and (module == "httpx" or module.startswith("httpx."))


def _from_module(node: ast.ImportFrom, module: str, is_init: bool) -> str:
    """The full module name of a ``from ... import`` line, also of a relative one."""
    if not node.level:
        return node.module or ""
    base = module.split(".") if is_init else module.split(".")[:-1]
    base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _imports(tree: ast.Module, module: str, is_init: bool) -> tuple[Names, set[str]]:
    """Each name the file's imports bind, with every full name it stands for.

    Also the modules of its ``from ... import *`` lines.
    """
    names: Names = {}
    stars: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names.setdefault(alias.asname, set()).add(alias.name)
                else:
                    root = alias.name.split(".")[0]
                    names.setdefault(root, set()).add(root)
        elif isinstance(node, ast.ImportFrom):
            source = _from_module(node, module, is_init)
            for alias in node.names:
                if alias.name == "*":
                    stars.add(source)
                else:
                    full = f"{source}.{alias.name}"
                    names.setdefault(alias.asname or alias.name, set()).add(full)
    return names, stars


class _Package:
    """What each name means in each file of a package.

    A name that a file brings in from another file of the package means what
    it means in that file. A plain name set from another name means the same.
    """

    def __init__(self, trees: dict[str, tuple[ast.Module, bool]]) -> None:
        self.trees = {module: tree for module, (tree, _) in trees.items()}
        self.tables: dict[str, Names] = {}
        stars: dict[str, set[str]] = {}
        for module, (tree, is_init) in trees.items():
            self.tables[module], stars[module] = _imports(tree, module, is_init)
        for _ in range(_MAX_ROUNDS):
            while self._take_all_stars(stars):
                pass
            if not self._take_all_assignments():
                break

    def _take_all_stars(self, stars: dict[str, set[str]]) -> bool:
        """One star step for every file; True when it added a meaning."""
        changed = False
        for module in self.tables:
            changed |= self._take_stars(module, stars[module])
        return changed

    def _take_all_assignments(self) -> bool:
        """One assignment step for every file; True when it added a meaning."""
        changed = False
        for module in self.tables:
            changed |= self._take_assignments(module)
        return changed

    def _take_stars(self, module: str, stars: set[str]) -> bool:
        """Add the names of each package file that *module* star-imports."""
        changed = False
        for source in stars & self.tables.keys():
            for name, meanings in self.tables[source].items():
                changed |= _add(self.tables[module], name, meanings)
        return changed

    def _take_assignments(self, module: str) -> bool:
        """Add what a plain name means when it is set from a name with a meaning."""
        changed = False
        for node in ast.walk(self.trees[module]):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            meanings = {".".join(parts) for parts in self.full_name(value, module)}
            for target in targets:
                if isinstance(target, ast.Name) and meanings:
                    changed |= _add(self.tables[module], target.id, meanings)
        return changed

    def expand(self, full: str) -> set[str]:
        """*full*, and what it means when it starts with a name of a package file."""
        found = {full}
        todo = [full]
        while todo:
            parts = todo.pop().split(".")
            for cut in range(1, len(parts)):
                source, name = ".".join(parts[:cut]), parts[cut]
                for meaning in self.tables.get(source, {}).get(name, ()):
                    target = ".".join([meaning, *parts[cut + 1 :]])
                    if target not in found and target.count(".") < _MAX_PARTS:
                        found.add(target)
                        todo.append(target)
        return found

    def full_name(self, node: ast.AST, module: str) -> list[list[str]]:
        """The parts of each full name *node* may stand for, when it starts with an import."""
        if isinstance(node, ast.Name):
            bases = self.tables[module].get(node.id, set())
        elif isinstance(node, ast.Attribute):
            bases = {".".join([*base, node.attr]) for base in self.full_name(node.value, module)}
        elif isinstance(node, ast.Call):
            bases = self._called_name(node, module)
        else:
            return []
        return [full.split(".") for full in sorted({e for b in bases for e in self.expand(b)})]

    def _called_name(self, call: ast.Call, module: str) -> set[str]:
        """The full name of ``getattr(x, "a")``, ``import_module("m")`` or ``__import__("m")``."""
        kind = self._dynamic_kind(call, module)
        argument = _name_argument(call, kind) if kind else None
        text = _fixed_text(argument) if argument is not None else None
        if text is None:
            return set()
        if kind == "getattr":
            return {".".join([*base, text]) for base in self.full_name(call.args[0], module)}
        if text.startswith("."):
            return set()
        return {text if kind == "import_module" else text.split(".")[0]}

    def _dynamic_kind(self, call: ast.Call, module: str) -> str | None:
        """``getattr``, ``import_module`` or ``__import__`` when *call* is one, else None."""
        if isinstance(call.func, ast.Name) and call.func.id in {"getattr", "__import__"}:
            kind = call.func.id
        elif ["importlib", "import_module"] in self.full_name(call.func, module):
            kind = "import_module"
        else:
            return None
        return kind

    def unknown_name(self, call: ast.Call, module: str) -> bool:
        """True for ``getattr`` on ``httpx`` or an import, with a name that is not a fixed text."""
        kind = self._dynamic_kind(call, module)
        if kind is None:
            return False
        argument = _name_argument(call, kind)
        if kind == "getattr":
            return (
                argument is not None
                and _fixed_text(argument) is None
                and any(parts[0] == "httpx" for parts in self.full_name(call.args[0], module))
            )
        text = _fixed_text(argument) if argument is not None else None
        return text is None or text.startswith(".")


def _name_argument(call: ast.Call, kind: str) -> ast.expr | None:
    """The name argument of a ``getattr`` or import call; None when the call does not show it.

    An import call takes the module name first, or as the ``name`` keyword.
    """
    if kind == "getattr":
        return call.args[1] if len(call.args) >= 2 else None
    if call.args:
        return call.args[0]
    return next((keyword.value for keyword in call.keywords if keyword.arg == "name"), None)


def _add(names: Names, name: str, meanings: set[str]) -> bool:
    known = names.setdefault(name, set())
    if meanings <= known:
        return False
    known |= meanings
    return True


def _fixed_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _annotations(tree: ast.Module) -> set[int]:
    """The ids of the nodes inside a type annotation."""
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.AnnAssign) and node.annotation is not None:
            roots.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns:
            roots.append(node.returns)
        elif isinstance(node, ast.TypeAlias):
            roots.append(node.value)
    return {id(part) for root in roots for part in ast.walk(root)}


def _retries_other_than_zero(call: ast.Call) -> bool:
    """True unless the call shows 0 retries: only keywords, and ``retries`` is 0 or absent."""
    if call.args or any(keyword.arg is None for keyword in call.keywords):
        return True
    return any(
        keyword.arg == "retries"
        and not (isinstance(keyword.value, ast.Constant) and keyword.value.value == 0)
        for keyword in call.keywords
    )


def _builds_a_client(parts: list[str]) -> bool:
    """A client class, or a request function at any depth under ``httpx``."""
    return parts[0] == "httpx" and (
        parts[-1] in _CLIENTS or (len(parts) >= 2 and parts[-1] in _REQUEST_FUNCTIONS)
    )


def _findings(node: ast.AST, package: _Package, module: str, skip: set[int]) -> set[str]:
    """What *node* builds, under each meaning of its name; empty when it builds no client."""
    if isinstance(node, ast.ImportFrom):
        star = any(alias.name == "*" for alias in node.names)
        return {"httpx.*"} if star and node.level == 0 and _is_httpx(node.module) else set()
    found: set[str] = set()
    if isinstance(node, ast.Call):
        found |= {
            "retries"
            for parts in package.full_name(node.func, module)
            if parts[0] == "httpx" and parts[-1] in _TRANSPORTS and _retries_other_than_zero(node)
        }
        if package.unknown_name(node, module):
            found.add("unknown name")
    elif not isinstance(node, ast.Name | ast.Attribute) or not isinstance(node.ctx, ast.Load):
        return set()
    if id(node) in skip:
        return found
    return found | {
        parts[-1] for parts in package.full_name(node, module) if _builds_a_client(parts)
    }


#: Methods that change the ``event_hooks`` dict, or one of its hook lists, so
#: that the check can be gone.
_HOOK_CHANGES = {"update", "clear", "pop", "popitem", "setdefault", "remove"}
_CHECK = ["meho_connector_kit", "check_before_send"]


def _on_event_hooks(node: ast.AST) -> bool:
    """True when *node* is ``x.event_hooks``, or a part of it (``x.event_hooks["request"]``)."""
    while isinstance(node, ast.Attribute | ast.Subscript):
        if isinstance(node, ast.Attribute) and node.attr == "event_hooks":
            return True
        node = node.value
    return False


def _leaves(target: ast.AST) -> list[ast.AST]:
    """Each name a target writes, through ``a, b = ...``, ``[a, b] = ...`` and ``*a``."""
    if isinstance(target, ast.Tuple | ast.List):
        return [leaf for element in target.elts for leaf in _leaves(element)]
    if isinstance(target, ast.Starred):
        return _leaves(target.value)
    return [target]


def _writes_event_hooks(targets: list[ast.AST]) -> bool:
    """True when one of *targets*, or a part of one, is ``x.event_hooks``."""
    return any(_on_event_hooks(leaf) for target in targets for leaf in _leaves(target))


def _names_the_check(value: ast.AST, package: _Package, module: str) -> bool:
    """True when *value* is a list or tuple literal that holds ``kit.check_before_send``."""
    return isinstance(value, ast.List | ast.Tuple) and any(
        _CHECK in package.full_name(element, module) for element in value.elts
    )


def _keeps_the_check(value: ast.AST, package: _Package, module: str) -> bool:
    """True for a dict literal or ``dict(...)`` whose one ``"request"`` key names the check."""
    if isinstance(value, ast.Dict):
        keys = [key for key in value.keys if key is not None]
        if len(keys) != len(value.keys):
            return False
        pairs = [(_fixed_text(key), item) for key, item in zip(keys, value.values, strict=True)]
        if any(name is None for name, _ in pairs):
            return False
    elif (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "dict"
        and not value.args
        and all(keyword.arg is not None for keyword in value.keywords)
    ):
        pairs = [(keyword.arg, keyword.value) for keyword in value.keywords]
    else:
        return False
    requests = [item for key, item in pairs if key == "request"]
    return len(requests) == 1 and _names_the_check(requests[0], package, module)


def _hook_writes(tree: ast.Module, package: _Package, module: str) -> set[int]:
    """The line of each write to ``event_hooks`` that can drop the check."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            whole = [t for t in targets if isinstance(t, ast.Attribute) and t.attr == "event_hooks"]
            kept = whole == targets and _keeps_the_check(node.value, package, module)
            if not kept and _writes_event_hooks(targets):
                lines.add(node.lineno)
        elif isinstance(node, ast.AugAssign | ast.For | ast.AsyncFor):
            if _writes_event_hooks([node.target]):
                lines.add(node.lineno)
        elif isinstance(node, ast.comprehension):
            if _writes_event_hooks([node.target]):
                lines.add(node.target.lineno)
        elif isinstance(node, ast.Delete):
            if _writes_event_hooks(node.targets):
                lines.add(node.lineno)
        elif isinstance(node, ast.withitem):
            if node.optional_vars is not None and _writes_event_hooks([node.optional_vars]):
                lines.add(node.optional_vars.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _HOOK_CHANGES
            and _on_event_hooks(node.func.value)
        ):
            lines.add(node.lineno)
    return lines


def _lines(package: _Package, module: str, *, blocking_client_allowed: bool) -> list[int]:
    tree = package.trees[module]
    skip = _annotations(tree)
    allowed = {_BLOCKING_CLIENT} if blocking_client_allowed else set()
    return sorted(
        {node.lineno for node in ast.walk(tree) if _findings(node, package, module, skip) - allowed}
        | _hook_writes(tree, package, module)
    )


def clients_found(source: str, *, blocking_client_allowed: bool = False) -> list[int]:
    """The line of each way to build an ``httpx`` client in *source*, other than the kit's.

    With *blocking_client_allowed*, the uses of ``httpx.Client`` are left out.
    """
    module = f"{PACKAGE}._source"
    package = _Package({module: (ast.parse(source), False)})
    return _lines(package, module, blocking_client_allowed=blocking_client_allowed)


def _module_name(relative: Path, package: str) -> tuple[str, bool]:
    """The module name of a file of the package, and whether it is an ``__init__.py``."""
    parts = list(relative.with_suffix("").parts)
    is_init = parts[-1] == "__init__"
    return ".".join([package, *(parts[:-1] if is_init else parts)]), is_init


def files_with_clients(
    folder: Path, exceptions: dict[str, str], package: str = PACKAGE
) -> dict[str, list[int]]:
    """The lines of each file in *folder* that build an ``httpx`` client another way.

    *package* is the module name of *folder*. The test reads all files first,
    so a name from another file of the package means what it means there.
    """
    files = sorted(folder.rglob("*.py"))
    assert files, f"no Python files in {folder}"
    paths = {path.relative_to(folder).as_posix(): path for path in files}
    missing = sorted(set(exceptions) - paths.keys())
    assert not missing, f"EXCEPTIONS lists files that are not in the package: {missing}"
    modules = {
        name: _module_name(path.relative_to(folder), package) for name, path in paths.items()
    }
    parsed = _Package(
        {
            module: (ast.parse(paths[name].read_text(encoding="utf-8")), is_init)
            for name, (module, is_init) in modules.items()
        }
    )
    return {
        name: lines
        for name, (module, _) in modules.items()
        if (lines := _lines(parsed, module, blocking_client_allowed=name in exceptions))
    }


def exceptions_text(exceptions: dict[str, str]) -> str:
    """The list of exceptions, one file per line."""
    if not exceptions:
        return "EXCEPTIONS: none"
    return "\n".join(
        ["EXCEPTIONS (httpx.Client allowed):"]
        + [f"- {name}: {where}" for name, where in sorted(exceptions.items())]
    )


def test_every_httpx_client_of_the_package_comes_from_the_kit() -> None:
    """No file of the package builds an ``httpx`` client another way."""
    print(exceptions_text(EXCEPTIONS))
    found = files_with_clients(_package_folder(), EXCEPTIONS)
    assert found == {}, (
        "These files build an httpx client another way than kit.build_http_client "
        f"(file: lines): {found}. Use kit.build_http_client(...). A file that must use "
        "the blocking httpx.Client goes into EXCEPTIONS, with one line that says where "
        "it calls await kit.check_before_send(). A line that writes to a client's "
        'event_hooks can drop the check: set it only to a dict whose one "request" '
        "key holds a list with kit.check_before_send."
    )


_IMPORTS = "import httpx\nimport meho_connector_kit as kit\n"


def test_the_kit_function_passes() -> None:
    """A client from the kit, an annotation and other ``httpx`` names pass."""
    source = _IMPORTS + (
        "async def fetch(url: str, client: httpx.AsyncClient | None = None) -> httpx.Response:\n"
        "    client = kit.build_http_client(base_url='https://t', follow_redirects=False,\n"
        "        transport=httpx.AsyncHTTPTransport(retries=0))\n"
        "    try:\n"
        "        return await client.get(url)\n"
        "    except httpx.HTTPError:\n"
        "        raise\n"
        "type Pool = dict[str, httpx.AsyncClient]\n"
    )
    assert clients_found(source) == []


def test_every_other_way_is_found() -> None:
    """Each way to build an ``httpx`` client other than the kit's is found."""
    cases = {
        "direct": "c = httpx.AsyncClient()\n",
        "with the hook": (
            'c = httpx.AsyncClient(event_hooks={"request": [kit.check_before_send]})\n'
        ),
        "blocking": 'c = httpx.Client(event_hooks={"request": [kit.check_before_send]})\n',
        "hooks by name": "c = httpx.AsyncClient(event_hooks=hooks)\n",
        "hook replaced by a spread": (
            'c = httpx.AsyncClient(event_hooks={"request": [kit.check_before_send], **d})\n'
        ),
        "hook replaced by a second key": (
            'c = httpx.AsyncClient(event_hooks={"request": [kit.check_before_send],'
            ' "request": []})\n'
        ),
        "subclass": "class NoRedirects(httpx.AsyncClient): ...\n",
        "alias": "factory = httpx.AsyncClient\n",
        "partial": "import functools\nc = functools.partial(httpx.AsyncClient, timeout=5)\n",
        "request function": "r = httpx.get('https://t')\n",
        "transport retries": "t = httpx.AsyncHTTPTransport(retries=2)\n",
        "transport retries by name": "t = httpx.AsyncHTTPTransport(retries=n)\n",
        "blocking transport retries": "t = httpx.HTTPTransport(retries=1)\n",
    }
    for case, line in cases.items():
        source = _IMPORTS + line
        assert clients_found(source) == [source.count("\n")], case


def test_a_client_under_another_import_name_is_found() -> None:
    """The name is looked up in the imports, so renaming it hides nothing."""
    assert clients_found("import httpx as hx\nc = hx.AsyncClient()\n") == [2]
    assert clients_found("from httpx import AsyncClient as C\nc = C()\n") == [2]
    assert clients_found("from httpx import Client\nclass S(Client):\n    pass\n") == [2]
    assert clients_found("import httpx._client as m\nc = m.AsyncClient()\n") == [2]
    assert clients_found("from httpx import post as send\nsend('https://t')\n") == [2]
    assert clients_found("from httpx import *\n") == [1]
    assert clients_found("AsyncClient = object\nc = AsyncClient()\n") == []


def test_a_name_that_two_imports_bind_keeps_every_meaning() -> None:
    """An import of the same name in another function hides no client."""
    source = (
        "def sync_fetch():\n"
        "    from httpx import Client\n"
        "    return Client()\n"
        "def other():\n"
        "    from ftplib import FTP as Client\n"
        "    return Client()\n"
    )
    assert 3 in clients_found(source)


def test_a_transport_whose_retries_are_unknown_is_found() -> None:
    """A ``**`` spread or positional arguments do not show 0 retries."""
    for transport in ("AsyncHTTPTransport", "HTTPTransport"):
        source = _IMPORTS + (
            f"a = httpx.{transport}(**options)\n"
            f"b = httpx.{transport}(True, None, None, None, None, 0, 2)\n"
            f"c = httpx.{transport}(retries=0)\n"
            f"d = httpx.{transport}()\n"
        )
        assert clients_found(source) == [3, 4], transport
        assert clients_found(source, blocking_client_allowed=True) == [3, 4], transport


def test_a_listed_file_leaves_out_only_its_blocking_client(tmp_path: Path) -> None:
    """A listed file passes with ``httpx.Client``, and still reports any other client."""
    (tmp_path / "fetch.py").write_text(
        "import httpx\nsync_client = httpx.Client(base_url='https://t', follow_redirects=False)\n",
        encoding="utf-8",
    )
    listed = {"fetch.py": "fetch() calls the check right before asyncio.to_thread"}
    assert files_with_clients(tmp_path, {}) == {"fetch.py": [2]}
    assert files_with_clients(tmp_path, listed) == {}

    (tmp_path / "fetch.py").write_text(
        "import httpx\nsync_client = httpx.Client()\nasync_client = httpx.AsyncClient()\n",
        encoding="utf-8",
    )
    assert files_with_clients(tmp_path, listed) == {"fetch.py": [3]}


def test_the_exceptions_are_printed_and_must_exist(tmp_path: Path) -> None:
    """The list names each file and its line; an entry for a missing file fails."""
    listed = {"fetch.py": "fetch() calls the check right before asyncio.to_thread"}
    assert exceptions_text(listed) == (
        "EXCEPTIONS (httpx.Client allowed):\n"
        "- fetch.py: fetch() calls the check right before asyncio.to_thread"
    )
    assert exceptions_text({}) == "EXCEPTIONS: none"
    (tmp_path / "other.py").write_text("x = 1\n", encoding="utf-8")
    try:
        files_with_clients(tmp_path, listed)
    except AssertionError as error:
        assert "fetch.py" in str(error)
    else:
        raise AssertionError("a missing file in EXCEPTIONS must fail")


_PACKAGE_FILES = {
    "__init__.py": "",
    "a.py": "from httpx import AsyncClient\n",
}


def _package_findings(
    tmp_path: Path, files: dict[str, str], exceptions: dict[str, str] | None = None
) -> dict[str, list[int]]:
    """The findings of a package made of *files* (path: source) in *tmp_path*."""
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    return files_with_clients(tmp_path, exceptions or {}, package=PACKAGE)


def test_a_client_name_from_another_file_is_found(tmp_path: Path) -> None:
    """A client class brought in from another file of the package is found."""
    files = {**_PACKAGE_FILES, "b.py": "from .a import AsyncClient\nc = AsyncClient()\n"}
    assert _package_findings(tmp_path, files) == {"b.py": [2]}


def test_a_client_name_from_the_package_full_path_is_found(tmp_path: Path) -> None:
    """The package's full path in an import means the same file."""
    files = {
        **_PACKAGE_FILES,
        "b.py": f"from {PACKAGE}.a import AsyncClient\nAsyncClient()\n",
    }
    assert _package_findings(tmp_path, files) == {"b.py": [2]}


def test_httpx_through_another_file_of_the_package_is_found(tmp_path: Path) -> None:
    """``a.httpx.AsyncClient()`` after ``from . import a`` is found."""
    files = {
        "__init__.py": "",
        "a.py": "import httpx\n",
        "b.py": "from . import a\nc = a.httpx.AsyncClient()\n",
    }
    assert _package_findings(tmp_path, files) == {"b.py": [2]}


def test_a_second_name_for_httpx_is_found() -> None:
    """A plain name set from ``httpx`` means ``httpx``."""
    assert clients_found("import httpx\nh = httpx\nh.AsyncClient()\n") == [3]


def test_getattr_on_httpx_is_found() -> None:
    """``getattr`` on ``httpx`` with a client name, or a name that is not fixed, is found."""
    assert clients_found('import httpx\ngetattr(httpx, "AsyncClient")()\n') == [2]
    assert clients_found('import httpx\ngetattr(httpx, "Client")()\n') == [2]
    assert clients_found("import httpx\ngetattr(httpx, name)()\n") == [2]
    assert clients_found('import httpx\ngetattr(httpx, "HTTPError")\n') == []


def test_a_request_function_under_a_module_of_httpx_is_found() -> None:
    """A request function counts at any depth under ``httpx``."""
    assert clients_found('import httpx\nhttpx._api.get("https://x")\n') == [2]


def test_a_transport_under_a_second_name_in_a_listed_file_is_found(tmp_path: Path) -> None:
    """A listed file still reports a transport that retries, under a second name."""
    files = {
        "fetch.py": (
            "import httpx\nmake_transport = httpx.HTTPTransport\nmake_transport(retries=2)\n"
        ),
    }
    listed = {"fetch.py": "fetch() calls the check right before asyncio.to_thread"}
    assert _package_findings(tmp_path, files, listed) == {"fetch.py": [3]}


def test_a_star_import_from_a_module_of_httpx_is_found() -> None:
    """``from httpx._client import *`` is found."""
    assert clients_found("from httpx._client import *\nAsyncClient()\n") == [1]


def test_a_request_function_from_a_module_of_httpx_is_found() -> None:
    """``from httpx._api import get`` then ``get(...)`` is found."""
    assert clients_found('from httpx._api import get\nget("https://x")\n') == [2]


def test_the_httpx_module_from_another_file_is_found(tmp_path: Path) -> None:
    """The name ``httpx`` brought in from another file of the package means ``httpx``."""
    for line in ("from .a import httpx\n", f"from {PACKAGE}.a import httpx\n"):
        files = {
            "__init__.py": "",
            "a.py": "import httpx\n",
            "b.py": line + "c = httpx.AsyncClient()\n",
        }
        assert _package_findings(tmp_path, files) == {"b.py": [2]}, line


def test_import_module_of_httpx_is_found() -> None:
    """``importlib.import_module("httpx")`` means ``httpx``; a name that is not fixed is found."""
    source = 'import importlib\nimportlib.import_module("httpx").AsyncClient()\n'
    assert clients_found(source) == [2]
    assert clients_found("import importlib\nimportlib.import_module(name)\n") == [2]


def test_dunder_import_of_httpx_is_found() -> None:
    """``__import__("httpx")`` means ``httpx``; a name that is not fixed is found."""
    assert clients_found('__import__("httpx").AsyncClient()\n') == [1]
    assert clients_found("__import__(name)\n") == [1]


def test_the_kit_function_by_name_passes() -> None:
    """``build_http_client`` imported by name passes."""
    source = (
        "from meho_connector_kit import build_http_client\n"
        "client = build_http_client(base_url='https://t', follow_redirects=False)\n"
    )
    assert clients_found(source) == []


def test_a_type_hint_alone_passes() -> None:
    """A client class in a type hint, with no call, passes."""
    assert clients_found("import httpx\ndef f(c: httpx.AsyncClient) -> None: ...\n") == []


def test_a_package_class_with_a_client_name_passes(tmp_path: Path) -> None:
    """The package's own class named ``AsyncClient`` is not an ``httpx`` client."""
    files = {
        "__init__.py": "",
        "a.py": "class AsyncClient: ...\n",
        "b.py": "from .a import AsyncClient\nAsyncClient()\n",
    }
    assert _package_findings(tmp_path, files) == {}


def test_names_that_two_files_set_from_each_other_end_the_lookup(tmp_path: Path) -> None:
    """Two files that set a name from each other end the lookup, with no finding."""
    files = {
        "__init__.py": "from .client import config\n",
        "client.py": "from . import config\nconfig = config.defaults\n",
    }
    assert _package_findings(tmp_path, files) == {}


def test_a_client_in_files_that_set_names_from_each_other_is_found(tmp_path: Path) -> None:
    """A client in a file that sets a name from another file is still found."""
    files = {
        "__init__.py": "from .client import config\n",
        "client.py": (
            "from . import config\nconfig = config.defaults\nimport httpx\nhttpx.AsyncClient()\n"
        ),
    }
    assert _package_findings(tmp_path, files) == {"client.py": [4]}


def test_import_module_with_the_name_keyword_is_found() -> None:
    """``importlib.import_module(name="httpx")`` means ``httpx``."""
    source = 'import importlib\nimportlib.import_module(name="httpx").AsyncClient()\n'
    assert clients_found(source) == [2]


def test_dunder_import_with_the_name_keyword_is_found() -> None:
    """``__import__(name="httpx")`` means ``httpx``."""
    assert clients_found('__import__(name="httpx").AsyncClient()\n') == [1]


def test_import_module_with_a_name_keyword_that_is_not_fixed_is_found() -> None:
    """``importlib.import_module(name=mod)`` is found."""
    assert clients_found("import importlib\nimportlib.import_module(name=mod)\n") == [2]


def test_import_module_with_a_spread_is_found() -> None:
    """``importlib.import_module(**options)`` is found."""
    assert clients_found("import importlib\nimportlib.import_module(**options)\n") == [2]


def test_dunder_import_with_a_spread_is_found() -> None:
    """``__import__(**options)`` is found."""
    assert clients_found("__import__(**options)\n") == [1]


def test_import_module_of_another_module_by_keyword_passes() -> None:
    """``importlib.import_module(name="json")`` passes."""
    assert clients_found('import importlib\nimportlib.import_module(name="json")\n') == []


def test_a_long_chain_of_star_imports_is_followed(tmp_path: Path) -> None:
    """A client name that comes through many star imports of package files is found."""
    files = {"__init__.py": "", "a01.py": "from .a02 import *\nAsyncClient()\n"}
    for number in range(2, 12):
        files[f"a{number:02d}.py"] = f"from .a{number + 1:02d} import *\n"
    files["a12.py"] = "from httpx import AsyncClient\n"
    assert _package_findings(tmp_path, files) == {"a01.py": [2]}


def test_a_write_to_event_hooks_is_found() -> None:
    """Each write to a client's ``event_hooks`` that can drop the check is found."""
    cases = {
        "only a response hook": 'c.event_hooks = {"response": [log]}\n',
        "hooks by name": "c.event_hooks = hooks\n",
        "empty request list": 'c.event_hooks = {"request": []}\n',
        "check outside a list": 'c.event_hooks = {"request": kit.check_before_send}\n',
        "spread after the check": 'c.event_hooks = {"request": [kit.check_before_send], **d}\n',
        "second request key": (
            'c.event_hooks = {"request": [kit.check_before_send], "request": []}\n'
        ),
        "dict with a spread": "c.event_hooks = dict(request=[kit.check_before_send], **d)\n",
        "dict from a value": "c.event_hooks = dict(d)\n",
        "two targets": 'c.event_hooks = other = {"request": [kit.check_before_send]}\n',
        "annotated": "c.event_hooks: dict = {}\n",
        "item": 'c.event_hooks["request"] = []\n',
        "item of a list": 'c.event_hooks["request"][0] = log\n',
        "slice of a list": 'c.event_hooks["request"][:] = []\n',
        "augmented": 'c.event_hooks |= {"request": []}\n',
        "del": "del c.event_hooks\n",
        "del item": 'del c.event_hooks["request"]\n',
        "update": 'c.event_hooks.update({"request": []})\n',
        "clear": "c.event_hooks.clear()\n",
        "pop": 'c.event_hooks.pop("request")\n',
        "popitem": "c.event_hooks.popitem()\n",
        "setdefault": 'c.event_hooks.setdefault("request", [])\n',
        "clear a list": 'c.event_hooks["request"].clear()\n',
        "remove from a list": 'c.event_hooks["request"].remove(kit.check_before_send)\n',
        "on a longer name": 'self.client.event_hooks = {"response": [log]}\n',
        "for loop": "for c.event_hooks in options: ...\n",
        "key from a name": 'c.event_hooks = {"request": [kit.check_before_send], k: []}\n',
        "key worked out": 'c.event_hooks = {"request": [kit.check_before_send], "re" + s: []}\n',
        "unpacking": "a, c.event_hooks = 1, {}\n",
        "unpacking a list": "[a, c.event_hooks] = 1, {}\n",
        "starred": "a, *c.event_hooks = 1, {}\n",
        "nested unpacking": "a, (b, c.event_hooks) = 1, (2, {})\n",
        "kept dict in unpacking": 'c.event_hooks, a = {"request": [kit.check_before_send]}, 1\n',
        "annotated item": 'c.event_hooks["request"]: list = []\n',
        "del in a tuple": "del (a, c.event_hooks)\n",
        "for unpacking": "for a, c.event_hooks in options: ...\n",
        "with unpacking": "with ctx() as (a, c.event_hooks): ...\n",
        "list comprehension": "[None for c.event_hooks in [{}]]\n",
        "set comprehension": "{a for a, c.event_hooks in options}\n",
        "generator": "any(1 for c.event_hooks in options)\n",
        "sub-attribute": 'c.event_hooks.x = {"request": [kit.check_before_send]}\n',
    }
    for case, line in cases.items():
        source = _IMPORTS + line
        assert clients_found(source) == [source.count("\n")], case


def test_a_write_that_keeps_the_check_passes() -> None:
    """A dict literal or ``dict(...)`` whose one ``"request"`` key names the check passes."""
    cases = [
        'c.event_hooks = {"request": [kit.check_before_send], "response": [log]}\n',
        'c.event_hooks = {"request": (kit.check_before_send,)}\n',
        'c.event_hooks = {"request": [log, kit.check_before_send]}\n',
        "c.event_hooks = dict(request=[kit.check_before_send], response=[log])\n",
        'self.client.event_hooks = {"request": [kit.check_before_send]}\n',
        'hooks = c.event_hooks\nfirst = c.event_hooks["request"][0]\n',
        'c.event_hooks["response"].append(log)\n',
    ]
    for line in cases:
        assert clients_found(_IMPORTS + line) == [], line
    by_name = (
        "from meho_connector_kit import check_before_send as check\n"
        'c.event_hooks = {"request": [check]}\n'
    )
    assert clients_found(by_name) == []


def test_a_check_of_another_module_does_not_keep_the_hook() -> None:
    """Only the kit's ``check_before_send`` counts, not a name that looks the same."""
    source = (
        "from mylib import check_before_send\nc.event_hooks = {'request': [check_before_send]}\n"
    )
    assert clients_found(source) == [2]


def test_a_listed_file_still_reports_a_write_to_event_hooks(tmp_path: Path) -> None:
    """``EXCEPTIONS`` leaves out only ``httpx.Client``, not a write to ``event_hooks``."""
    files = {
        "fetch.py": (
            "import httpx\nsync_client = httpx.Client()\n"
            'sync_client.event_hooks = {"response": []}\n'
        ),
    }
    listed = {"fetch.py": "fetch() calls the check right before asyncio.to_thread"}
    assert _package_findings(tmp_path, files, listed) == {"fetch.py": [3]}
