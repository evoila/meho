# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pick the unit tests that a pull request can break, with a test map (#5642).

The test map says which tests run each source file. The nightly CI run
makes it from its coverage data. A pull request that would run the full
unit suite then runs only the tests the map picks, in one job, plus the
fixed contract set of the one-connector run
(``CONTRACT_TESTS`` in ``tests/_unit_connector_select.py``).

The merge queue and pushes to ``main`` always run the full suite, so a
test this tool leaves out still runs before the change lands on ``main``.

Two commands:

``build`` (the nightly ``python-coverage-combine`` job)
    Reads the combined coverage data, made with ``dynamic_context =
    test_function`` (each line carries the names of the test functions
    that ran it), and the pytest junit files of the same run, one per
    coverage shard. Writes the map as JSON. Needs ``coverage``. Makes no
    map when a shard did not finish (its junit file reports a crashed
    worker) or did not save its coverage (none of its tests is in the
    data): a map from partial data would pick too few tests. With
    ``--reads`` it also reads what ``tests/_test_map_reads.py`` recorded:
    which other files (templates, data files, files outside ``backend/``)
    each test read. When a worker of a shard wrote no such record, the map
    has no record of these files, and they mean the full suite as before.

``pick`` (the ``changes`` job)
    Reads the changed files of a pull request (one path per line, relative
    to the repository root) on stdin. Prints one line that says what runs
    and why. When the map can pick, it writes the picked tests (test files
    and pytest test ids, relative to ``backend/``) to ``--out``; when the
    full suite must run, it writes nothing. ``--shards-out`` gets the
    number of jobs the picked tests need. When the map is older than
    :data:`STALE_DAYS` days, it writes a warning to ``--warning-out``: the
    nightly run did not make a new map. Needs only the Python standard
    library, because the ``changes`` job does not install the project.

The rules of ``pick``. Any doubt means the full suite:

* no changed files, no map, a map older than :data:`MAX_AGE_DAYS` days,
  a map of another format, or any error;
* a changed docs file (``docs/`` or ``*.md``) or timing file
  (:data:`TIMING_FILES`) picks nothing;
* a changed test file (``test_*.py``) picks its own tests; one under
  ``tests/integration/`` or ``tests/migrations/`` picks nothing, because
  other jobs run those;
