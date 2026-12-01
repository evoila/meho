# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Record which files of the repository each test reads, for the test map.

The test map (``tests/_unit_test_map.py``) links each Python source file to
the tests that ran it, from coverage data. Coverage sees only Python. This
recorder adds the other files: templates, JSON and YAML data, snapshots,
the Dockerfile, files outside ``backend/``. The nightly coverage shards
turn it on with the variable ``MEHO_TEST_MAP_READS_DIR`` (a folder). Every
other run is unchanged.

What it records, for each file under the repository root:

* an open of the file (Python's audit event ``open``: ``open()``,
  ``Path.read_text()``, ``os.open()``, and the libraries that use them);
* a template that Jinja looks up (``Environment.get_template`` and
  ``select_template``), also when Jinja takes it from its cache and does
  not open the file again;
* a path in the arguments of a program a test starts, or the folder the
  program runs in (Python's audit events ``subprocess.Popen``,
  ``os.system`` and ``os.posix_spawn``; a path is taken
  from the folder the program runs in, also when that folder is given as
  a relative path). A folder counts as read with everything below it, and
  is stored as ``<folder>/**``. The repository root and ``backend/`` are
  left out: a program started there could read anything, so that would
  link the test to every file;
* a folder whose list of files a test reads (``os.listdir`` and
  ``os.scandir``, used by ``Path.glob`` and ``Path.iterdir``). It is
  stored as ``<folder>/``, and the repository root as ``/``: a new file
  in that folder can change the test. Pytest's own listing of the test
  folders while it collects is left out: it only looks for Python test
  files and ``conftest.py``, and a change to those picks tests by other
  rules. So is a search for installed packages (``importlib.metadata``,
  which lists each folder of ``sys.path``): it only looks for
  ``*.dist-info`` and ``*.egg-info`` folders.

Python files (``.py``, ``.pyc``), the virtual environment, git data and
caches are left out.

Who read it. The innermost frame in the repository (outside the virtual
environment) says whose code read it:

* a template that Jinja looks up: the running test, by its pytest test id
  without parameters (``tests/test_a.py::test_b``), from the start of its
  setup to the end of its teardown, in any thread. The opens Jinja makes
  for the lookup are not recorded on their own;
* a read by the code of the running test's own file (the test, a fixture
  or helper in that file): that whole test file (``tests/test_a.py``). A
  fixture there can read a file once for all tests of the file, so the
  read belongs to all of them;
* outside a test (at import, while pytest collects): the unit test file
  that read it, when the innermost frame belongs to one;
* any other code (a ``conftest.py``, a test helper, the source, a script
  outside ``backend/``, or a library with no frame in the repository):
  ``""``, the unknown reader. A fixture or a cache can read the file once
  for many tests, so the picker runs the full suite for that file. This
  also holds for a folder that other code lists and for the paths of a
  program that other code starts: the picker runs the full suite for a
  file in or below such a folder.

Who started a program. What a program reads by itself is not known. So
each program start also adds the running test (or, outside a test, the
test file whose own code started it) to the key ``<programs>``. The
picker adds these tests to every pick for a file that is not Python. A
program that other code starts outside a test adds no test there.

A fixture with a wider scope than one test (``class``, ``module``,
``package``, ``session``) runs once for many tests. When its code starts
a program (at setup or at teardown), every test whose fixtures include a
fixture of that name is added to ``<programs>``, not only the test that
was running. A test of a file that calls ``request.getfixturevalue()``
counts as a user of every such fixture: pytest does not list a fixture
that a test fetches this way. When no user is known, ``""`` is added, and
the picker runs the full suite for every file that is not Python. A
program that a callback of such a fixture starts at teardown (for example
one added with ``request.addfinalizer``) runs outside the fixture's code:
it adds the test file of the fixture, so the picker runs that whole file,
or ``""`` when the fixture is not in a test file. A tool that the
standard library starts to look up system libraries (``ctypes.util``,
``platform``: ``ldconfig``, ``gcc``, ``file``) reads no file of the
repository, so it adds only the running test, also from a shared
fixture.

Two reads stay unseen: a template that the code keeps after one lookup
and uses again with no new lookup, and a check whether a file exists
(``os.path.exists``), which opens nothing.

At the end of the session each pytest process that ran a test writes one
JSON file into the folder. Its name is ``reads.<random id>.json``: the
records are uploaded with the CI data of a public repository, so the name
holds no host name::

    {"junit": "<file name of --junitxml>", "worker": "<xdist worker>",
     "reads": {"<repo path>" | "<programs>": ["<test id>" | "<test file>" | ""]}}

``tests/_unit_test_map.py build --reads`` reads these files. The junit
file name and the worker let it check that every worker of every shard
wrote its file.

This is CI tooling, not a test (the leading underscore keeps pytest from
collecting it).
"""

from __future__ import annotations

import ctypes.util
import importlib.metadata
import json
import os
import platform
import shlex
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from types import CodeType, FrameType
from typing import Any

import _pytest
import pytest

ENV = "MEHO_TEST_MAP_READS_DIR"
# The key of the record that holds who started a program. No repo path has this name.
PROGRAMS = "<programs>"

_SKIP_PARTS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
)
_SKIP_SUFFIXES = (".py", ".pyc", ".pyo", ".pyi", ".so", ".pth")
_LIST_EVENTS = frozenset({"os.listdir", "os.scandir"})
# Audit events that start a program, besides subprocess.Popen (args differ per event).
_PROGRAM_EVENTS = frozenset({"subprocess.Popen", "os.system", "os.posix_spawn"})
_PYTEST_DIR = os.path.dirname(_pytest.__file__) + os.sep
_METADATA_DIR = os.path.dirname(importlib.metadata.__file__) + os.sep
# The standard library starts tools here (ldconfig, gcc, file) to look up system libraries.
_SYSTEM_LOOKUPS = frozenset({ctypes.util.__file__, platform.__file__})
# Pytest runs the teardown callbacks of a fixture here.
_FIXTURE_FINISH = pytest.FixtureDef.finish.__code__


def _codes(function: Any) -> list[CodeType]:
    """Return the code of ``function`` and of every function it wraps (``__wrapped__``)."""
    codes: list[CodeType] = []
    while function is not None and len(codes) < 10:
        code = getattr(function, "__code__", None)
        if isinstance(code, CodeType):
            codes.append(code)
        function = getattr(function, "__wrapped__", None)
    return codes


class Recorder:
    """The pytest plugin that records the reads. One per pytest process."""

    def __init__(self, repo_root: Path, out_dir: Path, junit: str, worker: str) -> None:
        self.root = str(repo_root.resolve())
        self.backend = os.path.join(self.root, "backend")
        self.out_dir = out_dir.resolve()
        self.junit = junit
        self.worker = worker
        self.current: str | None = None
        self.ran_tests = 0
        self.reads: dict[str, set[str]] = defaultdict(set)
        # The code of each fixture with a scope wider than one test -> its name.
        self.shared: dict[CodeType, str] = {}
        # The name of such a fixture -> the tests whose fixtures include that name.
        self.fixture_users: dict[str, set[str]] = defaultdict(set)
        # The names of such fixtures whose code started a program.
        self.program_fixtures: set[str] = set()
        # The tests of files that fetch fixtures with request.getfixturevalue().
        self.fetching_tests: set[str] = set()
        self._fetches: dict[str, bool] = {}
        self._busy = threading.local()
        self._skip_dir = str(self.out_dir)

    # --- turning a path into a key ------------------------------------------

    def _repo_path(self, raw: Any, cwd: str | None = None) -> str | None:
        """Return the path relative to the repository root, or None to skip it."""
        if isinstance(raw, int) or raw is None:
            return None
        try:
            text = os.fsdecode(raw)
        except TypeError:
            return None
        full = os.path.normpath(os.path.join(os.getcwd(), cwd or "", text))
        if full == self.root:
            return ""
        if not full.startswith(self.root + os.sep):
            return None
        if full == self._skip_dir or full.startswith(self._skip_dir + os.sep):
            return None
        rel = full[len(self.root) + 1 :].replace(os.sep, "/")
        parts = rel.split("/")
        if _SKIP_PARTS.intersection(parts) or parts[-1].startswith(".coverage"):
            return None
        return rel

    def _owner(self) -> str:
        """Return whose code reads now: the running test's file, a test file, or ""."""
        frame: FrameType | None = sys._getframe(1)
        prefix = self.backend + os.sep
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith(self.root + os.sep) and name != __file__ and ".venv" not in name:
                if not name.startswith(prefix):
                    return ""  # For example a script under scripts/ that a test calls.
                rel = name[len(prefix) :].replace(os.sep, "/")
                if self.current is not None:
                    return rel if rel == self.current.split("::", 1)[0] else ""
                if _is_test_file(rel):
                    return rel
                return ""
            frame = frame.f_back
        return ""

    def note(
        self, raw: Any, kind: str = "file", cwd: str | None = None, owner: str | None = None
    ) -> None:
        """Record a read of ``raw``: a file, a listed folder, or a program's path."""
        rel = self._repo_path(raw, cwd)
        if rel is None or (rel == "" and kind != "list"):
            return
        if owner is None:
            owner = self._owner()
        if kind == "file":
            if not rel.endswith(_SKIP_SUFFIXES):
                self.reads[rel].add(owner)
            return
        if kind == "list":
            self.reads[rel + "/" if rel else "/"].add(owner)
        elif os.path.isdir(os.path.join(self.root, rel)):
            if rel != "backend":
                self.reads[rel + "/**"].add(owner)
        elif os.path.exists(os.path.join(self.root, rel)) and not rel.endswith(_SKIP_SUFFIXES):
            self.reads[rel].add(owner)

    # --- the hooks ------------------------------------------------------------

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        """Python audit hook. Never raises: an error here would fail the open."""
        if event != "open" and event not in _LIST_EVENTS and event not in _PROGRAM_EVENTS:
            return
        try:
            if getattr(self._busy, "on", False) or getattr(self._busy, "jinja", False):
                return
            self._busy.on = True
        except Exception:  # For example while Python shuts down.
            return
        try:
            if event == "open":
                self.note(args[0])
            elif event in _LIST_EVENTS:
                self._note_listing(args[0], sys._getframe(1).f_code.co_filename)
            else:
                self._note_program(*_program_args(event, args))
        except Exception:  # A recorder bug must never fail a test.
            pass
        finally:
            self._busy.on = False

    def _note_listing(self, raw: Any, caller: str) -> None:
        # Python's import system lists package folders too: that is no read.
        if caller.startswith("<frozen importlib"):
            return
        # Pytest's own collection looks only for Python test files and conftest.py.
        if caller.startswith(_PYTEST_DIR) and self._owner() == "":
            return
        # A search for installed packages looks only for *.dist-info and *.egg-info.
        if caller.startswith(_METADATA_DIR):
            return
        self.note(raw if raw is not None else ".", "list")

    def _shared_fixture(self) -> str | None:
        """Return the name of the shared fixture whose code starts a program now, or None.

        A system lookup of the standard library (:data:`_SYSTEM_LOOKUPS`) reads
        no file of the repository, so it is never spread to a fixture's users.
        """
        frame: FrameType | None = sys._getframe(1)
        while frame is not None and frame.f_code.co_filename in (__file__, subprocess.__file__):
            frame = frame.f_back
        if frame is not None and frame.f_code.co_filename in _SYSTEM_LOOKUPS:
            return None
        while frame is not None:
            name = self.shared.get(frame.f_code)
            if name is not None:
                return name
            frame = frame.f_back
        return None

    def _torn_down_fixture_file(self) -> str | None:
        """Return the test file of the shared fixture torn down now, ``""``, or None.

        A teardown callback (``request.addfinalizer``) is not the fixture's
        own code, so :meth:`_shared_fixture` does not find it. Who uses the
        fixture is not known here: the whole test file of the fixture counts,
        or ``""`` (the full suite) when it is not in a test file.
        """
        frame: FrameType | None = sys._getframe(1)
        while frame is not None and frame.f_code is not _FIXTURE_FINISH:
            frame = frame.f_back
        if frame is None:
            return None
        fixturedef = frame.f_locals.get("self")
        if getattr(fixturedef, "scope", "function") == "function":
            return None
        prefix = self.backend + os.sep
        for code in _codes(getattr(fixturedef, "func", None)):
            rel = code.co_filename[len(prefix) :].replace(os.sep, "/")
            if code.co_filename.startswith(prefix) and _is_test_file(rel):
                return rel
        return ""

    def _note_program(self, argv: Any, cwd: Any) -> None:
        # What the program reads by itself is not known: the picker adds the
        # test that started it to every pick for a file that is not Python.
        starter = self.current if self.current is not None else self._owner()
        if starter:
            self.reads[PROGRAMS].add(starter)
        fixture = self._shared_fixture()
        if fixture is not None:
            self.program_fixtures.add(fixture)
        else:
            torn_down = self._torn_down_fixture_file()
            if torn_down is not None:
                self.reads[PROGRAMS].add(torn_down)
        where = os.path.join(os.getcwd(), os.fsdecode(cwd)) if cwd is not None else None
        if where is not None:
            self.note(where, "program")
        if isinstance(argv, (str, bytes, os.PathLike)):
            argv = [argv]
        for arg in argv or ():
            if isinstance(arg, (str, bytes, os.PathLike)):
                text = os.fsdecode(arg)
                for part in (text, text.split("=", 1)[-1]):
                    if part and not part.startswith("-"):
                        self.note(part, "program", where)

    def patch_jinja(self) -> None:
        """Record the templates Jinja looks up, also the ones from its cache."""
        try:
            import jinja2
        except ImportError:
            return
        recorder = self
        get_template = jinja2.Environment.get_template
        select_template = jinja2.Environment.select_template

        def recorded(function: Any) -> Any:
            def wrapper(env: Any, *args: Any, **kwargs: Any) -> Any:
                outer = not getattr(recorder._busy, "jinja", False)
                recorder._busy.jinja = True
                try:
                    template = function(env, *args, **kwargs)
                finally:
                    if outer:
                        recorder._busy.jinja = False
                if outer and getattr(template, "filename", None):
                    recorder.note(template.filename, owner=recorder.current)
                return template

            wrapper.__wrapped__ = function  # type: ignore[attr-defined]
            return wrapper

        jinja2.Environment.get_template = recorded(get_template)  # type: ignore[method-assign]
        jinja2.Environment.select_template = recorded(select_template)  # type: ignore[method-assign]

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef: pytest.FixtureDef[Any]) -> Iterator[Any]:
        """Remember the code of each fixture that runs once for many tests."""
        if fixturedef.scope != "function":
            for code in _codes(fixturedef.func):
                self.shared[code] = fixturedef.argname
        return (yield)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Iterator[None]:
        test = item.nodeid.split("[", 1)[0]
        self.current = test
        self.ran_tests += 1
        try:
            yield
        finally:
            self.current = None
            shared = set(self.shared.values())
            for name in getattr(item, "fixturenames", ()):
                if name in shared:
                    self.fixture_users[name].add(test)
            if self._fetches_fixtures(str(getattr(item, "path", ""))):
                self.fetching_tests.add(test)

    def _fetches_fixtures(self, path: str) -> bool:
        """Return True when the test file at ``path`` calls ``getfixturevalue()``."""
        if path not in self._fetches:
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            self._fetches[path] = "getfixturevalue(" in text
        return self._fetches[path]

    def pytest_sessionfinish(self) -> None:
        self.current = None
        if not self.ran_tests:
            return  # The xdist controller runs no test.
        for name in self.program_fixtures:
            # No known user: the reader is unknown, and the picker runs the full suite.
            users = self.fixture_users.get(name, set()) | self.fetching_tests
            self.reads[PROGRAMS].update(users or {""})
        self.out_dir.mkdir(parents=True, exist_ok=True)
        name = f"reads.{os.urandom(8).hex()}.json"
        record = {
            "junit": self.junit,
            "worker": self.worker,
            "reads": {path: sorted(owners) for path, owners in sorted(self.reads.items())},
        }
        (self.out_dir / name).write_text(json.dumps(record, separators=(",", ":")), "utf-8")


def _program_args(event: str, args: tuple[Any, ...]) -> tuple[Any, Any]:
    """Return the arguments and the folder of a program start, from its audit event."""
    if event == "subprocess.Popen":
        _executable, argv, cwd, _env = args
        return argv, cwd
    if event == "os.system":
        command = os.fsdecode(args[0])
        try:
            return shlex.split(command), None
        except ValueError:  # Unbalanced quotes: split on spaces instead.
            return command.split(), None
    path, argv, _env = args  # os.posix_spawn
    return [path, *argv], None


def _is_test_file(rel: str) -> bool:
    """Return True for a test file, by its path relative to ``backend/``."""
    return rel.startswith("tests/") and rel.rsplit("/", 1)[-1].startswith("test_")


def register(config: pytest.Config) -> None:
    """Turn the recorder on when ``MEHO_TEST_MAP_READS_DIR`` is set. Called by conftest."""
    out_dir = os.environ.get(ENV)
    if not out_dir:
        return
    xmlpath = getattr(config.option, "xmlpath", None) or ""
    recorder = Recorder(
        repo_root=Path(__file__).resolve().parents[2],
        out_dir=Path(out_dir),
        junit=os.path.basename(xmlpath),
        worker=os.environ.get("PYTEST_XDIST_WORKER", ""),
    )
    recorder.patch_jinja()
    sys.addaudithook(recorder.audit)
    config.pluginmanager.register(recorder, "meho-test-map-reads")