* a changed source file (``backend/src/**.py``) picks the tests that ran
  it. When no test ran it (its code runs only on import, like most
  ``*_schemas.py`` files), import analysis picks every test file that
  imports it, directly or through other modules, and the tests that the
  map links to those other modules. When a unit ``conftest.py`` imports
  the file itself, the full suite runs. A new source file (the map is
  older than the file) is treated the same way, but only when some file
  imports it: a new file that nothing imports may be loaded by name at run
  time, so it means the full suite. Import analysis does not follow
  ``conftest.py`` files any further: the main ``conftest.py`` imports the
  app, so almost every file would pick the full suite;
* a changed file that is not Python (a template, a data file, a snapshot,
  the Dockerfile, a file outside ``backend/``) picks the tests that read
  it in the nightly run (the record of ``tests/_test_map_reads.py``):
  the tests that looked it up as a Jinja template, the test files whose
  own code read it, the tests that started a program on it or on a
  folder above it, the tests that listed its folder or a folder above
  it (also the tests that listed the repository root), and every test
  that started a program (:data:`PROGRAMS`: what a program reads by itself
  is not known; a fixture shared by many tests counts for all of them). A
  file with no record means the full suite, and so does a file that other
  code read (a ``conftest.py``, a helper, the source, at import), or whose
  folder or a folder above it other code listed or started a program on,
  and every such file when a shared fixture started a program and the
  tests that use it are not known. A file under a folder of
  :data:`NO_PROGRAM_FOLDERS` with no record picks only the tests that
  listed its folder or a folder above it, and means the full suite when
  there is no record of those folders either: no unit test starts a
  program there, so the record sees every read;
* a changed test helper (a Python file under ``backend/tests/`` that is no
  test, no ``conftest.py`` and no ``__init__.py``) picks every test file
  that imports it, also through other helpers. The full suite runs when no
  test file imports it (it may be loaded by name), or when a unit
  ``conftest.py`` uses it, also through other helpers;
* every other changed file means the full suite: a migration, a
  ``conftest.py`` or ``__init__.py`` under ``backend/tests/``,
  a Python file outside ``backend/src/``, a file of the Python
  setup (:data:`SETUP_FILES`), a workflow (``.github/workflows/``), and a
  source file the map does not know that is also gone from the tree (a
  deleted new file);
* the picked tests run in one job per :data:`ITEMS_PER_SHARD` tests. More
  than :data:`MAX_SHARDS` jobs would be no faster than the full suite, so
  ``ITEMS_PER_SHARD * MAX_SHARDS`` or more picked tests means the full
  suite. The map says how many test items each test runs.
  A test file the pull request changed, or that the map does not know,
  is counted from its source instead (the larger of that count and the
  map's count): its test functions, times the cases of each
  ``parametrize`` list that is written out or named at module level
  (also one in ``pytestmark``), times the ``params`` of every fixture
  with ``params`` in the file and in the ``conftest.py`` files above it,
  as if every test used every such fixture. An empty list counts as one
  item, as pytest collects one skipped test for it. When that count is
  uncertain, the file counts as twice the map's count, and the full suite
  runs when the map does not know the file: a parametrize or params list
  built by code, a ``pytestmark`` that is not one plain assignment at
  module level, ``pytest_generate_tests``, a ``conftest.py`` that names
  ``pytest_plugins``, a test class with a base from another file, or a
  bare decorator name from another file (it may hold a parametrize mark).

A test id from the map can be out of date: the map may be days old, and
the pull request may rename a test. A test file the map names can have
moved to another folder: when its old path is gone and exactly one unit
test file under ``tests/`` has the same name, its test ids use the new
path (test file names are unique, ``tests/test_unit_test_map.py`` checks
that). Otherwise a test id whose file is gone is dropped. A test id that
the file no longer defines picks the whole file instead, so pytest never
gets an id it cannot find.

This is CI tooling, not a test (the leading underscore keeps pytest from
collecting it). Its tests are in ``tests/test_unit_test_map.py``.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import re
import sys
import zipfile
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

if __package__:
    from . import _unit_connector_select as connector_select
else:  # Run as a script: python3 backend/tests/_unit_test_map.py
    import _unit_connector_select as connector_select

MAP_FORMAT = 1
MAP_FILE = "unit-test-map.json"
MAX_AGE_DAYS = 7
# The nightly run makes a new map every night, so a map this old means it failed.
STALE_DAYS = 2
# The picked tests run in one job per 2,000 tests, in 6 jobs at most.
ITEMS_PER_SHARD = 2000
MAX_SHARDS = 6

# Test folders that other jobs run, never the unit shards.
OTHER_SUITES = ("tests/integration/", "tests/migrations/")

_DOCS = re.compile(r"(^docs/|\.md$)")

# The measured test times of the shards. Only the shard split reads them, and a
# wrong time moves a test to another shard; it breaks no test.
TIMING_FILES = frozenset(
    {"backend/tests/_unit_shard_durations.json", "backend/tests/_integration_shard_durations.json"}
)

# Files that set up the Python environment or the test run: every test can change.
SETUP_FILES = frozenset({"pyproject.toml", "uv.lock", ".python-version", "alembic.ini"})

# Top-level folders where no unit test starts a program (guarded by
# test_unit_test_map.py::test_no_unit_test_starts_a_program_in_cli). The test
# process opens every file there that a test reads, so the record sees it.
NO_PROGRAM_FOLDERS = ("cli/",)

# The key of the record that holds who started a program (tests/_test_map_reads.py).
PROGRAMS = "<programs>"


# --- build -------------------------------------------------------------------


# pytest-xdist reports a test whose worker died with this text (dsession.py).
_CRASHED = "crashed while running"


# The junit property that names the xdist worker of a test (tests/conftest.py).
WORKER_PROPERTY = "xdist_worker"


@dataclass
class Shard:
    """What the pytest junit file of one coverage shard says."""

    name: str
    test_ids: list[str]
    crashed: list[str]  # Test ids whose xdist worker died while running them.
    # xdist worker -> the test ids it ran. "" holds tests that name no worker.
    workers: dict[str, list[str]] = field(default_factory=dict)


def read_junit(path: Path, backend_root: Path) -> Shard:
    """Return the pytest test ids of every test case in a junit file.

    A test case carries ``classname`` (the dotted file path plus the class
    names) and ``name`` (the function name with its parameters). The path
    is the longest dotted prefix of ``classname`` that is a ``.py`` file
    under ``backend_root``. The property ``xdist_worker`` of a test case
    names the worker that ran it.
    """
    from defusedxml.ElementTree import parse

    shard = Shard(path.name, [], [])
    for case in parse(path).getroot().iter("testcase"):
        dotted = case.get("classname", "").split(".")
        name = case.get("name", "")
        worker = next(
            (
                prop.get("value", "")
                for prop in case.iter("property")
                if prop.get("name") == WORKER_PROPERTY
            ),
            "",
        )
        for cut in range(len(dotted), 0, -1):
            file = "/".join(dotted[:cut]) + ".py"
            if (backend_root / file).is_file():
                test_id = "::".join([file, *dotted[cut:], name])
                shard.test_ids.append(test_id)
                shard.workers.setdefault(worker, []).append(test_id)
                reports = (child.get("message", "") + (child.text or "") for child in case)
                if any(_CRASHED in report for report in reports):
                    shard.crashed.append(test_id)
                break
    return shard


def _check_shard(shard: Shard, recorded: set[str]) -> None:
    """Refuse a shard that did not finish or whose coverage data is missing.

    xdist reports a crashed worker as a failed test, and the tests after
    it never run. Each xdist worker writes its own coverage data file, at
    the end of its session, so a crashed or killed worker leaves junit
    entries but no data. So every worker of the shard must have at least
    one of its tests in the coverage data. A test that names no worker
    makes that check impossible, so it refuses the shard too.
    """
    if shard.crashed:
        raise ValueError(
            f"{shard.name}: a worker crashed while running {shard.crashed[0]},"
            " so the shard did not finish"
        )
    if not shard.workers:
        raise ValueError(f"{shard.name}: the junit file has no tests")
    if "" in shard.workers:
        raise ValueError(
            f"{shard.name}: test {shard.workers[''][0]} names no xdist worker,"
            " so the check cannot see whether every worker saved its coverage"
        )
    for worker, test_ids in sorted(shard.workers.items()):
        names = {context_name(function_id(test_id)) for test_id in test_ids}
        if not names & recorded:
            raise ValueError(
                f"{shard.name}: none of the {len(names)} tests of worker {worker}"
                " is in the coverage data, so that worker did not save its coverage"
            )


def function_id(test_id: str) -> str:
    """Drop the parameters: ``tests/a.py::C::t[x]`` -> ``tests/a.py::C::t``."""
    return test_id.split("[", 1)[0]


def context_name(function: str) -> str:
    """Return the name coverage's ``test_function`` context gives a test.

    ``tests/a/test_b.py::C::t`` -> ``tests.a.test_b.C.t``.
    """
    path, _, rest = function.partition("::")
    return path.removesuffix(".py").replace("/", ".") + "." + rest.replace("::", ".")


def coverage_contexts(data_file: str) -> dict[str, set[str]]:
    """Read the coverage data: repo path of a source file -> test functions that ran it."""
    from coverage import CoverageData

    data = CoverageData(data_file)
    data.read()
    result: dict[str, set[str]] = {}
    for measured in data.measured_files():
        names: set[str] = set()
        for contexts in data.contexts_by_lineno(measured).values():
            names.update(name for name in contexts if name)
        result["backend/" + measured] = names
    return result


def build_map(
    contexts: dict[str, set[str]],
    shards: Iterable[Shard],
    commit: str,
    made_at: datetime,
    reads: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the map: every measured source file -> the tests that ran it.

    Tests are pytest test ids of functions (without parameters), with the
    number of test items each one runs. Tests under ``tests/integration/``
    and ``tests/migrations/`` are left out. A source file that no test ran
    is in the map with an empty list, so ``pick`` can tell it from a file
    the map does not know. Raises ``ValueError`` when a shard did not
    finish or did not save its coverage (:func:`_check_shard`).

    ``reads`` are the records of ``tests/_test_map_reads.py``. When every
    worker of every shard wrote one, the map gets ``reads``
    (:func:`reads_record`); else it gets ``reads_missing``, the reason.
    """
    shards = list(shards)
    recorded = set[str]().union(*contexts.values())
    items: list[str] = []
    for shard in shards:
        _check_shard(shard, recorded)
        items += [test_id for test_id in shard.test_ids if not test_id.startswith(OTHER_SUITES)]
    counts: dict[str, int] = defaultdict(int)
    for test_id in items:
        counts[function_id(test_id)] += 1
    tests = sorted(counts)
    index = {context_name(function): number for number, function in enumerate(tests)}
    files = {
        path: sorted(index[name] for name in names if name in index)
        for path, names in sorted(contexts.items())
    }
    result: dict[str, Any] = {
        "format": MAP_FORMAT,
        "commit": commit,
        "made_at": made_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_tests": len(items),
        "tests": [[function, counts[function]] for function in tests],
        "files": files,
    }
    if reads is not None:
        numbers = {function: number for number, function in enumerate(tests)}
        try:
            result["reads"] = reads_record(shards, reads, numbers)
        except ValueError as reason:
            result["reads_missing"] = str(reason)
    return result


def read_reads(folder: Path) -> list[dict[str, Any]]:
    """Read every record that ``tests/_test_map_reads.py`` wrote into ``folder``.

    A record that is broken or cut off becomes ``{"broken": <file name>}``:
    :func:`reads_record` then keeps no record of read files, and the map of
    the Python files is still made.
    """
    records: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        if not _is_record(record):
            record = {"broken": path.name}
        records.append(record)
    return records


def _is_record(record: Any) -> bool:
    """Tell whether ``record`` has ``reads``: each value a list of strings."""
    if not isinstance(record, dict) or not isinstance(record.get("reads"), dict):
        return False
    return all(
        isinstance(readers, list) and all(isinstance(reader, str) for reader in readers)
        for readers in record["reads"].values()
    )


def reads_record(
    shards: list[Shard], reads: list[dict[str, Any]], numbers: dict[str, int]
) -> dict[str, list[int | str]]:
    """Return the record of the files that are not Python: repo path -> who read it.

    Each entry is a list: the numbers of the tests that read the file, then
    the test files that read it while pytest collected them, then ``""``
    when other code read it outside a test. A key that ends in ``/`` is a
    folder whose list of files a test read; one that ends in ``/**`` is a
    folder a program a test started could read. Tests that the map does
    not hold (``tests/integration/``, ``tests/migrations/``) are left out.
    Raises ``ValueError`` when a record is broken or a worker of a shard
    wrote none: then the reads of its tests are not known.
    """
    for record in reads:
        if not _is_record(record):
            raise ValueError(f"the record {record.get('broken', '')} is broken or cut off")
    have = {(str(record.get("junit", "")), str(record.get("worker", ""))) for record in reads}
    for shard in shards:
        for worker in sorted(shard.workers):
            if (shard.name, worker) not in have:
                raise ValueError(
                    f"{shard.name}: worker {worker} wrote no record of the files its tests read"
                )
    owners: dict[str, set[str]] = defaultdict(set)
    for record in reads:
        for path, readers in record["reads"].items():
            owners[str(path)].update(str(reader) for reader in readers)
    result: dict[str, list[int | str]] = {}
    for path, readers in sorted(owners.items()):
        tests = sorted({numbers[r] for r in readers if r in numbers})
        files = sorted(r for r in readers if r and "::" not in r and not r.startswith(OTHER_SUITES))
        entry: list[int | str] = [*tests, *files]
        if "" in readers:
            entry.append("")
        result[path] = entry
    return result


# --- pick --------------------------------------------------------------------


class FullSuiteError(Exception):
    """The full suite must run; the message says why."""


@dataclass
class TestMap:
    commit: str
    made_at: datetime
    total_tests: int
    tests: list[tuple[str, int]]
    files: dict[str, list[int]]
    # Files that are not Python -> who read them (see reads_record). None: no record.
    reads: dict[str, list[int | str]] | None = None

    @classmethod
    def load(cls, path: Path, now: datetime) -> TestMap:
        if not path.is_file():
            raise FullSuiteError("no test map")
        if zipfile.is_zipfile(path):
            # The artifact as GitHub sends it: a zip with the one JSON file.
            with zipfile.ZipFile(path) as archive:
                raw = json.loads(archive.read(MAP_FILE))
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("format") != MAP_FORMAT:
            raise FullSuiteError(f"the test map has format {raw.get('format')!r}, not {MAP_FORMAT}")
        made_at = datetime.strptime(raw["made_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if now - made_at > timedelta(days=MAX_AGE_DAYS):
            raise FullSuiteError(
                f"the test map is older than {MAX_AGE_DAYS} days (made {made_at:%Y-%m-%d})"
            )
        return cls(
            commit=str(raw["commit"]),
            made_at=made_at,
            total_tests=int(raw["total_tests"]),
            tests=[(str(test), int(count)) for test, count in raw["tests"]],
            files={str(path): [int(i) for i in ids] for path, ids in raw["files"].items()},
            reads=(
                {
                    str(path): [r if isinstance(r, str) else int(r) for r in readers]
                    for path, readers in raw["reads"].items()
                }
                if isinstance(raw.get("reads"), dict)
                else None
            ),
        )


def _is_test_file(rel: PurePosixPath) -> bool:
    return rel.name.startswith("test_") and rel.suffix == ".py"


class ImportGraph:
    """Which Python files of ``backend/src`` and ``backend/tests`` import which.

    Files are repo paths. Importing ``a.b.c`` runs ``a/__init__.py`` and
    ``a/b/__init__.py`` too, so the files of every dotted prefix count.
    The ``conftest.py`` files of the unit tests are kept apart
    (:attr:`conftests`): the graph does not follow them. The test files of
    ``tests/integration/`` and ``tests/migrations/`` are left out. The
    ``conftest.py`` and helper files there count as helpers, because a unit
    ``conftest.py`` can import them (``tests/acceptance/conftest.py`` does).
    ``deleted`` names files (repo paths) that the pull request removed:
    files that still import them are found too.
    """

    def __init__(self, repo_root: Path, deleted: Iterable[str] = ()) -> None:
        backend = repo_root / "backend"
        modules: dict[str, str] = {}
        sources: dict[str, tuple[str, str]] = {}
        for repo_path in deleted:
            root = "backend/src" if repo_path.startswith("backend/src/") else "backend"
            modules[_module_name(PurePosixPath(repo_path).relative_to(root))] = repo_path
        # (folder the dotted names start in, folder to scan)
        for base, folder in ((backend / "src", backend / "src"), (backend, backend / "tests")):
            for path in sorted(folder.rglob("*.py")):
                rel = PurePosixPath(path.relative_to(base).as_posix())
                if str(rel).startswith(OTHER_SUITES) and _is_test_file(rel):
                    continue
                repo_path = path.relative_to(repo_root).as_posix()
                modules[_module_name(rel)] = repo_path
                text = path.read_text(encoding="utf-8")
                sources[repo_path] = (text, ".".join(rel.with_suffix("").parts))
        self.files = frozenset(sources)
        self.conftests = frozenset(
            p
            for p in sources
            if p.endswith("/conftest.py")
            and not p.removeprefix("backend/").startswith(OTHER_SUITES)
        )
        self.deps: dict[str, frozenset[str]] = {}
        for repo_path, (text, module) in sources.items():
            used = connector_select.imported_names(text, module)
            if used is None:
                # Python cannot parse it: count it as importing everything.
                self.deps[repo_path] = self.files
                continue
            self.deps[repo_path] = frozenset(
                modules[prefix]
                for name in used
                for prefix in _prefixes(name)
                if prefix in modules and modules[prefix] != repo_path
            )
        self._users: dict[str, set[str]] = defaultdict(set)
        for repo_path, deps in self.deps.items():
            if repo_path not in self.conftests:
                for dep in deps:
                    self._users[dep].add(repo_path)

    def importers(self, changed: str) -> set[str]:
        """Return ``changed`` and every file that imports it, directly or not.

        The ``conftest.py`` files of the unit tests are not followed.
        """
        seen = {changed}
        todo = [changed]
        while todo:
            for user in self._users.get(todo.pop(), ()):
                if user not in seen:
                    seen.add(user)
                    todo.append(user)
        return seen


def _module_name(rel: PurePosixPath) -> str:
    """``a/b/c.py`` -> ``a.b.c``; ``a/b/__init__.py`` -> ``a.b``."""
    parts = rel.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _prefixes(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:end]) for end in range(1, len(parts) + 1)]


def _defines(tree: ast.Module, names: list[str]) -> bool:
    """Tell whether the module defines the test ``names`` (``[class..., function]``)."""
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    scope: ast.Module | ast.ClassDef = tree
    for class_name in names[:-1]:
        found = [n for n in scope.body if isinstance(n, ast.ClassDef) and n.name == class_name]
        if not found:
            return False
        scope = found[0]
    todo = [scope]
    seen: set[str] = set()
    while todo:
        current = todo.pop()
        for node in current.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == names[-1]:
                return True
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == names[-1] for target in node.targets
            ):
                return True
        if isinstance(current, ast.ClassDef):
            # A test inherited from a class in the same file.
            for base in current.bases:
                if isinstance(base, ast.Name) and base.id in classes and base.id not in seen:
                    seen.add(base.id)
                    todo.append(classes[base.id])
    return False


def _is_test_function(node: ast.AST) -> TypeGuard[ast.FunctionDef | ast.AsyncFunctionDef]:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
        "test"
    )


def _is_mark(node: ast.AST, name: str) -> TypeGuard[ast.Call]:
    """Tell whether ``node`` is ``pytest.mark.<name>(...)`` or ``<name>(...)``."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Attribute) and func.attr == name) or (
        isinstance(func, ast.Name) and func.id == name
    )


def _constants(tree: ast.Module) -> dict[str, ast.expr]:
    """Module-level names bound once by a plain assignment, and never changed after."""
    bound: dict[str, int] = defaultdict(int)
    touched: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for name in (n for target in targets for n in ast.walk(target)):
                if isinstance(name, ast.Name):
                    bound[name.id] += 1
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            touched.add(node.value.id)  # ``NAME.append(...)`` and the like.
    return {
        node.targets[0].id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and bound[node.targets[0].id] == 1
        and node.targets[0].id not in touched
    }


def _cases(decorators: list[ast.expr], constants: dict[str, ast.expr]) -> int:
    """Return how many items the ``parametrize`` decorators make of one test.

    A decorator can be a module-level name that holds a parametrize mark
    (``_CASES = pytest.mark.parametrize(...)``, then ``@_CASES``). A bare
    name the module does not bind may be such a mark from another file,
    so it makes the count uncertain.
    """
    count = 1
    for decorator in decorators:
        if isinstance(decorator, ast.Name):
            if decorator.id not in constants:
                raise ValueError(f"the decorator {decorator.id} comes from another file")
            decorator = constants[decorator.id]
        if _is_mark(decorator, "parametrize"):
            count *= _parametrize_cases(decorator, constants)
        elif not isinstance(decorator, (ast.Call, ast.Attribute)) or any(
            _is_mark(node, "parametrize") for node in ast.walk(decorator)
        ):
            raise ValueError("a decorator that may hold a parametrize mark")
    return count


def _parametrize_cases(mark: ast.Call, constants: dict[str, ast.expr]) -> int:
    """Return the number of items in the list of one ``parametrize`` mark."""
    keywords = {keyword.arg: keyword.value for keyword in mark.keywords}
    values = mark.args[1] if len(mark.args) > 1 else keywords.get("argvalues")
    return _items(values, constants, "a parametrize list")


def _items(values: ast.expr | None, constants: dict[str, ast.expr], what: str) -> int:
    """Return how many items a list or tuple written out, or named at module level, makes.

    An empty list makes one item, not none: pytest collects one skipped
    test for it. So the count of a file never falls to zero because of a
    fixture or mark that no test uses.
    """
    if isinstance(values, ast.Name):
        values = constants.get(values.id)
    if not isinstance(values, (ast.List, ast.Tuple)) or any(
        isinstance(item, ast.Starred) for item in values.elts
    ):
        raise ValueError(f"{what} that is not written out")
    return max(len(values.elts), 1)


def _pytestmark_cases(tree: ast.Module, constants: dict[str, ast.expr]) -> int:
    """Return how many items a ``parametrize`` mark in ``pytestmark`` makes of each test.

    ``pytestmark`` holds one mark or a list of marks, and applies to every
    test of the module. A mark can be a module-level name, like a
    decorator.
    """
    if not any(isinstance(node, ast.Name) and node.id == "pytestmark" for node in ast.walk(tree)):
        return 1
    marks = constants.get("pytestmark")
    if marks is None:
        raise ValueError("pytestmark is not one plain assignment at module level")
    return _cases(marks.elts if isinstance(marks, (ast.List, ast.Tuple)) else [marks], constants)


def _fixture_factor(tree: ast.Module, constants: dict[str, ast.expr]) -> int:
    """Return what the fixtures with ``params`` of a file multiply the tests by, at most.

    A fixture with ``params`` runs each test that uses it once per item.
    Which tests use it is not known here (a fixture can be ``autouse``, or
    used through another fixture), so every test counts as if it used
    every such fixture.
    """
    factor = 1
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == "pytest_generate_tests":
            raise ValueError("pytest_generate_tests")
        for decorator in node.decorator_list:
            if _is_mark(decorator, "fixture"):
                for keyword in decorator.keywords:
                    if keyword.arg == "params":
                        factor *= _items(keyword.value, constants, "a fixture params list")
    return factor


def _conftest_factor(backend: Path, test_file: str, cache: dict[Path, int]) -> int:
    """Return what the ``conftest.py`` files above ``test_file`` multiply its tests by.

    A fixture with ``params`` in a ``conftest.py`` applies to every test
    file below it. The count is uncertain when a ``conftest.py`` names
    ``pytest_plugins``: a plugin can hold such fixtures too.
    """
    factor = 1
    for parent in PurePosixPath(test_file).parents:
        conftest = backend / parent / "conftest.py"
        if conftest not in cache and conftest.is_file():
            tree = ast.parse(conftest.read_text(encoding="utf-8"))
            try:
                if any(
                    isinstance(node, ast.Name) and node.id == "pytest_plugins"
                    for node in ast.walk(tree)
                ):
                    raise ValueError("pytest_plugins")
                cache[conftest] = _fixture_factor(tree, _constants(tree))
            except ValueError as reason:
                raise ValueError(f"{reason} in {parent / 'conftest.py'}") from None
        factor *= cache.get(conftest, 1)
    return factor


def _class_count(
    cls: ast.ClassDef, classes: dict[str, ast.ClassDef], constants: dict[str, ast.expr]
) -> int:
    """Count the test items of a ``Test*`` class, with the tests of its bases in the file."""
    chain = [cls]
    for current in chain:  # Grows while the loop runs.
        for base in current.bases:
            if not (isinstance(base, ast.Name) and base.id in classes):
                raise ValueError(f"the test class {cls.name} has a base from another file")
            if classes[base.id] not in chain:
                chain.append(classes[base.id])
    # A parametrize mark on a class, or on a base, applies to every test of the class.
    factor = 1
    for current in chain:
        factor *= _cases(current.decorator_list, constants)
    methods: dict[str, list[ast.expr]] = {}
    count = 0
    for current in chain:  # The class comes first: its own definition wins.
        for node in current.body:
            if _is_test_function(node) and node.name not in methods:
                methods[node.name] = node.decorator_list
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                count += _class_count(node, classes, constants) * factor
    return count + sum(_cases(decorators, constants) for decorators in methods.values()) * factor


def _file_test_count(tree: ast.Module) -> int:
    """Count the test items pytest collects from a test file, without its conftests.

    Follows pytest's default names (``test*`` functions, ``Test*`` classes)
    and ``@pytest.mark.parametrize`` with a list or tuple written out, or
    named at module level, also in ``pytestmark``. A fixture with
    ``params`` in the file multiplies every test (:func:`_fixture_factor`).
    Raises ``ValueError`` when the count is uncertain: a parametrize or
    params list built by code, a ``pytestmark`` that is not one plain
    assignment at module level, ``pytest_generate_tests``, a test class
    with a base from another file, or a bare decorator name from another
    file.
    """
    constants = _constants(tree)
    factor = _fixture_factor(tree, constants) * _pytestmark_cases(tree, constants)
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    count = 0
    for node in tree.body:
        if _is_test_function(node):
            count += _cases(node.decorator_list, constants)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            count += _class_count(node, classes, constants)
    return count * factor


@dataclass
class Picked:
    """What ``pick`` decided. ``tests`` is empty when the full suite runs."""

    line: str
    tests: list[str]
    warning: str = ""
    shards: int = 0  # How many jobs the picked tests need.


def _kind(path: str) -> str:
    """Return how ``pick`` judges a changed file: ``test``, ``helper``, ``source`` or ``record``.

    Raises :class:`FullSuiteError` when the file means the full suite.
    """
    rel = PurePosixPath(path)
    if path.startswith("backend/alembic/"):
        raise FullSuiteError(f"a migration changed ({path})")
    if path.startswith("backend/") and rel.name in SETUP_FILES:
        raise FullSuiteError(f"the Python setup changed ({path})")
    if path.startswith(".github/workflows/"):
        raise FullSuiteError(f"a workflow changed ({path})")
    if path.startswith("backend/tests/") and _is_test_file(rel):
        return "test"
    if rel.suffix != ".py":
        return "record"
    if path.startswith("backend/tests/"):
        if rel.name in ("conftest.py", "__init__.py"):
            # pytest loads these by itself, for every test of the folder.
            raise FullSuiteError(f"a test helper changed ({path})")
        return "helper"
    if path.startswith("backend/src/"):
        return "source"
    raise FullSuiteError(f"the test map cannot judge {path}")


def _read_by(path: str, test_map: TestMap) -> tuple[set[int], set[str]]:
    """Return the tests and test files that read ``path``, a file that is not Python.

    The tests that started a program are always added: the files a program
    reads by itself are not known. Raises :class:`FullSuiteError` when the
    record does not know the file, or when other code read it, listed its
    folder or a folder above it, or started a program on one of them.
    """
    reads = test_map.reads
    if reads is None:
        raise FullSuiteError(f"the test map has no record of the files tests read ({path})")
    entry = reads.get(path)
    if entry is None and not path.startswith(NO_PROGRAM_FOLDERS):
        raise FullSuiteError(f"the test map has no record of {path}")
    if entry is not None and "" in entry:
        raise FullSuiteError(f"{path} is read outside a test")
    parts = path.split("/")[:-1]
    # Depth 0 is the repository root; the record stores its listing as "/".
    folders = {"/".join(parts[:depth]) + "/" for depth in range(len(parts) + 1)}
    readers = list(entry or ())
    folder_known = False
    for key, more in reads.items():
        if key in folders or (key.endswith("/**") and key[:-2] in folders):
            if "" in more:
                raise FullSuiteError(f"{key} is read outside a test ({path})")
            readers += more
            folder_known = True
    if entry is None and not folder_known:
        raise FullSuiteError(f"the test map has no record of {path} or a folder above it")
    programs = reads.get(PROGRAMS, [])
    if "" in programs:
        raise FullSuiteError(
            f"a shared fixture started a program for tests that are not known ({path})"
        )
    readers += programs
    numbers = {r for r in readers if isinstance(r, int)}
    files = {r for r in readers if isinstance(r, str) and r}
    return numbers, files


def _resolve(test_map: TestMap, numbers: set[int], files: set[str], backend: Path) -> list[str]:
    """Turn map tests and whole test files into the list pytest gets."""
    trees: dict[str, ast.Module | None] = {}

    def tree(file: str) -> ast.Module | None:
        if file not in trees:
            path = backend / file
            trees[file] = ast.parse(path.read_text(encoding="utf-8")) if path.is_file() else None
        return trees[file]

    ids: set[str] = set()
    for number in numbers:
        test_id = test_map.tests[number][0]
        file, *names = test_id.split("::")
        if file in files:
            continue
        module = tree(file)
        if module is None:
            continue  # The test file is gone, so are its tests.
        if _defines(module, names):
            ids.add(test_id)
        else:
            files.add(file)
    ids = {test_id for test_id in ids if test_id.split("::", 1)[0] not in files}
    return sorted(files) + sorted(ids)


def _count(test_map: TestMap, selected: list[str], changed: set[str], backend: Path) -> int:
    """Count the test items of the selection; conservative for ``changed`` test files.

    A test id, or a test file the pull request did not change, counts what
    the map says. A test file the pull request changed, or that the map
    does not know, is counted from its source (:func:`_file_test_count`,
    times what the ``conftest.py`` files above it multiply), and the
    larger of that and the map's count is used: the map cannot see the
    new tests. When the source does not give a certain count, the file
    counts as twice the map's count. A file the map does not know then
    means the full suite.
    """
    per_test = dict(test_map.tests)
    per_file: dict[str, int] = defaultdict(int)
    for test_id, count in test_map.tests:
        per_file[test_id.split("::", 1)[0]] += count
    conftests: dict[Path, int] = {}
    total = 0
    for entry in selected:
        if "::" in entry:
            total += per_test[entry]
        elif entry in per_file and entry not in changed:
            total += per_file[entry]
        else:
            tree = ast.parse((backend / entry).read_text(encoding="utf-8"))
            try:
                count = _file_test_count(tree) * _conftest_factor(backend, entry, conftests)
            except ValueError as reason:
                if entry not in per_file:
                    raise FullSuiteError(f"cannot count the tests of {entry} ({reason})") from None
                count = 2 * per_file[entry]
            total += max(per_file.get(entry, 0), count)
    return total


def pick(changed: Iterable[str], map_path: Path, repo_root: Path, now: datetime) -> Picked:
    """Decide what the unit test job runs for a pull request."""
    try:
        test_map = TestMap.load(map_path, now)
    except FullSuiteError as reason:
        return Picked(f"full suite: {reason}", [])
    try:
        picked = _pick(changed, test_map, repo_root)
    except FullSuiteError as reason:
        picked = Picked(f"full suite: {reason}", [])
    if now - test_map.made_at > timedelta(days=STALE_DAYS):
        picked.warning = (
            f"the test map is older than {STALE_DAYS} days (made {test_map.made_at:%Y-%m-%d}):"
            " the nightly run made no new map since then"
        )
    return picked


def unit_test_files(backend: Path) -> list[str]:
    """Return the unit test files (``test_*.py``), relative to ``backend``.

    Leaves out the folders of :data:`OTHER_SUITES`.
    """
    return sorted(
        rel
        for path in (backend / "tests").rglob("test_*.py")
        if not (rel := path.relative_to(backend).as_posix()).startswith(OTHER_SUITES)
    )


def follow_moved_tests(test_map: TestMap, backend: Path) -> TestMap:
    """Return ``test_map`` with the moved test files on their new path.

    This holds for the test ids and for the test files that the record of
    read files (``reads``) names. A test file the map names is moved when
    its old path is gone and exactly one unit test file has the same name.
    No such file, or more than one, keeps the old path: :func:`_resolve`
    and :func:`_pick` then drop it.
    """
    named = {test_id.split("::", 1)[0] for test_id, _ in test_map.tests}
    for readers in (test_map.reads or {}).values():
        named.update(r for r in readers if isinstance(r, str) and r and "::" not in r)
    gone = {
        file
        for file in named
        if not file.startswith(OTHER_SUITES) and not (backend / file).is_file()
    }
    if not gone:
        return test_map
    by_name: dict[str, list[str]] = defaultdict(list)
    for rel in unit_test_files(backend):
        by_name[PurePosixPath(rel).name].append(rel)
    moved = {
        file: by_name[name][0]
        for file in gone
        if len(by_name.get(name := PurePosixPath(file).name, [])) == 1
    }
    if not moved:
        return test_map
    tests = []
    for test_id, count in test_map.tests:
        file, sep, rest = test_id.partition("::")
        tests.append((f"{moved.get(file, file)}{sep}{rest}", count))
    reads = test_map.reads
    if reads is not None:
        reads = {
            path: [moved.get(r, r) if isinstance(r, str) else r for r in readers]
            for path, readers in reads.items()
        }
    return replace(test_map, tests=tests, reads=reads)


def _helper_users(graph: ImportGraph, helper: str) -> set[str]:
    """Return the test files that import ``helper``, also through other helpers.

    Raises :class:`FullSuiteError` when a ``conftest.py`` uses the helper
    (then every test can), or when no test file imports it (it may be loaded
    by name at run time, and no analysis can see that).
    """
    users = graph.importers(helper)
    for conftest in sorted(graph.conftests):
        if graph.deps[conftest] & users:
            raise FullSuiteError(f"a test helper of {conftest} changed ({helper})")
    tests = {user for user in users if _is_test_file(PurePosixPath(user))}
    if not tests:
        raise FullSuiteError(f"a test helper changed that no test file imports ({helper})")
    return {user.removeprefix("backend/") for user in tests}


def _pick(changed: Iterable[str], test_map: TestMap, repo_root: Path) -> Picked:
    backend = repo_root / "backend"
    test_map = follow_moved_tests(test_map, backend)
    numbers: set[int] = set()
    files: set[str] = set()
    changed_tests: set[str] = set()
    no_test: list[str] = []
    helpers: list[str] = []
    new_files: set[str] = set()
    paths = sorted({line.strip() for line in changed if line.strip()})
    if not paths:
        raise FullSuiteError("no changed files")
    for path in paths:
        if _DOCS.search(path) or path in TIMING_FILES:
            continue
        kind = _kind(path)
        inner = path.removeprefix("backend/")
        if kind == "record":
            read_numbers, read_files = _read_by(path, test_map)
            numbers.update(read_numbers)
            files.update(name for name in read_files if (backend / name).is_file())
        elif kind == "test":
            if not inner.startswith(OTHER_SUITES) and (backend / inner).is_file():
                files.add(inner)
                changed_tests.add(inner)
        elif kind == "helper":
            helpers.append(path)
        elif path not in test_map.files:
            if not (repo_root / path).is_file():
                raise FullSuiteError(f"the test map does not know {path}")
            # A new file: no test ran it when the map was made, so the
            # import analysis below picks the tests, like for a file whose
            # code runs only on import.
            new_files.add(path)
            no_test.append(path)
        elif test_map.files[path]:
            numbers.update(test_map.files[path])
        else:
            no_test.append(path)

    if no_test or helpers:
        judged = [*no_test, *helpers]
        graph = ImportGraph(repo_root, [p for p in judged if not (repo_root / p).is_file()])
        for path in helpers:
            files.update(_helper_users(graph, path))
        for path in no_test:
            for conftest in sorted(graph.conftests):
                if path in graph.deps[conftest]:
                    raise FullSuiteError(f"{conftest} imports {path}")
            users = graph.importers(path)
            if path in new_files and users == {path}:
                # Nothing imports it: it may be loaded by name at run time,
                # and no analysis can see that.
                raise FullSuiteError(f"the test map does not know {path} and no file imports it")
            for user in users:
                if user.startswith("backend/tests/") and _is_test_file(PurePosixPath(user)):
                    files.add(user.removeprefix("backend/"))
                numbers.update(test_map.files.get(user, ()))

    missing = [name for name in connector_select.CONTRACT_TESTS if not (backend / name).is_file()]
    if missing:
        raise FullSuiteError(f"contract test files not found: {', '.join(missing)}")
    files.update(connector_select.contract_tests(backend))

    selected = _resolve(test_map, numbers, files, backend)
    count = _count(test_map, selected, changed_tests, backend)
    limit = ITEMS_PER_SHARD * MAX_SHARDS
    if count >= limit:
        raise FullSuiteError(f"the test map picked {count:,} tests, the limit is {limit - 1:,}")
    return Picked(
        f"test map from {test_map.made_at:%Y-%m-%d} (commit {test_map.commit[:7]}): "
        f"{count:,} of {test_map.total_tests:,} tests",
        selected,
        shards=max(1, math.ceil(count / ITEMS_PER_SHARD)),
    )


# --- command line -------------------------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build_parser = sub.add_parser("build", help="make the map from coverage data")
    build_parser.add_argument("--data", required=True, help="combined coverage data file")
    build_parser.add_argument("--commit", required=True)
    build_parser.add_argument("--out", type=Path, required=True)
    build_parser.add_argument("--backend-root", type=Path, default=Path("."))
    build_parser.add_argument(
        "--reads", type=Path, help="folder with the records of tests/_test_map_reads.py"
    )
    build_parser.add_argument("junit", nargs="+", type=Path, help="pytest junit files")
    pick_parser = sub.add_parser("pick", help="pick the unit tests of a pull request")
    pick_parser.add_argument(
        "--map", type=Path, required=True, help=f"the map: {MAP_FILE}, or the artifact zip"
    )
    pick_parser.add_argument("--out", type=Path, required=True)
    pick_parser.add_argument(
        "--shards-out", type=Path, help="where to write how many jobs the picked tests need"
    )
    pick_parser.add_argument(
        "--warning-out", type=Path, help="where to write a warning about an old map"
    )
    pick_parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)

    now = datetime.now(UTC)
    if args.command == "build":
        shards = [read_junit(path, args.backend_root) for path in args.junit]
        reads = read_reads(args.reads) if args.reads else None
        try:
            result = build_map(coverage_contexts(args.data), shards, args.commit, now, reads)
        except ValueError as reason:
            print(f"no test map: {reason}", file=sys.stderr)
            return 1
        args.out.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
        linked = sum(1 for ids in result["files"].values() if ids)
        print(
            f"test map: {len(result['tests'])} test functions ({result['total_tests']} tests),"
            f" {linked} of {len(result['files'])} source files linked to a test"
        )
        if "reads" in result:
            print(f"record of read files: {len(result['reads'])} files and folders")
        elif "reads_missing" in result:
            print(f"no record of read files: {result['reads_missing']}")
        return 0

    try:
        picked = pick(sys.stdin, args.map, args.repo_root, now)
    except Exception as exc:  # Any error means the full suite.
        picked = Picked(f"full suite: the test map tool failed ({type(exc).__name__}: {exc})", [])
    if picked.tests:
        args.out.write_text("".join(f"{entry}\n" for entry in picked.tests), encoding="utf-8")
        if args.shards_out:
            args.shards_out.write_text(f"{picked.shards}\n", encoding="utf-8")
    if picked.warning and args.warning_out:
        args.warning_out.write_text(f"{picked.warning}\n", encoding="utf-8")
    print(picked.line)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
