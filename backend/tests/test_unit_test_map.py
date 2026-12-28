# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the test map run of the unit tests (tests/_unit_test_map.py, #5642).

The rules run on a small fake repository. The CI tests run the real step
scripts from ``.github/workflows/ci.yml``, with a fake ``gh`` command, the
way the runner starts a ``run:`` step.
"""

from __future__ import annotations

import ast
import io
import json
import re
import shutil
import socket
import subprocess
import sys
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import _test_map_reads as test_map_reads
from tests import _unit_connector_select as connector_select
from tests import _unit_test_map as test_map

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"

NOW = datetime(2026, 11, 2, 3, 0, tzinfo=UTC)
SRC = "backend/src/meho_backplane"
CONTRACT = "tests/test_contract.py"

TREE = {
    f"{SRC}/__init__.py": "",
    f"{SRC}/core.py": "X = 1\n",
    f"{SRC}/schemas.py": "class S:\n    pass\n",
    f"{SRC}/service.py": "from meho_backplane.schemas import S\n",
    f"{SRC}/api.py": "from .service import S\n",
    f"{SRC}/boot.py": "Y = 2\n",
    f"{SRC}/templates/page.html": "<p></p>\n",
    "backend/tests/__init__.py": "",
    "backend/tests/conftest.py": "import meho_backplane.boot\n",
    "backend/tests/_helpers.py": "from meho_backplane.schemas import S\n",
    "backend/tests/test_core.py": "def test_core():\n    pass\n",
    "backend/tests/test_service.py": (
        "class TestService:\n    def test_run(self):\n        pass\n\n    def test_other(self):\n"
        "        pass\n"
    ),
    "backend/tests/test_api.py": (
        "from meho_backplane.api import S\n\n\ndef test_api():\n    pass\n"
    ),
    "backend/tests/test_schemas_direct.py": (
        "from meho_backplane import schemas\n\n\ndef test_s():\n    pass\n"
    ),
    "backend/tests/test_via_helper.py": (
        "from tests._helpers import S\n\n\ndef test_h():\n    pass\n"
    ),
    "backend/tests/test_unrelated.py": "def test_u():\n    pass\n",
    f"backend/{CONTRACT}": "def test_contract():\n    pass\n",
    "backend/tests/integration/test_int.py": "from meho_backplane.schemas import S\n",
    "backend/alembic/versions/0001_x.py": "",
}

# Test items of the fake suite (pytest test ids), as the junit files list them.
ITEMS = [
    "tests/test_api.py::test_api",
    "tests/test_contract.py::test_contract",
    "tests/test_core.py::test_core[a]",
    "tests/test_core.py::test_core[b]",
    "tests/test_core.py::test_core[c]",
    "tests/test_service.py::TestService::test_run[x]",
    "tests/test_service.py::TestService::test_run[y]",
    "tests/test_unrelated.py::test_u",
    "tests/test_schemas_direct.py::test_s",
    "tests/test_via_helper.py::test_h",
    "tests/integration/test_int.py::test_i",
    "tests/migrations/test_m.py::test_m",
]

# Source file -> coverage test names that ran it. ``schemas`` and ``boot``
# run only on import, so no test name is linked to them.
CONTEXTS = {
    f"{SRC}/__init__.py": set(),
    f"{SRC}/core.py": {"tests.test_core.test_core"},
    f"{SRC}/schemas.py": set(),
    f"{SRC}/service.py": {"tests.test_service.TestService.test_run"},
    f"{SRC}/api.py": {"tests.test_unrelated.test_u", "tests.integration.test_int.test_i"},
    f"{SRC}/boot.py": set(),
}


def _write_tree(root: Path, tree: dict[str, str]) -> None:
    for rel, text in tree.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _map(made_at: datetime = NOW) -> dict[str, Any]:
    return test_map.build_map(CONTEXTS, [_shard(ITEMS)], "abc1234def", made_at)


def _shard(
    test_ids: list[str],
    name: str = "pytest-coverage-junit-1.xml",
    workers: dict[str, list[str]] | None = None,
) -> test_map.Shard:
    """A shard; without ``workers``, one worker ``gw0`` ran every test."""
    return test_map.Shard(name, test_ids, [], {"gw0": test_ids} if workers is None else workers)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    _write_tree(root, TREE)
    (root / "map.json").write_text(json.dumps(_map()), encoding="utf-8")
    monkeypatch.setattr(connector_select, "CONTRACT_TESTS", (CONTRACT,))
    return root


def _pick(repo: Path, changed: list[str], now: datetime = NOW) -> test_map.Picked:
    return test_map.pick(changed, repo / "map.json", repo, now)


# --- build --------------------------------------------------------------------


def test_build_map_links_files_to_test_functions() -> None:
    result = _map()
    assert result["format"] == test_map.MAP_FORMAT
    assert result["commit"] == "abc1234def"
    assert result["made_at"] == "2026-11-02T03:00:00Z"
    # The integration and migration tests run in other jobs: left out.
    assert result["total_tests"] == 10
    tests = [test for test, _count in result["tests"]]
    assert not [t for t in tests if t.startswith(("tests/integration/", "tests/migrations/"))]
    assert dict(map(tuple, result["tests"]))["tests/test_core.py::test_core"] == 3
    files = {path: [tests[i] for i in ids] for path, ids in result["files"].items()}
    assert files[f"{SRC}/core.py"] == ["tests/test_core.py::test_core"]
    assert files[f"{SRC}/api.py"] == ["tests/test_unrelated.py::test_u"]
    # Known to the map, but no test ran it.
    assert files[f"{SRC}/schemas.py"] == []


def test_build_map_refuses_a_shard_that_did_not_save_its_coverage() -> None:
    """A crashed worker leaves a junit file, but no coverage data of its shard."""
    first = _shard([ITEMS[0], ITEMS[2]])
    second = _shard([ITEMS[5], ITEMS[7]], "pytest-coverage-junit-2.xml")
    assert test_map.build_map(CONTEXTS, [first, second], "abc", NOW)["total_tests"] == 4

    lost = {
        path: names - {"tests.test_service.TestService.test_run", "tests.test_unrelated.test_u"}
        for path, names in CONTEXTS.items()
    }
    with pytest.raises(
        ValueError, match=r"junit-2\.xml: none of the 2 tests of worker gw0 is in the coverage"
    ):
        test_map.build_map(lost, [first, second], "abc", NOW)
    with pytest.raises(
        ValueError, match=r"junit-1\.xml: none of the 1 tests of worker gw0 is in the coverage"
    ):
        test_map.build_map(CONTEXTS, [_shard([ITEMS[0]]), second], "abc", NOW)


def test_build_map_refuses_a_shard_when_one_of_three_workers_saved_no_coverage() -> None:
    """Each xdist worker writes its own data file; one missing file loses its tests only."""
    workers = {
        "gw0": [ITEMS[2], ITEMS[3]],
        "gw1": [ITEMS[5], ITEMS[6]],
        "gw2": [ITEMS[7], ITEMS[8]],
    }
    shard = _shard([test for tests in workers.values() for test in tests], workers=workers)
    assert test_map.build_map(CONTEXTS, [shard], "abc", NOW)["total_tests"] == 6

    gw1_lost = {
        path: names - {"tests.test_service.TestService.test_run"}
        for path, names in CONTEXTS.items()
    }
    with pytest.raises(
        ValueError,
        match=r"junit-1\.xml: none of the 1 tests of worker gw1 is in the coverage data,"
        r" so that worker did not save its coverage",
    ):
        test_map.build_map(gw1_lost, [shard], "abc", NOW)


def test_build_map_refuses_a_test_without_its_worker_and_an_empty_shard() -> None:
    no_worker = _shard([ITEMS[2], ITEMS[5]], workers={"gw0": [ITEMS[2]], "": [ITEMS[5]]})
    with pytest.raises(ValueError, match=r"test_run\[x\] names no xdist worker"):
        test_map.build_map(CONTEXTS, [no_worker], "abc", NOW)

    with pytest.raises(ValueError, match=r"junit-1\.xml: the junit file has no tests"):
        test_map.build_map(CONTEXTS, [_shard([], workers={})], "abc", NOW)


def test_build_map_refuses_a_shard_whose_worker_crashed() -> None:
    crashed = test_map.Shard("pytest-coverage-junit-3.xml", ITEMS, [ITEMS[2]], {"gw0": ITEMS})

    with pytest.raises(
        ValueError, match=r"junit-3.xml: a worker crashed while running .*core\[a\]"
    ):
        test_map.build_map(CONTEXTS, [crashed], "abc", NOW)


def test_read_junit_sees_a_crashed_worker(tmp_path: Path) -> None:
    """pytest-xdist reports the test the dead worker ran as an error with this message."""
    _write_tree(tmp_path, {"tests/__init__.py": "", "tests/test_core.py": ""})
    junit = tmp_path / "pytest-coverage-junit-2.xml"
    junit.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.test_core" name="test_core[a]"/>'
        '<testcase classname="tests.test_core" name="test_core[b]">'
        "<error message=\"failed on ??? with &quot;worker 'gw0' crashed while running"
        " 'tests/test_core.py::test_core[b]'&quot;\">worker crashed</error></testcase>"
        "</testsuite></testsuites>",
        encoding="utf-8",
    )

    shard = test_map.read_junit(junit, tmp_path)

    ids = ["tests/test_core.py::test_core[a]", "tests/test_core.py::test_core[b]"]
    assert shard == test_map.Shard(
        "pytest-coverage-junit-2.xml", ids, ["tests/test_core.py::test_core[b]"], {"": ids}
    )


def test_read_junit_groups_the_tests_by_their_xdist_worker(tmp_path: Path) -> None:
    _write_tree(tmp_path, {"tests/__init__.py": "", "tests/test_core.py": ""})
    junit = tmp_path / "pytest-coverage-junit-1.xml"
    junit.write_text(
        "<testsuites><testsuite>"
        + "".join(
            f'<testcase classname="tests.test_core" name="test_core[{case}]"><properties>'
            f'<property name="xdist_worker" value="{worker}"/></properties></testcase>'
            for case, worker in (("a", "gw0"), ("b", "gw1"), ("c", "gw0"))
        )
        + "</testsuite></testsuites>",
        encoding="utf-8",
    )

    shard = test_map.read_junit(junit, tmp_path)

    assert shard.crashed == []
    assert shard.workers == {
        "gw0": ["tests/test_core.py::test_core[a]", "tests/test_core.py::test_core[c]"],
        "gw1": ["tests/test_core.py::test_core[b]"],
    }


def test_junit_test_ids_from_a_real_pytest_run(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write_tree(
        project,
        {
            "pytest.ini": "[pytest]\n",
            "tests/__init__.py": "",
            "tests/_base.py": "class BaseCase:\n    def test_inherited(self):\n        pass\n",
            "tests/sub/__init__.py": "",
            "tests/sub/test_a.py": (
                "import pytest\n"
                "from tests._base import BaseCase\n\n\n"
                "@pytest.mark.parametrize('n', [1, 2])\n"
                "def test_p(n):\n    pass\n\n\n"
                "class TestK:\n    def test_m(self):\n        pass\n\n\n"
                "class TestSub(BaseCase):\n    pass\n"
            ),
        },
    )
    junit = tmp_path / "junit.xml"
    env = {"PATH": "/usr/bin:/bin", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={junit}"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    shard = test_map.read_junit(junit, project)

    assert shard.crashed == []
    assert sorted(shard.test_ids) == [
        "tests/sub/test_a.py::TestK::test_m",
        "tests/sub/test_a.py::TestSub::test_inherited",
        "tests/sub/test_a.py::test_p[1]",
        "tests/sub/test_a.py::test_p[2]",
    ]


def test_coverage_contexts_reads_test_names(tmp_path: Path) -> None:
    from coverage import CoverageData

    data_file = tmp_path / ".coverage"
    data = CoverageData(str(data_file))
    data.set_context("tests.test_core.test_core")
    data.add_lines({"src/meho_backplane/core.py": [1, 2]})
    data.set_context("")
    data.add_lines({"src/meho_backplane/schemas.py": [1]})
    data.write()

    assert test_map.coverage_contexts(str(data_file)) == {
        f"{SRC}/core.py": {"tests.test_core.test_core"},
        f"{SRC}/schemas.py": set(),
    }


# The junit property the coverage workers write (tests/conftest.py).
_GW0 = '<properties><property name="xdist_worker" value="gw0"/></properties>'


def test_build_command_writes_the_map(tmp_path: Path) -> None:
    from coverage import CoverageData

    _write_tree(tmp_path, {"tests/__init__.py": "", "tests/test_core.py": ""})
    data = CoverageData(str(tmp_path / ".coverage"))
    data.set_context("tests.test_core.test_core")
    data.add_lines({"src/meho_backplane/core.py": [1]})
    data.write()
    junit = tmp_path / "junit.xml"
    junit.write_text(
        "<testsuites><testsuite>"
        f'<testcase classname="tests.test_core" name="test_core[a]">{_GW0}</testcase>'
        f'<testcase classname="tests.test_core" name="test_core[b]">{_GW0}</testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    out = tmp_path / "unit-test-map.json"

    code = test_map._main(
        [
            "build",
            "--data",
            str(tmp_path / ".coverage"),
            "--commit",
            "abc",
            "--out",
            str(out),
            "--backend-root",
            str(tmp_path),
            str(junit),
        ]
    )

    assert code == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["tests"] == [["tests/test_core.py::test_core", 2]]
    assert result["files"] == {f"{SRC}/core.py": [0]}


def test_build_command_makes_no_map_when_a_shard_delivered_only_its_junit_file(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The worker of shard 2 crashed: its artifact holds the junit file, no coverage data."""
    from coverage import CoverageData

    _write_tree(
        tmp_path, {"tests/__init__.py": "", "tests/test_core.py": "", "tests/test_b.py": ""}
    )
    data = CoverageData(str(tmp_path / ".coverage"))
    data.set_context("tests.test_core.test_core")
    data.add_lines({"src/meho_backplane/core.py": [1]})
    data.write()
    for shard, file in ((1, "test_core"), (2, "test_b")):
        (tmp_path / f"pytest-coverage-junit-{shard}.xml").write_text(
            f'<testsuites><testsuite><testcase classname="tests.{file}" name="{file}">'
            f"{_GW0}</testcase></testsuite></testsuites>",
            encoding="utf-8",
        )
    out = tmp_path / "unit-test-map.json"
    args = ["build", "--data", str(tmp_path / ".coverage"), "--commit", "abc", "--out", str(out)]
    args += ["--backend-root", str(tmp_path)]
    junit = [str(tmp_path / f"pytest-coverage-junit-{shard}.xml") for shard in (1, 2)]

    assert test_map._main([*args, *junit]) == 1
    assert not out.exists()
    assert (
        "no test map: pytest-coverage-junit-2.xml: none of the 1 tests of worker gw0"
        in capfd.readouterr().err
    )

    assert test_map._main([*args, junit[0]]) == 0
    assert out.exists()


# --- pick ---------------------------------------------------------------------


def test_changed_source_file_picks_the_tests_that_ran_it(repo: Path) -> None:
    picked = _pick(repo, [f"{SRC}/core.py", "docs/notes.md", "backend/README.md"])

    assert picked.tests == [CONTRACT, "tests/test_core.py::test_core"]
    assert picked.line == "test map from 2026-11-02 (commit abc1234): 4 of 10 tests"


def test_schema_file_picks_the_tests_of_the_modules_that_import_it(repo: Path) -> None:
    """No test ran ``schemas.py``: import analysis picks the tests instead."""
    picked = _pick(repo, [f"{SRC}/schemas.py"])

    assert picked.tests == [
        # Imports api, which imports service, which imports schemas.
        "tests/test_api.py",
        CONTRACT,
        # Imports schemas itself.
        "tests/test_schemas_direct.py",
        # Imports a test helper that imports schemas.
        "tests/test_via_helper.py",
        # The tests the map links to the importers service and api.
        "tests/test_service.py::TestService::test_run",
        "tests/test_unrelated.py::test_u",
    ]
    assert "test_core" not in str(picked.tests)
    assert picked.line.endswith(": 7 of 10 tests")


def test_deleted_schema_file_still_picks_the_modules_that_import_it(repo: Path) -> None:
    (repo / SRC / "schemas.py").unlink()

    picked = _pick(repo, [f"{SRC}/schemas.py"])

    assert "tests/test_schemas_direct.py" in picked.tests
    assert "tests/test_api.py" in picked.tests


def test_conftest_that_imports_the_changed_file_means_the_full_suite(repo: Path) -> None:
    picked = _pick(repo, [f"{SRC}/boot.py"])

    assert picked.tests == []
    assert picked.line == (f"full suite: backend/tests/conftest.py imports {SRC}/boot.py")


def test_migration_means_the_full_suite(repo: Path) -> None:
    picked = _pick(repo, [f"{SRC}/core.py", "backend/alembic/versions/0001_x.py"])

    assert picked.tests == []
    assert picked.line == "full suite: a migration changed (backend/alembic/versions/0001_x.py)"


@pytest.mark.parametrize(
    "path", ["backend/scripts/tool.py", "scripts/ci/tool.py", "backend/connector-kit/kit/x.py"]
)
def test_python_file_outside_the_source_means_the_full_suite(repo: Path, path: str) -> None:
    picked = _pick(repo, [f"{SRC}/core.py", path])

    assert picked.tests == []
    assert picked.line == f"full suite: the test map cannot judge {path}"


@pytest.mark.parametrize(
    "path",
    [
        "backend/pyproject.toml",
        "backend/uv.lock",
        "backend/.python-version",
        "backend/alembic.ini",
        "backend/connector-kit/pyproject.toml",
    ],
)
def test_python_setup_means_the_full_suite_also_with_a_record(repo: Path, path: str) -> None:
    _save_map(repo, _map_with_reads({path: ["tests/test_core.py::test_core"]}))

    picked = _pick(repo, [f"{SRC}/core.py", path])

    assert picked.tests == []
    assert picked.line == f"full suite: the Python setup changed ({path})"


HELPER = "backend/tests/_helpers.py"


@pytest.mark.parametrize("path", ["backend/tests/conftest.py", "backend/tests/__init__.py"])
def test_a_file_that_pytest_loads_by_itself_means_the_full_suite(repo: Path, path: str) -> None:
    picked = _pick(repo, [path])

    assert picked.line == f"full suite: a test helper changed ({path})"


def test_changed_helper_picks_the_test_files_that_import_it(repo: Path) -> None:
    _write_tree(
        repo,
        {
            "backend/tests/_more.py": "from ._helpers import S\n",
            "backend/tests/test_core.py": (
                "from tests import _more\n\n\ndef test_core():\n    pass\n"
            ),
        },
    )

    picked = _pick(repo, [HELPER])

    # One file imports the helper itself, the other through a second helper.
    assert picked.tests == [CONTRACT, "tests/test_core.py", "tests/test_via_helper.py"]
    assert picked.line.endswith(": 5 of 10 tests"), "the map's count: 3 + 1, and the contract test"


def test_changed_helper_that_is_named_in_a_patch_string_picks_the_test_file(repo: Path) -> None:
    source = "from unittest import mock\n\n\ndef test_u():\n    mock.patch('tests._helpers.S')\n"
    _write_tree(repo, {"backend/tests/test_unrelated.py": source})

    assert "tests/test_unrelated.py" in _pick(repo, [HELPER]).tests


@pytest.mark.parametrize("user", ["", "backend/tests/_more.py", "backend/tests/integration/_x.py"])
def test_changed_helper_that_no_unit_test_imports_means_the_full_suite(
    repo: Path, user: str
) -> None:
    _write_tree(repo, {"backend/tests/_alone.py": "X = 1\n"})
    if user:
        _write_tree(repo, {user: "from tests import _alone\n"})

    picked = _pick(repo, ["backend/tests/_alone.py"])

    assert picked.tests == []
    assert picked.line == (
        "full suite: a test helper changed that no test file imports (backend/tests/_alone.py)"
    )


@pytest.mark.parametrize(
    "conftest",
    [
        "from tests._helpers import S\n",
        "from tests._more import S\n",
        "def pytest_configure():\n    from tests import _helpers\n",
        "pytest_plugins = ['tests._helpers']\n",
    ],
    ids=["direct", "through-a-helper", "inside-a-function", "as-a-plugin"],
)
def test_changed_helper_that_a_conftest_uses_means_the_full_suite(
    repo: Path, conftest: str
) -> None:
    _write_tree(
        repo,
        {
            "backend/tests/_more.py": "from ._helpers import S\n",
            "backend/tests/conftest.py": conftest,
        },
    )

    picked = _pick(repo, [HELPER])

    assert picked.tests == []
    assert picked.line == (
        f"full suite: a test helper of backend/tests/conftest.py changed ({HELPER})"
    )


def test_changed_helper_that_reaches_a_unit_conftest_through_the_integration_conftest(
    repo: Path,
) -> None:
    """``tests/acceptance/conftest.py`` takes fixtures from ``tests/integration/conftest.py``."""
    _write_tree(
        repo,
        {
            "backend/tests/integration/conftest.py": "from tests._helpers import S\n",
            "backend/tests/acceptance/conftest.py": "from tests.integration.conftest import S\n",
            "backend/tests/acceptance/test_accept.py": "def test_a():\n    pass\n",
        },
    )

    picked = _pick(repo, [HELPER])

    assert picked.tests == []
    assert picked.line == (
        f"full suite: a test helper of backend/tests/acceptance/conftest.py changed ({HELPER})"
    )


def test_integration_conftest_that_no_unit_conftest_imports_changes_no_pick(repo: Path) -> None:
    _write_tree(repo, {"backend/tests/integration/conftest.py": "from tests._helpers import S\n"})

    assert _pick(repo, [HELPER]).tests == [CONTRACT, "tests/test_via_helper.py"]


def test_two_helpers_that_import_each_other_pick_the_files_that_import_either(repo: Path) -> None:
    _write_tree(
        repo,
        {
            "backend/tests/_a.py": "from tests import _b\n",
            "backend/tests/_b.py": "from tests import _a\n",
            "backend/tests/test_core.py": "from tests import _b\n\n\ndef test_core():\n    pass\n",
        },
    )

    assert _pick(repo, ["backend/tests/_a.py"]).tests == [CONTRACT, "tests/test_core.py"]


def test_deleted_helper_picks_the_files_that_still_import_it(repo: Path) -> None:
    (repo / HELPER).unlink()

    assert _pick(repo, [HELPER]).tests == [CONTRACT, "tests/test_via_helper.py"]

    (repo / "backend/tests/test_via_helper.py").unlink()
    assert _pick(repo, [HELPER]).line == (
        f"full suite: a test helper changed that no test file imports ({HELPER})"
    )


# --- pick: what counts as an import --------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '"""Read meho_backplane.schemas first."""\n',
        "# See meho_backplane.schemas.\nX = 1  # meho_backplane.schemas\n",
        'class C:\n    """Like meho_backplane.schemas.S."""\n',
        'def f():\n    """Like meho_backplane.schemas.S."""\n',
        'async def f():\n    """Like meho_backplane.schemas.S."""\n',
        'X = 1\n"""The X of meho_backplane.schemas."""\n',
    ],
    ids=["module", "comment", "class", "function", "async-function", "note-under-a-name"],
)
def test_a_module_named_in_a_docstring_or_comment_is_no_import(repo: Path, text: str) -> None:
    assert connector_select.imported_names(text, None) == set()

    _write_tree(repo, {"backend/tests/test_unrelated.py": f"{text}\n\ndef test_u():\n    pass\n"})
    assert "tests/test_unrelated.py" not in _pick(repo, [f"{SRC}/schemas.py"]).tests


@pytest.mark.parametrize(
    "text",
    [
        "mock.patch('meho_backplane.schemas.S')\n",
        "mock.patch('meho_backplane.' 'schemas.S')\n",
        "mock.patch(f'meho_backplane.schemas.{X}')\n",
        "import meho_backplane\nX = meho_backplane.schemas.S()\n",
        "def f(x: 'meho_backplane.schemas.S') -> None: ...\n",
        "from meho_backplane.schemas import S\n",
        "from meho_backplane import schemas\n",
        "def f():\n    import meho_backplane.schemas as s\n",
    ],
)
def test_a_module_named_in_code_is_an_import(repo: Path, text: str) -> None:
    _write_tree(repo, {"backend/tests/test_unrelated.py": f"{text}\n\ndef test_u():\n    pass\n"})

    assert "tests/test_unrelated.py" in _pick(repo, [f"{SRC}/schemas.py"]).tests


def test_a_file_that_python_cannot_read_counts_as_importing_everything() -> None:
    assert connector_select.imported_names("def (:\n", None) is None


# --- pick: files that are not Python (the record of read files) ----------------

TEMPLATE = f"{SRC}/templates/page.html"
DURATIONS = "backend/tests/_unit_shard_durations.json"
RECORD_HEAD = "test map from 2026-11-02 (commit abc1234)"


def _map_with_reads(reads: dict[str, list[str]]) -> dict[str, Any]:
    """The fake map, with one record of read files from the one worker of the shard."""
    record = {"junit": "pytest-coverage-junit-1.xml", "worker": "gw0", "reads": reads}
    return test_map.build_map(CONTEXTS, [_shard(ITEMS)], "abc1234def", NOW, [record])


def _save_map(repo: Path, result: dict[str, Any]) -> None:
    (repo / "map.json").write_text(json.dumps(result), encoding="utf-8")


@pytest.mark.parametrize("path", [DURATIONS, "backend/tests/_integration_shard_durations.json"])
def test_timing_file_alone_picks_nothing(repo: Path, path: str) -> None:
    """Rule 1: a timing file never forces the full suite. The other files decide."""
    alone = _pick(repo, [path])
    assert alone.tests == [CONTRACT]
    assert alone.line == f"{RECORD_HEAD}: 1 of 10 tests"

    with_source = _pick(repo, [path, f"{SRC}/core.py"])
    assert with_source.tests == [CONTRACT, "tests/test_core.py::test_core"]


def test_template_with_a_record_picks_the_tests_that_read_it(repo: Path) -> None:
    _save_map(
        repo,
        _map_with_reads(
            {
                TEMPLATE: ["tests/test_service.py::TestService::test_run"],
                f"{SRC}/templates/other.html": ["tests/test_core.py::test_core"],
            }
        ),
    )

    picked = _pick(repo, [TEMPLATE])

    assert picked.tests == [CONTRACT, "tests/test_service.py::TestService::test_run"]
    assert picked.line == f"{RECORD_HEAD}: 3 of 10 tests"


def test_template_with_no_record_means_the_full_suite(repo: Path) -> None:
    _save_map(
        repo, _map_with_reads({f"{SRC}/templates/other.html": ["tests/test_core.py::test_core"]})
    )

    picked = _pick(repo, [TEMPLATE])

    assert picked.tests == []
    assert picked.line == f"full suite: the test map has no record of {TEMPLATE}"


def test_map_without_a_record_of_read_files_means_the_full_suite(repo: Path) -> None:
    """A map of an older night, or one whose record was not complete."""
    picked = _pick(repo, [TEMPLATE])

    assert picked.tests == []
    assert picked.line == (
        f"full suite: the test map has no record of the files tests read ({TEMPLATE})"
    )


def test_data_file_with_a_record_picks_the_tests_and_test_files_that_read_it(
    repo: Path,
) -> None:
    """A snapshot under backend/tests/ is data, not a test helper."""
    snapshot = "backend/tests/snapshots/table.yaml"
    _save_map(
        repo,
        _map_with_reads(
            {
                snapshot: [
                    "tests/test_core.py::test_core",
                    # Read while pytest collected the file (a parametrize list).
                    "tests/test_unrelated.py",
                    # Integration tests run in another job: left out of the map.
                    "tests/integration/test_int.py::test_i",
                    "tests/integration/test_int.py",
                ]
            }
        ),
    )

    picked = _pick(repo, [snapshot])

    assert picked.tests == [CONTRACT, "tests/test_unrelated.py", "tests/test_core.py::test_core"]
    assert picked.line == f"{RECORD_HEAD}: 5 of 10 tests"


def test_file_read_outside_a_test_means_the_full_suite(repo: Path) -> None:
    """Other code read it outside a test (at import): the record cannot say who needs it."""
    data = f"{SRC}/policies/default.yaml"
    _save_map(repo, _map_with_reads({data: ["tests/test_core.py::test_core", ""]}))

    picked = _pick(repo, [data])

    assert picked.tests == []
    assert picked.line == f"full suite: {data} is read outside a test"


@pytest.mark.parametrize(
    ("key", "names"),
    [
        # A conftest.py fixture listed a folder above the file for many tests.
        ("backend/src/", "backend/src/"),
        (f"{SRC}/templates/", f"{SRC}/templates/"),
        # A helper started a program on a folder above the file.
        ("backend/src/**", "backend/src/**"),
    ],
)
def test_folder_with_an_unknown_reader_means_the_full_suite(
    repo: Path, key: str, names: str
) -> None:
    _save_map(
        repo,
        _map_with_reads(
            {TEMPLATE: ["tests/test_core.py::test_core"], key: ["", "tests/test_a.py"]}
        ),
    )

    picked = _pick(repo, [TEMPLATE])

    assert picked.tests == []
    assert picked.line == f"full suite: {names} is read outside a test ({TEMPLATE})"


def test_test_that_started_a_program_is_in_every_pick_of_a_file_that_is_not_python(
    repo: Path,
) -> None:
    """A program can open the file by itself: the record cannot see that read."""
    _save_map(
        repo,
        _map_with_reads(
            {
                # test_core opens the JSON file; test_api runs a script that opens it too.
                "backend/data.json": ["tests/test_core.py::test_core"],
                test_map.PROGRAMS: ["tests/test_api.py::test_api", "tests/test_unrelated.py"],
            }
        ),
    )

    picked = _pick(repo, ["backend/data.json"])

    assert picked.tests == [
        CONTRACT,
        "tests/test_unrelated.py",
        "tests/test_api.py::test_api",
        "tests/test_core.py::test_core",
    ]
    # A Python source file is judged by coverage, which sees the program's code.
    assert _pick(repo, [f"{SRC}/core.py"]).tests == [CONTRACT, "tests/test_core.py::test_core"]


def test_programs_key_is_the_same_in_the_recorder_and_the_picker() -> None:
    assert test_map.PROGRAMS == test_map_reads.PROGRAMS


def test_listed_folder_and_program_folder_add_their_tests(repo: Path) -> None:
    _save_map(
        repo,
        _map_with_reads(
            {
                TEMPLATE: ["tests/test_core.py::test_core"],
                # A test listed the folder of the template (Path.glob).
                f"{SRC}/templates/": ["tests/test_unrelated.py::test_u"],
                # A test started a program on a folder above it.
                "backend/src/**": ["tests/test_api.py::test_api"],
                # Neither the folder of the template nor above it.
                f"{SRC}/templates/sub/": ["tests/test_service.py::TestService::test_run"],
                "deploy/**": ["tests/test_schemas_direct.py::test_s"],
            }
        ),
    )

    picked = _pick(repo, [TEMPLATE])

    assert picked.tests == [
        CONTRACT,
        "tests/test_api.py::test_api",
        "tests/test_core.py::test_core",
        "tests/test_unrelated.py::test_u",
    ]


def test_file_outside_backend_with_a_record_picks_the_tests_that_read_it(repo: Path) -> None:
    """Rule 2: a Go file of the CLI is judged by the record."""
    go_file = "cli/internal/cmd/sessions/secretcheck.go"
    _save_map(repo, _map_with_reads({go_file: ["tests/test_core.py::test_core"]}))

    picked = _pick(repo, [go_file])

    assert picked.tests == [CONTRACT, "tests/test_core.py::test_core"]


def test_workflow_means_the_full_suite_also_with_a_record(repo: Path) -> None:
    """A workflow runs the tests: a change of its pytest command can change every test."""
    workflow = ".github/workflows/ci.yml"
    _save_map(repo, _map_with_reads({workflow: ["tests/test_unrelated.py::test_u"]}))

    picked = _pick(repo, [f"{SRC}/core.py", workflow])

    assert picked.tests == []
    assert picked.line == f"full suite: a workflow changed ({workflow})"


def test_cli_file_with_no_record_picks_only_the_tests_that_listed_its_folder(
    repo: Path,
) -> None:
    """No unit test starts a program in cli/, so no record means no test read it."""
    _save_map(
        repo,
        _map_with_reads(
            {
                "cli/internal/cmd/x.go": ["tests/test_core.py::test_core"],
                "cli/internal/cmd/": ["tests/test_unrelated.py::test_u"],
            }
        ),
    )

    new_in_listed_folder = _pick(repo, ["cli/internal/cmd/new.go"])
    assert new_in_listed_folder.tests == [CONTRACT, "tests/test_unrelated.py::test_u"]


def test_cli_file_in_a_new_folder_picks_the_tests_that_listed_a_folder_above_it(
    repo: Path,
) -> None:
    """A test that walks all of cli/ lists cli/: a file in a new folder below can change it."""
    _save_map(
        repo,
        _map_with_reads(
            {
                "cli/": ["tests/test_core.py::test_core"],
                "cli/internal/cmd/": ["tests/test_unrelated.py::test_u"],
            }
        ),
    )

    picked = _pick(repo, ["cli/internal/cmd/newcmd/sub/cmd.go"])

    assert picked.tests == [
        CONTRACT,
        "tests/test_core.py::test_core",
        "tests/test_unrelated.py::test_u",
    ]


def test_cli_file_with_no_record_of_it_or_a_folder_above_it_means_the_full_suite(
    repo: Path,
) -> None:
    _save_map(repo, _map_with_reads({"cli/internal/cmd/x.go": ["tests/test_core.py::test_core"]}))

    picked = _pick(repo, ["cli/new/sub/file.go"])

    assert picked.tests == []
    assert picked.line == (
        "full suite: the test map has no record of cli/new/sub/file.go or a folder above it"
    )


def test_file_outside_cli_with_no_record_means_the_full_suite(repo: Path) -> None:
    _save_map(repo, _map_with_reads({"deploy/values.yaml": ["tests/test_core.py::test_core"]}))

    picked = _pick(repo, ["deploy/other.yaml"])

    assert picked.line == "full suite: the test map has no record of deploy/other.yaml"


def test_build_map_merges_the_records_of_all_workers() -> None:
    shard = _shard(
        ITEMS,
        workers={"gw0": ITEMS[:5], "gw1": ITEMS[5:]},
    )
    records = [
        {
            "junit": shard.name,
            "worker": "gw0",
            "reads": {TEMPLATE: ["tests/test_core.py::test_core"]},
        },
        {
            "junit": shard.name,
            "worker": "gw1",
            "reads": {
                TEMPLATE: ["tests/test_unrelated.py::test_u", "tests/test_api.py", ""],
                "cli/": ["tests/test_unrelated.py::test_u"],
            },
        },
    ]

    result = test_map.build_map(CONTEXTS, [shard], "abc", NOW, records)

    tests = [test for test, _count in result["tests"]]
    core = tests.index("tests/test_core.py::test_core")
    unrelated = tests.index("tests/test_unrelated.py::test_u")
    assert result["reads"] == {
        "cli/": [unrelated],
        TEMPLATE: [*sorted([core, unrelated]), "tests/test_api.py", ""],
    }
    assert "reads_missing" not in result


def test_build_map_keeps_no_record_when_a_worker_wrote_none() -> None:
    """A worker crashed after it saved its coverage: its reads are not known."""
    shard = _shard(ITEMS, workers={"gw0": ITEMS[:5], "gw1": ITEMS[5:]})
    record = {"junit": shard.name, "worker": "gw0", "reads": {TEMPLATE: []}}

    result = test_map.build_map(CONTEXTS, [shard], "abc", NOW, [record])

    assert "reads" not in result
    assert result["reads_missing"] == (
        "pytest-coverage-junit-1.xml: worker gw1 wrote no record of the files its tests read"
    )
    assert result["files"], "the map of the Python files is still made"


def test_build_command_reads_the_records(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    from coverage import CoverageData

    _write_tree(tmp_path, {"tests/__init__.py": "", "tests/test_core.py": ""})
    data = CoverageData(str(tmp_path / ".coverage"))
    data.set_context("tests.test_core.test_core")
    data.add_lines({"src/meho_backplane/core.py": [1]})
    data.write()
    junit = tmp_path / "pytest-coverage-junit-1.xml"
    junit.write_text(
        f'<testsuites><testsuite><testcase classname="tests.test_core" name="test_core">'
        f"{_GW0}</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    reads = tmp_path / "test-map-reads"
    reads.mkdir()
    (reads / "reads.host.1.ab.json").write_text(
        json.dumps(
            {
                "junit": junit.name,
                "worker": "gw0",
                "reads": {TEMPLATE: ["tests/test_core.py::test_core"]},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "unit-test-map.json"
    args = ["build", "--data", str(tmp_path / ".coverage"), "--commit", "abc", "--out", str(out)]
    args += ["--backend-root", str(tmp_path), "--reads", str(reads), str(junit)]

    assert test_map._main(args) == 0

    assert json.loads(out.read_text(encoding="utf-8"))["reads"] == {TEMPLATE: [0]}
    assert "record of read files: 1 files and folders" in capfd.readouterr().out


@pytest.mark.parametrize(
    "broken",
    [
        '{"junit": "pytest-coverage-junit-1.xml", "reads":',
        "{}",
        '{"junit": "pytest-coverage-junit-1.xml", "worker": "gw0",'
        ' "reads": {"backend/data.json": null}}',
        '{"junit": "pytest-coverage-junit-1.xml", "worker": "gw0",'
        ' "reads": {"backend/data.json": ["tests/test_core.py", 3]}}',
    ],
)
def test_build_command_keeps_the_map_when_a_record_is_broken(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], repo: Path, broken: str
) -> None:
    """A cut-off record, or one whose readers are not lists of strings, counts as no record.

    The map of the Python files is made; a template or data file means the full suite.
    """
    from coverage import CoverageData

    _write_tree(tmp_path, {"tests/__init__.py": "", "tests/test_core.py": ""})
    data = CoverageData(str(tmp_path / ".coverage"))
    data.set_context("tests.test_core.test_core")
    data.add_lines({"src/meho_backplane/core.py": [1]})
    data.write()
    junit = tmp_path / "pytest-coverage-junit-1.xml"
    junit.write_text(
        f'<testsuites><testsuite><testcase classname="tests.test_core" name="test_core">'
        f"{_GW0}</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    reads = tmp_path / "test-map-reads"
    reads.mkdir()
    (reads / "reads.a.json").write_text(
        json.dumps(
            {
                "junit": junit.name,
                "worker": "gw0",
                "reads": {TEMPLATE: ["tests/test_core.py::test_core"]},
            }
        ),
        encoding="utf-8",
    )
    (reads / "reads.b.json").write_text(broken, encoding="utf-8")
    out = tmp_path / "unit-test-map.json"
    args = ["build", "--data", str(tmp_path / ".coverage"), "--commit", "abc", "--out", str(out)]
    args += ["--backend-root", str(tmp_path), "--reads", str(reads), str(junit)]

    assert test_map._main(args) == 0

    result = json.loads(out.read_text(encoding="utf-8"))
    assert "reads" not in result
    assert result["reads_missing"] == "the record reads.b.json is broken or cut off"
    assert result["files"] == {"backend/src/meho_backplane/core.py": [0]}
    assert "no record of read files: the record reads.b.json" in capfd.readouterr().out
    result["made_at"] = "2026-11-02T00:00:00Z"
    _save_map(repo, result)
    assert _pick(repo, [TEMPLATE]).line == (
        f"full suite: the test map has no record of the files tests read ({TEMPLATE})"
    )
    assert _pick(repo, ["backend/data.json"]).line == (
        "full suite: the test map has no record of the files tests read (backend/data.json)"
    )


def test_new_source_file_that_nothing_imports_means_the_full_suite(repo: Path) -> None:
    _write_tree(repo, {f"{SRC}/new.py": "Z = 3\n"})

    picked = _pick(repo, [f"{SRC}/new.py"])

    assert picked.line == (
        f"full suite: the test map does not know {SRC}/new.py and no file imports it"
    )


def test_new_source_file_picks_the_tests_of_the_files_that_import_it(repo: Path) -> None:
    _write_tree(
        repo,
        {
            f"{SRC}/new.py": "Z = 3\n",
            f"{SRC}/core.py": "from meho_backplane.new import Z\n",
            "backend/tests/test_new.py": (
                "from meho_backplane import new\n\n\ndef test_n():\n    pass\n"
            ),
        },
    )

    picked = _pick(repo, [f"{SRC}/new.py", f"{SRC}/core.py", "backend/tests/test_new.py"])

    assert picked.line.startswith("test map from 2026-11-02")
    assert "tests/test_new.py" in picked.tests
    assert "tests/test_core.py::test_core" in picked.tests
    assert "test_unrelated" not in str(picked.tests)


def test_new_source_file_that_a_unit_conftest_imports_means_the_full_suite(repo: Path) -> None:
    _write_tree(
        repo,
        {
            f"{SRC}/new.py": "Z = 3\n",
            "backend/tests/conftest.py": "import meho_backplane.new\n",
        },
    )

    picked = _pick(repo, [f"{SRC}/new.py"])

    assert picked.line == f"full suite: backend/tests/conftest.py imports {SRC}/new.py"


def test_deleted_source_file_the_map_does_not_know_means_the_full_suite(repo: Path) -> None:
    picked = _pick(repo, [f"{SRC}/gone.py"])

    assert picked.line == f"full suite: the test map does not know {SRC}/gone.py"


def test_changed_test_file_picks_its_own_tests(repo: Path) -> None:
    _write_tree(repo, {"backend/tests/test_new.py": "def test_a():\n    pass\n"})

    picked = _pick(repo, ["backend/tests/test_unrelated.py", "backend/tests/test_new.py"])

    assert picked.tests == [CONTRACT, "tests/test_new.py", "tests/test_unrelated.py"]
    # The new file is not in the map: its test functions are counted.
    assert picked.line.endswith(": 3 of 10 tests")


def test_new_test_file_counts_its_parameter_cases(repo: Path) -> None:
    cases = ", ".join(str(n) for n in range(12_500))
    _write_tree(
        repo,
        {
            "backend/tests/test_big.py": (
                f"import pytest\n\n\n@pytest.mark.parametrize('n', [{cases}])\n"
                "def test_n(n):\n    pass\n"
            )
        },
    )

    picked = _pick(repo, ["backend/tests/test_big.py"])

    assert picked.tests == []
    assert picked.line == "full suite: the test map picked 12,501 tests, the limit is 11,999"


def test_changed_test_file_counts_its_new_cases_and_keeps_the_map_count_otherwise(
    repo: Path,
) -> None:
    """The map says ``test_core`` runs 3 items. The pull request changes the file."""
    core = repo / "backend/tests/test_core.py"
    core.write_text(
        "import pytest\n\nCASES = [1, 2, 3, 4]\n"
        "_BOTH = pytest.mark.parametrize('m', (0, 1), ids=['a', 'b'])\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\n@_BOTH\n@pytest.mark.usefixtures('x')\n"
        "def test_core(n, m):\n    pass\n\n\n"
        "class Base:\n    def test_base(self):\n        pass\n\n\n"
        "@pytest.mark.parametrize('k', [5, pytest.param(6), 7])\nclass TestCore(Base):\n"
        "    def test_one(self):\n        pass\n\n    def test_base(self):\n        pass\n",
        encoding="utf-8",
    )
    # 4 x 2 cases, plus 2 methods x 3 cases of the class, plus the contract test.
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 15 of 10 tests")

    # Fewer tests in the file than the map says: a conftest fixture may multiply
    # them, so the map's count stays.
    core.write_text("def test_core():\n    pass\n", encoding="utf-8")
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 4 of 10 tests")

    # Not changed by the pull request: the map's count, whatever the file says.
    core.write_text("def test_core():\n    pass\n\n\ndef test_x():\n    pass\n", encoding="utf-8")
    assert _pick(repo, [f"{SRC}/core.py"]).line.endswith(": 4 of 10 tests")


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (
            "@pytest.mark.parametrize('n', range(3))\ndef test_n(n):\n    pass\n",
            "a parametrize list that is not written out",
        ),
        (
            "CASES = [1]\nCASES += [2]\n\n\n@pytest.mark.parametrize('n', CASES)\n"
            "def test_n(n):\n    pass\n",
            "a parametrize list that is not written out",
        ),
        (
            "from tests._helpers import CASES\n\npytestmark = CASES\n\n\ndef test_n(n):\n"
            "    pass\n",
            "the decorator CASES comes from another file",
        ),
        (
            "pytestmark = []\npytestmark.append(pytest.mark.parametrize('n', [1, 2]))\n\n\n"
            "def test_n(n):\n    pass\n",
            "pytestmark is not one plain assignment at module level",
        ),
        (
            "class TestN:\n    pytestmark = pytest.mark.parametrize('n', [1, 2])\n\n"
            "    def test_n(self, n):\n        pass\n",
            "pytestmark is not one plain assignment at module level",
        ),
        (
            "from tests._helpers import CASES\n\n\n@CASES\ndef test_n(n):\n    pass\n",
            "the decorator CASES comes from another file",
        ),
        (
            "_MARKS = [pytest.mark.parametrize('n', [1, 2])]\n\n\n@_MARKS[0]\ndef test_n(n):\n"
            "    pass\n",
            "a decorator that may hold a parametrize mark",
        ),
        (
            "@pytest.fixture(params=range(2))\ndef n(request):\n    return request.param\n\n\n"
            "def test_n(n):\n    pass\n",
            "a fixture params list that is not written out",
        ),
        (
            "def pytest_generate_tests(metafunc):\n    pass\n\n\ndef test_n():\n    pass\n",
            "pytest_generate_tests",
        ),
        (
            "from tests._helpers import Cases\n\n\nclass TestN(Cases):\n    pass\n",
            "the test class TestN has a base from another file",
        ),
    ],
)
def test_uncertain_count_of_a_changed_test_file_is_twice_the_count_of_the_map(
    repo: Path, source: str, reason: str
) -> None:
    text = "import pytest\n\n\n" + source
    _write_tree(repo, {"backend/tests/test_core.py": text})

    picked = _pick(repo, ["backend/tests/test_core.py"])

    assert picked.tests == [CONTRACT, "tests/test_core.py"]
    # The map says 3 tests: 2 x 3, plus the contract test.
    assert picked.line.endswith(": 7 of 10 tests")

    # The map does not know a new file, so there is no count to use.
    _write_tree(repo, {"backend/tests/test_new.py": text})
    picked = _pick(repo, ["backend/tests/test_new.py", "backend/tests/test_core.py"])
    assert picked.tests == []
    assert picked.line == f"full suite: cannot count the tests of tests/test_new.py ({reason})"


def test_pytestmark_with_parametrize_counts_its_cases(repo: Path) -> None:
    """A parametrize mark in ``pytestmark`` applies to every test of the file."""
    core = repo / "backend/tests/test_core.py"
    core.write_text(
        "import pytest\n\npytestmark = [pytest.mark.usefixtures('x'), "
        "pytest.mark.parametrize('n', [1, 2])]\n\n\n"
        "def test_core(n):\n    pass\n\n\n"
        "@pytest.mark.parametrize('m', [0, 1, 2])\ndef test_more(n, m):\n    pass\n",
        encoding="utf-8",
    )
    # 2 cases of test_core, 2 x 3 of test_more, plus the contract test.
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 9 of 10 tests")

    # The mark stored in a module-level name: 12,500 cases, counted in full.
    cases = ", ".join(str(n) for n in range(12_500))
    core.write_text(
        f"import pytest\n\nCASES = pytest.mark.parametrize('n', [{cases}])\npytestmark = CASES\n"
        "\n\ndef test_core(n):\n    pass\n",
        encoding="utf-8",
    )
    picked = _pick(repo, ["backend/tests/test_core.py"])

    assert picked.tests == []
    assert picked.line == "full suite: the test map picked 12,501 tests, the limit is 11,999"


def test_fixture_with_params_multiplies_the_count(repo: Path) -> None:
    """A fixture with ``params`` counts as if every test of the file used it."""
    core = repo / "backend/tests/test_core.py"
    core.write_text(
        "import pytest\n\n\n@pytest.fixture(params=[1, 2])\ndef n(request):\n"
        "    return request.param\n\n\ndef test_core(n):\n    pass\n\n\n"
        "def test_other():\n    pass\n",
        encoding="utf-8",
    )
    # 2 tests x 2 params, plus the contract test.
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 5 of 10 tests")

    # The map says 3 items; a parametrized fixture in a conftest.py above the
    # file multiplies the file's own count: 1 test x 3 params here.
    cases = ", ".join(str(n) for n in range(4000))
    _write_tree(
        repo,
        {
            "backend/tests/conftest.py": (
                "import pytest\n\nPARAMS = [1, 2, 3]\n\n\n@pytest.fixture(params=PARAMS)\n"
                "def shared(request):\n    return request.param\n"
            ),
            "backend/tests/test_core.py": "def test_core(shared):\n    pass\n",
        },
    )
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 4 of 10 tests")

    # The test grows to 4,000 cases: pytest collects 12,000, so the full suite runs.
    core.write_text(
        f"import pytest\n\n\n@pytest.mark.parametrize('n', [{cases}])\n"
        "def test_core(shared, n):\n    pass\n",
        encoding="utf-8",
    )
    picked = _pick(repo, ["backend/tests/test_core.py"])

    assert picked.tests == []
    assert picked.line == "full suite: the test map picked 12,001 tests, the limit is 11,999"

    # Every conftest.py above the file counts: 3 x 2 params for a file in a subfolder.
    _write_tree(
        repo,
        {
            "backend/tests/sub/conftest.py": (
                "import pytest\n\n\n@pytest.fixture(params=(True, False))\ndef flag(request):\n"
                "    return request.param\n"
            ),
            "backend/tests/sub/test_deep.py": "def test_deep(shared, flag):\n    pass\n",
        },
    )
    assert _pick(repo, ["backend/tests/sub/test_deep.py"]).line.endswith(": 7 of 10 tests")


def test_empty_list_counts_as_one_item(repo: Path) -> None:
    """pytest collects one skipped test for an empty params or parametrize list.

    The count of a file must not fall to zero because of a fixture that no
    test uses: that would hide a file with thousands of tests from the limit.
    """
    core = repo / "backend/tests/test_core.py"
    core.write_text(
        "import pytest\n\n\n@pytest.fixture(params=[])\ndef unused(request):\n"
        "    return request.param\n\n\n@pytest.mark.parametrize('n', [])\ndef test_core(n):\n"
        "    pass\n\n\ndef test_a():\n    pass\n\n\ndef test_b():\n    pass\n\n\n"
        "def test_c():\n    pass\n",
        encoding="utf-8",
    )
    # 4 tests x 1 (more than the 3 the map says), plus the contract test.
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 5 of 10 tests")

    # The unused fixture does not hide 12,500 cases from the limit.
    cases = ", ".join(str(n) for n in range(12_500))
    core.write_text(
        "import pytest\n\n\n@pytest.fixture(params=[])\ndef unused(request):\n"
        f"    return request.param\n\n\n@pytest.mark.parametrize('n', [{cases}])\n"
        "def test_core(n):\n    pass\n",
        encoding="utf-8",
    )
    picked = _pick(repo, ["backend/tests/test_core.py"])

    assert picked.tests == []
    assert picked.line == "full suite: the test map picked 12,501 tests, the limit is 11,999"

    # The same for such a fixture in a conftest.py above the file.
    _write_tree(
        repo,
        {
            "backend/tests/conftest.py": (
                "import pytest\n\n\n@pytest.fixture(params=[])\ndef unused(request):\n"
                "    return request.param\n"
            ),
            "backend/tests/test_core.py": (
                "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n\n\n"
                "def test_c():\n    pass\n\n\ndef test_d():\n    pass\n"
            ),
        },
    )
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 5 of 10 tests")


@pytest.mark.parametrize(
    ("conftest", "reason"),
    [
        (
            "@pytest.fixture(params=range(3))\ndef shared(request):\n    return request.param\n",
            "a fixture params list that is not written out in tests/conftest.py",
        ),
        (
            "def pytest_generate_tests(metafunc):\n    pass\n",
            "pytest_generate_tests in tests/conftest.py",
        ),
        (
            "pytest_plugins = ['tests._helpers']\n",
            "pytest_plugins in tests/conftest.py",
        ),
    ],
)
def test_uncertain_conftest_means_the_full_suite_for_a_new_test_file(
    repo: Path, conftest: str, reason: str
) -> None:
    _write_tree(
        repo,
        {
            "backend/tests/conftest.py": "import pytest\n\n\n" + conftest,
            "backend/tests/test_new.py": "def test_n():\n    pass\n",
        },
    )

    picked = _pick(repo, ["backend/tests/test_new.py"])

    assert picked.tests == []
    assert picked.line == f"full suite: cannot count the tests of tests/test_new.py ({reason})"

    # A changed file that the map knows counts twice the map's count: 2 x 3 + 1.
    assert _pick(repo, ["backend/tests/test_core.py"]).line.endswith(": 7 of 10 tests")

    # A test id from the map keeps the map's count: the conftest is not read.
    assert _pick(repo, [f"{SRC}/core.py"]).line.endswith(": 4 of 10 tests")


def test_other_suites_and_deleted_test_files_pick_nothing(repo: Path) -> None:
    picked = _pick(
        repo,
        [
            "backend/tests/integration/test_int.py",
            "backend/tests/migrations/test_m.py",
            "backend/tests/test_gone.py",
        ],
    )

    assert picked.tests == [CONTRACT]


def test_renamed_test_picks_its_whole_file(repo: Path) -> None:
    """The map names a test the file no longer has: pytest must not get its id."""
    (repo / "backend/tests/test_service.py").write_text(
        "class TestService:\n    def test_new(self):\n        pass\n", encoding="utf-8"
    )

    picked = _pick(repo, [f"{SRC}/service.py"])

    assert picked.tests == [CONTRACT, "tests/test_service.py"]


def test_inherited_test_in_the_same_file_keeps_its_id(repo: Path) -> None:
    (repo / "backend/tests/test_service.py").write_text(
        "class Base:\n    def test_run(self):\n        pass\n\n\n"
        "class TestService(Base):\n    pass\n",
        encoding="utf-8",
    )

    picked = _pick(repo, [f"{SRC}/service.py"])

    assert picked.tests == [CONTRACT, "tests/test_service.py::TestService::test_run"]


def test_test_of_a_deleted_test_file_is_dropped(repo: Path) -> None:
    (repo / "backend/tests/test_core.py").unlink()

    picked = _pick(repo, [f"{SRC}/core.py"])

    assert picked.tests == [CONTRACT]


def _move(repo: Path, old: str, new: str) -> None:
    (repo / "backend" / new).parent.mkdir(parents=True, exist_ok=True)
    (repo / "backend" / old).rename(repo / "backend" / new)


def test_moved_test_file_keeps_its_tests_on_the_new_path(repo: Path) -> None:
    _move(repo, "tests/test_core.py", "tests/cross/test_core.py")

    picked = _pick(repo, [f"{SRC}/core.py"])

    assert picked.tests == [CONTRACT, "tests/cross/test_core.py::test_core"]
    assert picked.line == "test map from 2026-11-02 (commit abc1234): 4 of 10 tests"


def test_data_file_whose_reading_test_file_moved_picks_it_on_the_new_path(repo: Path) -> None:
    """The record of read files names the whole test file: it follows the move too."""
    data = "backend/data.json"
    _save_map(repo, _map_with_reads({data: ["tests/test_core.py"]}))
    _move(repo, "tests/test_core.py", "tests/cross/test_core.py")

    picked = _pick(repo, [data])

    assert picked.tests == ["tests/cross/test_core.py", CONTRACT]


def test_moved_test_file_whose_name_is_twice_in_the_tree_is_dropped(repo: Path) -> None:
    _move(repo, "tests/test_core.py", "tests/cross/test_core.py")
    _write_tree(repo, {"backend/tests/other/test_core.py": "def test_core():\n    pass\n"})

    picked = _pick(repo, [f"{SRC}/core.py"])

    assert picked.tests == [CONTRACT]


def test_reader_in_the_record_whose_name_is_twice_in_the_tree_is_dropped(repo: Path) -> None:
    """The reader whose name is twice is dropped; the one moved once still follows."""
    data = "backend/data.json"
    _save_map(repo, _map_with_reads({data: ["tests/test_core.py", "tests/test_unrelated.py"]}))
    _move(repo, "tests/test_core.py", "tests/cross/test_core.py")
    _move(repo, "tests/test_unrelated.py", "tests/cross/test_unrelated.py")
    _write_tree(repo, {"backend/tests/other/test_unrelated.py": "def test_u():\n    pass\n"})

    picked = _pick(repo, [data])

    assert picked.tests == ["tests/cross/test_core.py", CONTRACT]


def test_test_file_moved_to_another_suite_is_dropped(repo: Path) -> None:
    _move(repo, "tests/test_core.py", "tests/integration/test_core.py")

    picked = _pick(repo, [f"{SRC}/core.py"])

    assert picked.tests == [CONTRACT]


def test_unit_test_file_names_are_unique() -> None:
    """The picker follows a moved test file by its name, so each name is used once."""
    names: dict[str, list[str]] = {}
    for rel in test_map.unit_test_files(BACKEND_DIR):
        names.setdefault(Path(rel).name, []).append(rel)

    assert {name: paths for name, paths in names.items() if len(paths) > 1} == {}


def test_the_limits_of_a_picked_run() -> None:
    """Each job stays as long as one picked job was, and 6 jobs is the full suite's number."""
    assert (test_map.ITEMS_PER_SHARD, test_map.MAX_SHARDS) == (2000, 6)


@pytest.mark.parametrize(
    ("count", "shards"),
    [(2, 1), (1_999, 1), (2_000, 1), (2_001, 2), (4_000, 2), (11_999, 6), (12_000, 0)],
)
def test_the_number_of_jobs_follows_the_picked_tests(repo: Path, count: int, shards: int) -> None:
    # One case less than the count: the contract test is always there.
    cases = ", ".join(str(n) for n in range(count - 1))
    source = (
        f"import pytest\n\n\n@pytest.mark.parametrize('n', [{cases}])\ndef test_n(n):\n    pass\n"
    )
    _write_tree(repo, {"backend/tests/test_big.py": source})

    picked = _pick(repo, ["backend/tests/test_big.py"])

    assert picked.shards == shards
    if shards:
        assert picked.line.endswith(f": {count:,} of 10 tests")
        assert picked.tests == ["tests/test_big.py", CONTRACT]
    else:
        assert picked.tests == []
        assert picked.line == "full suite: the test map picked 12,000 tests, the limit is 11,999"


def test_old_map_means_the_full_suite(repo: Path) -> None:
    assert _pick(repo, [f"{SRC}/core.py"], NOW + timedelta(days=6, hours=23)).tests
    picked = _pick(repo, [f"{SRC}/core.py"], NOW + timedelta(days=7, minutes=1))

    assert picked.line == "full suite: the test map is older than 7 days (made 2026-11-02)"


def test_map_older_than_two_days_gives_a_warning(repo: Path) -> None:
    fresh = _pick(repo, [f"{SRC}/core.py"], NOW + timedelta(days=2))
    assert fresh.tests
    assert fresh.warning == ""

    old = _pick(repo, [f"{SRC}/core.py"], NOW + timedelta(days=2, minutes=1))
    assert old.tests, "the map is still used"
    assert old.warning == (
        "the test map is older than 2 days (made 2026-11-02):"
        " the nightly run made no new map since then"
    )
    full = _pick(repo, ["backend/alembic/versions/0002_y.py"], NOW + timedelta(days=3))
    assert full.line.startswith("full suite: a migration changed")
    assert full.warning == old.warning, "also a full run says that the map is old"


def test_too_old_map_gives_only_the_full_suite_line(repo: Path) -> None:
    picked = _pick(repo, [f"{SRC}/core.py"], NOW + timedelta(days=8))

    assert picked.line.startswith("full suite: the test map is older than 7 days")
    assert picked.warning == ""


def test_pick_command_writes_the_warning_of_an_old_map(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(test_map, "datetime", _FrozenDatetime)
    warning = repo / "warning.txt"
    args = [
        "pick", "--map", str(repo / "map.json"), "--out", str(repo / "selection.txt"),
        "--warning-out", str(warning), "--repo-root", str(repo),
    ]  # fmt: skip

    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SRC}/core.py\n"))
    assert test_map._main(args) == 0
    assert not warning.exists(), "the map of the frozen day is one hour old"

    (repo / "map.json").write_text(json.dumps(_map(NOW - timedelta(days=3))), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SRC}/core.py\n"))
    assert test_map._main(args) == 0
    assert warning.read_text(encoding="utf-8").startswith("the test map is older than 2 days")
    assert capfd.readouterr().out.count("\n") == 2, "stdout keeps one line per run"


def test_no_map_or_another_format_means_the_full_suite(repo: Path) -> None:
    assert test_map.pick([f"{SRC}/core.py"], repo / "missing.json", repo, NOW).line == (
        "full suite: no test map"
    )
    (repo / "map.json").write_text(json.dumps({"format": 99}), encoding="utf-8")

    assert _pick(repo, [f"{SRC}/core.py"]).line == ("full suite: the test map has format 99, not 1")


def test_empty_diff_means_the_full_suite(repo: Path) -> None:
    assert _pick(repo, ["", "  "]).line == "full suite: no changed files"


def test_missing_contract_file_means_the_full_suite(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connector_select, "CONTRACT_TESTS", (CONTRACT, "tests/test_gone.py"))

    picked = _pick(repo, [f"{SRC}/core.py"])

    assert picked.line == "full suite: contract test files not found: tests/test_gone.py"


def test_pick_reads_the_artifact_zip(repo: Path) -> None:
    archive = repo / "map.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.write(repo / "map.json", test_map.MAP_FILE)

    picked = test_map.pick([f"{SRC}/core.py"], archive, repo, NOW)

    assert picked.tests == [CONTRACT, "tests/test_core.py::test_core"]


def test_pick_command_writes_the_list_only_for_a_selected_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(test_map, "datetime", _FrozenDatetime)
    out = repo / "selection.txt"
    shards = repo / "shards.txt"
    args = ["pick", "--map", str(repo / "map.json"), "--out", str(out), "--repo-root", str(repo)]
    args += ["--shards-out", str(shards)]

    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SRC}/core.py\n"))
    assert test_map._main(args) == 0
    assert out.read_text(encoding="utf-8") == f"{CONTRACT}\ntests/test_core.py::test_core\n"
    assert shards.read_text(encoding="utf-8") == "1\n"
    assert "test map from 2026-11-02" in capfd.readouterr().out

    out.unlink()
    shards.unlink()
    (repo / "map.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SRC}/core.py\n"))
    assert test_map._main(args) == 0
    assert not out.exists()
    assert not shards.exists()
    assert capfd.readouterr().out.startswith("full suite: the test map tool failed (")


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> _FrozenDatetime:
        return cls(2026, 11, 2, 4, 0, tzinfo=UTC)


# --- ci.yml -------------------------------------------------------------------


def _jobs() -> dict[str, Any]:
    workflow = cast("dict[str, Any]", yaml.safe_load(CI_YML.read_text(encoding="utf-8")))
    return cast("dict[str, Any]", workflow["jobs"])


def _step(job: str, *, step_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    for step in _jobs()[job]["steps"]:
        if (step_id and step.get("id") == step_id) or (name and step.get("name") == name):
            return cast("dict[str, Any]", step)
    raise AssertionError(f"step not found in job {job}")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _artifact(artifact_id: int, *, branch: str = "main", head_repo: int = 1) -> dict[str, Any]:
    """One entry of the GitHub "list artifacts" answer (repo id 1 is this repo)."""
    return {
        "id": artifact_id,
        "name": "unit-test-map",
        "expired": False,
        "workflow_run": {
            "head_branch": branch,
            "head_repository_id": head_repo,
            "repository_id": 1,
        },
    }


def _run_map_step(
    tmp_path: Path,
    event: str,
    changed: dict[str, str],
    artifacts: list[dict[str, Any]] | None = None,
    *,
    map_age: timedelta = timedelta(0),
    shards_text: str | None = None,
) -> tuple[str, str, Path, list[str]]:
    """Run the real step ``map`` of the ``changes`` job.

    A fake ``gh`` lists ``artifacts`` (default: one from a run of this repo
    on main) and applies the step's own ``--jq`` filter with the real ``jq``.
    Any download gives the zip of the fake map, made ``map_age`` ago.
    ``shards_text`` is what the tool writes as the number of jobs instead of
    the right number.
    Returns the step's stdout, the value of ``test_map``, the folder of the
    picked list and the ``gh`` calls. All outputs are in
    :func:`_map_outputs`.
    """
    repo = tmp_path / "repo"
    _write_tree(repo, TREE)
    for name in ("_unit_test_map.py", "_unit_connector_select.py"):
        shutil.copy(BACKEND_DIR / "tests" / name, repo / "backend" / "tests" / name)
    if shards_text is not None:
        tool = repo / "backend" / "tests" / "_unit_test_map.py"
        right = 'f"{picked.shards}\\n"'
        assert tool.read_text(encoding="utf-8").count(right) == 1
        tool.write_text(
            tool.read_text(encoding="utf-8").replace(right, repr(shards_text)), encoding="utf-8"
        )
    # The real tool reads the real contract set: make those files exist.
    _write_tree(repo, {f"backend/{name}": "" for name in connector_select.CONTRACT_TESTS})
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _write_tree(repo, changed)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")

    archive = tmp_path / "map.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(test_map.MAP_FILE, json.dumps(_map(datetime.now(UTC) - map_age)))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh-calls"
    listing = tmp_path / "artifacts.json"
    listing.write_text(
        json.dumps({"artifacts": [_artifact(4242)] if artifacts is None else artifacts}),
        encoding="utf-8",
    )
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'echo "$2" >> "{calls}"\n'
        'case "$2" in\n'
        f'  */zip) cat "{archive}" ;;\n'
        f'  *) [ "$3" = "--jq" ] && jq -r "$4" "{listing}" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    script = tmp_path / "step.sh"
    script.write_text(_step("changes", step_id="map")["run"], encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/local/bin",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "example/repo",
        "RUNNER_TEMP": str(runner_temp),
        "EVENT_NAME": event,
    }
    run = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    gh_calls = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    if event != "pull_request":
        assert not gh_calls, "no artifact lookup when the map is not needed"
    return run.stdout, outputs["test_map"], runner_temp / "unit-test-map", gh_calls


def _map_outputs(tmp_path: Path) -> dict[str, str]:
    """The outputs that the last :func:`_run_map_step` wrote."""
    text = (tmp_path / "github_output").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines())


def _run_report_step(tmp_path: Path, **env: str) -> tuple[str, str]:
    """Run the real step ``report`` of the ``changes`` job; return stdout and summary.

    ``env`` sets the step's inputs. The default is a pull request of a
    branch of this repo with a backend change that needs the unit shards,
    with no output of the step ``map`` and no upload.
    """
    script = tmp_path / "report.sh"
    script.write_text(_step("changes", step_id="report")["run"], encoding="utf-8")
    summary = tmp_path / "report_summary"
    summary.write_text("", encoding="utf-8")
    inputs = {
        "JOB_STATUS": "success",
        "SAME_REPO": "true",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "",
        "MAP_LINE": "",
        "OLD_MAP": "",
        "UPLOAD": "",
        **env,
    }
    run = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", str(script)],
        env={"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(summary), **inputs},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout, summary.read_text(encoding="utf-8")


def _report_after_map(tmp_path: Path, upload: str = "success") -> tuple[str, str]:
    """Run the step ``report`` with the outputs of the last :func:`_run_map_step`."""
    outputs = _map_outputs(tmp_path)
    return _run_report_step(
        tmp_path,
        TEST_MAP=outputs["test_map"],
        MAP_LINE=outputs["line"],
        OLD_MAP=outputs["old_map"],
        UPLOAD=upload if outputs["test_map"] == "true" else "skipped",
    )


needs_git = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("jq") is None, reason="git or jq not installed"
)


@needs_git
def test_ci_pull_request_with_a_schema_change_runs_the_picked_tests(tmp_path: Path) -> None:
    stdout, selected, folder, _calls = _run_map_step(
        tmp_path, "pull_request", {f"{SRC}/schemas.py": "class S:\n    x = 1\n"}
    )

    assert selected == "true"
    picked = (folder / "selection.txt").read_text(encoding="utf-8").splitlines()
    assert "tests/test_schemas_direct.py" in picked
    assert "tests/test_api.py" in picked
    assert set(connector_select.CONTRACT_TESTS) <= set(picked)
    assert stdout.startswith("test map from ")
    assert stdout.count("\n") == 1, "one line"
    outputs = _map_outputs(tmp_path)
    assert outputs["old_map"] == ""
    assert (outputs["test_map_shards"], outputs["test_map_matrix"]) == ("1", "[1]")

    report, summary = _report_after_map(tmp_path)
    assert report == f"::notice title=Unit tests::{stdout}"
    assert summary == f"Unit tests: {stdout}"


@needs_git
def test_ci_a_big_pick_gives_one_job_for_each_2000_tests(tmp_path: Path) -> None:
    cases = ", ".join(str(n) for n in range(4_500))
    source = f"import pytest\n\n\n@pytest.mark.parametrize('n', [{cases}])\ndef test_n(n): ...\n"
    _stdout, selected, _folder, _calls = _run_map_step(
        tmp_path, "pull_request", {"backend/tests/test_big.py": source}
    )

    assert selected == "true"
    outputs = _map_outputs(tmp_path)
    assert (outputs["test_map_shards"], outputs["test_map_matrix"]) == ("3", "[1, 2, 3]")


@needs_git
@pytest.mark.parametrize("text", ["", "0\n", "7\n", "2.5\n", "two\n", "1\n2\n", "[1]\n", "-1\n"])
def test_ci_a_broken_number_of_jobs_means_the_full_suite(tmp_path: Path, text: str) -> None:
    stdout, selected, folder, _calls = _run_map_step(
        tmp_path,
        "pull_request",
        {f"{SRC}/schemas.py": "class S:\n    x = 1\n"},
        shards_text=text,
    )

    assert selected == "false"
    assert not (folder / "selection.txt").exists(), "nothing to upload"
    assert stdout == "full suite: the number of jobs for the picked tests is not known\n"
    outputs = _map_outputs(tmp_path)
    assert (outputs["test_map_shards"], outputs["test_map_matrix"]) == ("", "")


@needs_git
def test_ci_failed_upload_of_the_picked_tests_reports_the_full_suite(tmp_path: Path) -> None:
    """The job output test_map is false then; the line says the same, as a warning."""
    _run_map_step(tmp_path, "pull_request", {f"{SRC}/schemas.py": "class S:\n    x = 1\n"})

    for outcome in ("failure", "cancelled"):
        report, summary = _report_after_map(tmp_path, upload=outcome)

        line = f"full suite: could not store the picked tests (upload: {outcome})"
        assert report == f"::warning title=Unit tests::{line}\n"
        assert summary == f"Unit tests: {line}\n"

    changes = _jobs()["changes"]
    steps = [step.get("id") for step in changes["steps"]]
    # The line is written after the upload.
    assert steps.index("upload-selection") < steps.index("report")
    output = changes["outputs"]["test_map"]
    assert "steps.upload-selection.outcome == 'success'" in output


@needs_git
def test_ci_pull_request_with_a_migration_runs_the_full_suite(tmp_path: Path) -> None:
    _stdout, selected, _folder, _calls = _run_map_step(
        tmp_path, "pull_request", {"backend/alembic/versions/0002_y.py": "x = 1\n"}
    )

    assert selected == "false"
    report, summary = _report_after_map(tmp_path)
    line = "full suite: a migration changed (backend/alembic/versions/0002_y.py)"
    assert report == f"::warning title=Unit tests::{line}\n", "a full run is a warning"
    assert summary == f"Unit tests: {line}\n"


@needs_git
@pytest.mark.parametrize("event", ["push", "merge_group", "schedule"])
def test_ci_push_and_merge_group_never_use_the_map(tmp_path: Path, event: str) -> None:
    stdout, selected, _folder, _calls = _run_map_step(
        tmp_path, event, {f"{SRC}/schemas.py": "class S:\n    x = 1\n"}
    )

    assert selected == "false"
    assert f"full suite: not a pull request ({event})" in stdout


@needs_git
def test_ci_map_comes_only_from_a_run_of_this_repo_on_main(tmp_path: Path) -> None:
    newest_first = [
        _artifact(9001, head_repo=2),
        _artifact(9002, branch="feature"),
        _artifact(4242),
    ]
    _stdout, selected, _folder, calls = _run_map_step(
        tmp_path, "pull_request", {f"{SRC}/schemas.py": "class S:\n    x = 1\n"}, newest_first
    )

    assert selected == "true"
    assert calls[-1] == "repos/example/repo/actions/artifacts/4242/zip"


@needs_git
def test_ci_no_map_from_a_run_of_this_repo_on_main_means_the_full_suite(tmp_path: Path) -> None:
    _stdout, selected, _folder, calls = _run_map_step(
        tmp_path,
        "pull_request",
        {f"{SRC}/schemas.py": "class S:\n    x = 1\n"},
        [_artifact(9001, head_repo=2)],
    )

    assert selected == "false"
    report, summary = _report_after_map(tmp_path)
    line = "full suite: no test map from a nightly run of this repo on main"
    assert report == f"::warning title=Unit tests::{line}\n"
    assert summary == f"Unit tests: {line}\n"
    assert not any(call.endswith("/zip") for call in calls)


@needs_git
def test_ci_map_older_than_two_days_gives_the_full_suite_with_a_warning(tmp_path: Path) -> None:
    _stdout, selected, folder, _calls = _run_map_step(
        tmp_path,
        "pull_request",
        {f"{SRC}/schemas.py": "class S:\n    x = 1\n"},
        map_age=timedelta(days=3),
    )

    assert selected == "false", "a map older than 2 days picks no tests"
    assert not (folder / "selection.txt").exists(), "nothing to upload"
    report, summary = _report_after_map(tmp_path)
    assert "::warning title=Unit tests::full suite: the test map is too old to pick tests\n" in (
        report
    )
    warning = "::warning title=Old unit test map::the test map is older than 2 days (made "
    assert warning in report
    lines = summary.splitlines()
    assert lines[0] == "Unit tests: full suite: the test map is too old to pick tests"
    assert lines[1].startswith("Old unit test map: the test map is older than 2 days")
    assert lines[1].endswith("the nightly run made no new map since then")

    # The job output and so the unit shard matrix: all six shards.
    changes = _jobs()["changes"]
    assert "steps.map.outputs.test_map == 'true'" in changes["outputs"]["test_map"]
    shard = _jobs()["python-unit-shard"]
    assert "'[1, 2, 3, 4, 5, 6]'" in shard["strategy"]["matrix"]["shard"]


@needs_git
def test_ci_old_map_and_a_full_run_give_two_warnings(tmp_path: Path) -> None:
    _stdout, selected, _folder, _calls = _run_map_step(
        tmp_path,
        "pull_request",
        {"backend/alembic/versions/0002_y.py": "x = 1\n"},
        map_age=timedelta(days=3),
    )

    assert selected == "false"
    report, _summary = _report_after_map(tmp_path)
    assert "::warning title=Unit tests::full suite: a migration changed" in report
    assert "::warning title=Old unit test map::" in report


@pytest.mark.parametrize(
    ("inputs", "level", "line"),
    [
        ({"DOCS_ONLY": "true"}, "warning", "no unit tests: only docs changed"),
        (
            {"DOCS_ONLY": "true", "SAME_REPO": "false"},
            "warning",
            "no unit tests: only docs changed",
        ),
        (
            {"SAME_REPO": "false"},
            "warning",
            "no unit tests: the pull request comes from a fork,"
            " and the unit test jobs run only for branches of this repo",
        ),
        (
            {"SAME_REPO": "false", "BACKEND_PYTHON": "false"},
            "warning",
            "no unit tests: the pull request comes from a fork,"
            " and the unit test jobs run only for branches of this repo",
        ),
        (
            {"CARRY_LINE": "carried over from run 100"},
            "warning",
            "no unit shards: carried over from run 100",
        ),
        (
            {"BACKEND_PYTHON": "false"},
            "warning",
            'no unit shards: no backend change, so only the job "Python tests that read'
            ' files outside backend" runs',
        ),
        (
            {"SINGLE_CONNECTOR": "acme"},
            "warning",
            "no test map needed: the tests of connector acme run",
        ),
        ({}, "warning", "full suite: the test map step gave no result"),
        (
            # The checkout failed: the step detect gave no outputs.
            {"JOB_STATUS": "failure", "DOCS_ONLY": "", "BACKEND_PYTHON": ""},
            "warning",
            "no unit tests: an earlier step of this job did not pass (job: failure),"
            " so the unit test jobs are skipped",
        ),
        (
            {"JOB_STATUS": "failure", "TEST_MAP": "true", "UPLOAD": "success"},
            "warning",
            "no unit tests: an earlier step of this job did not pass (job: failure),"
            " so the unit test jobs are skipped",
        ),
        (
            {"JOB_STATUS": "cancelled", "DOCS_ONLY": "true"},
            "warning",
            "no unit tests: an earlier step of this job did not pass (job: cancelled),"
            " so the unit test jobs are skipped",
        ),
    ],
    ids=[
        "docs",
        "fork-docs",
        "fork",
        "fork-no-backend",
        "reused-result",
        "no-backend",
        "connector",
        "no-map-step",
        "failed-step",
        "failed-step-after-map",
        "cancelled",
    ],
)
def test_ci_report_names_the_job_that_runs_or_why_none_runs(
    tmp_path: Path, inputs: dict[str, str], level: str, line: str
) -> None:
    report, summary = _run_report_step(tmp_path, **inputs)

    assert report == f"::{level} title=Unit tests::{line}\n"
    assert summary == f"Unit tests: {line}\n"


def test_ci_report_step_matches_the_jobs_that_run() -> None:
    """The cases of the step ``report`` follow the ``if:`` of the jobs it names."""
    jobs = _jobs()
    same_repo = "github.event.pull_request.head.repo.full_name == github.repository"
    for job in ("python-unit-shard", "python-outside-backend"):
        assert same_repo in jobs[job]["if"], f"{job} skips a pull request from a fork"
    assert "needs.changes.outputs.backend_python == 'false'" in jobs["python-outside-backend"]["if"]

    report = _step("changes", step_id="report")
    assert report["if"] == "always() && github.event_name == 'pull_request'"
    assert report["env"]["JOB_STATUS"] == "${{ job.status }}"
    assert report["env"]["SAME_REPO"] == f"${{{{ {same_repo} }}}}"
    assert report["env"]["UPLOAD"] == "${{ steps.upload-selection.outcome }}"
    assert report["env"]["DOCS_ONLY"] == "${{ steps.detect.outputs.docs_only }}"
    assert report["env"]["BACKEND_PYTHON"] == "${{ steps.detect.outputs.backend_python }}"
    assert report["env"]["SINGLE_CONNECTOR"] == "${{ steps.detect.outputs.single_connector }}"

    pick = _step("changes", step_id="map")
    assert same_repo in pick["if"]
    assert "steps.detect.outputs.single_connector == ''" in pick["if"]

    changes = jobs["changes"]
    assert changes["permissions"] == {"contents": "read", "actions": "read"}
    upload = _step("changes", step_id="upload-selection")
    assert upload["with"]["name"] == "unit-test-selection"


def test_ci_unit_shards_run_the_picked_tests_in_the_jobs_the_tool_asked_for() -> None:
    shard = _jobs()["python-unit-shard"]
    matrix = shard["strategy"]["matrix"]["shard"]
    picked = "needs.changes.outputs.test_map == 'true' && needs.changes.outputs.test_map_matrix"
    assert picked in matrix
    assert (
        "format('Python unit tests picked by the test map {0}/{1}', matrix.shard,"
        " needs.changes.outputs.test_map_shards)"
    ) in shard["name"]
    outputs = _jobs()["changes"]["outputs"]
    assert outputs["test_map_shards"] == "${{ steps.map.outputs.test_map_shards }}"
    assert outputs["test_map_matrix"] == "${{ steps.map.outputs.test_map_matrix }}"

    names = [step.get("name", "") for step in shard["steps"]]
    download = _step("python-unit-shard", name="Download the picked unit tests")
    assert download["if"] == "needs.changes.outputs.test_map == 'true'"
    assert download["with"]["name"] == "unit-test-selection"
    pytest_index = next(i for i, name in enumerate(names) if name.startswith("Pytest"))
    assert names.index("Download the picked unit tests") < pytest_index

    pytest_step = shard["steps"][pytest_index]
    assert pytest_step["env"]["TEST_MAP"] == "${{ needs.changes.outputs.test_map }}"
    assert 'elif [ "${TEST_MAP}" = "true" ]; then' in pytest_step["run"]
    assert pytest_step["env"]["TEST_MAP_SHARDS"] == "${{ needs.changes.outputs.test_map_shards }}"
    assert 'TOTAL="${TEST_MAP_SHARDS}"' in pytest_step["run"]
    assert (
        'tests/_unit_shard_split.py --shard "${SHARD}" --total "${TOTAL}"'
        ' < "${RUNNER_TEMP}/unit-test-selection/selection.txt"'
    ) in pytest_step["run"]
    # A part with no tests fails its job.
    assert pytest_step["run"].index("selected 0 test files") < pytest_step["run"].index(
        "uv run pytest"
    )

    times = _step("python-unit-shard", name="Upload per-test times (input for the shard split)")
    assert "needs.changes.outputs.test_map != 'true'" in times["if"]

    assert _jobs()["python-unit-lane"]["name"] == "Python (ruff + mypy + pytest)"


def test_ci_nightly_run_makes_the_map() -> None:
    assert "dynamic_context = test_function" in (BACKEND_DIR / ".coveragerc.ci").read_text()

    pytest_step = _step("python-coverage", name="Pytest (unit) with offline coverage data")
    assert pytest_step["env"]["COVERAGE_CORE"] == "ctrace", "sysmon cannot record test names"
    assert pytest_step["timeout-minutes"] == 45
    assert '--junitxml="pytest-coverage-junit-${SHARD}.xml"' in pytest_step["run"]
    assert pytest_step["env"]["MEHO_TEST_MAP_READS_DIR"] == "test-map-reads"
    upload = _step("python-coverage", name="Upload shard coverage data (parallel files)")
    assert "backend/pytest-coverage-junit-*.xml" in upload["with"]["path"]
    assert "backend/test-map-reads/*.json" in upload["with"]["path"]

    build = _step("python-coverage-combine", step_id="test-map")
    assert "github.event_name == 'schedule'" in build["if"]
    assert "pull_request" not in build["if"], "a labelled pull request never makes a map"
    assert "tests/_unit_test_map.py build" in build["run"]
    assert "--reads test-map-reads" in build["run"]
    store = _step("python-coverage-combine", name="Upload the unit test map")
    assert store["with"]["name"] == "unit-test-map"
    assert store["with"]["path"] == f"backend/{test_map.MAP_FILE}"
    assert store["with"]["retention-days"] > test_map.MAX_AGE_DAYS


# --- the record of read files (tests/_test_map_reads.py) ------------------------

# Unit test files that start a program and name a cli/ path, read by hand:
# each program runs on a copy in a temp folder, or gets the path in its
# arguments (which the record sees). Add a file here only after the same check.
_CLI_PROGRAM_FILES_CHECKED = {
    "tests/test_ci_backend_python_skip.py",
    "tests/test_ci_check_contract_compat.py",
    "tests/test_ci_check_release_body_paths.py",
    "tests/test_outside_backend_tests.py",
    "tests/test_unit_test_map.py",
    "tests/test_vendored_ui_files.py",
}
_STARTS_PROGRAM = re.compile(
    r"\bsubprocess\b|create_subprocess_(exec|shell)|\bos\.(system|exec|spawn)|\bpexpect\b"
)
_NAMES_CLI = re.compile(r"""["'/]cli["'/]""")


def test_no_unit_test_starts_a_program_in_cli() -> None:
    """The proof for NO_PROGRAM_FOLDERS: the record sees every read of a cli/ file.

    A unit test reads a file in its own process (the record sees it) or in a
    program it starts (the record sees only the paths in the arguments).
    """
    assert test_map.NO_PROGRAM_FOLDERS == ("cli/",)
    found = set()
    for path in sorted((BACKEND_DIR / "tests").rglob("*.py")):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        if rel.startswith(test_map.OTHER_SUITES):
            continue
        source = path.read_text(encoding="utf-8")
        if _STARTS_PROGRAM.search(source) and _NAMES_CLI.search(source):
            found.add(rel)
    assert found == _CLI_PROGRAM_FILES_CHECKED, (
        "Check these files by hand: does a program they start read files under cli/? "
        f"New: {sorted(found - _CLI_PROGRAM_FILES_CHECKED)}, "
        f"gone: {sorted(_CLI_PROGRAM_FILES_CHECKED - found)}"
    )


@pytest.fixture
def recorder(tmp_path: Path) -> test_map_reads.Recorder:
    root = tmp_path / "repo"
    _write_tree(
        root,
        {
            "backend/src/pkg/templates/page.html": "<p>{{ x }}</p>",
            "backend/src/pkg/data.json": "{}",
            "backend/src/pkg/mod.py": "",
            "backend/tests/snapshots/a.yaml": "a: 1",
            "backend/.venv/lib/x.txt": "",
            "deploy/chart/values.yaml": "",
            "cli/api/openapi.json": "{}",
            ".git/HEAD": "",
        },
    )
    return test_map_reads.Recorder(root, tmp_path / "out", "pytest-coverage-junit-1.xml", "gw0")


def _open(recorder: test_map_reads.Recorder, path: Path) -> None:
    recorder.audit("open", (str(path), "r", 0))


def _run_as(recorder: test_map_reads.Recorder, owner_file: str, action: Callable[[], Any]) -> None:
    """Run ``action`` from code that looks like it is in ``owner_file`` (a repo path)."""
    code = compile("action()\n", str(Path(recorder.root) / owner_file), "exec")
    exec(code, {"action": action})


def test_recorder_links_an_open_file_to_the_running_test(
    recorder: test_map_reads.Recorder,
) -> None:
    root = Path(recorder.root)
    recorder.current = "tests/test_a.py::test_b"

    def reads() -> None:
        _open(recorder, root / "backend/src/pkg/data.json")
        _open(recorder, root / "cli/api/openapi.json")
        # Left out: Python, the virtual environment, git data, files outside the repo.
        _open(recorder, root / "backend/src/pkg/mod.py")
        _open(recorder, root / "backend/.venv/lib/x.txt")
        _open(recorder, root / ".git/HEAD")
        _open(recorder, root.parent / "elsewhere.txt")
        recorder.audit("open", (3, "r", 0))  # A file descriptor, not a path.
        recorder.audit("import", ("json",))  # Another event.

    _run_as(recorder, "backend/tests/test_a.py", reads)

    assert dict(recorder.reads) == {
        "backend/src/pkg/data.json": {"tests/test_a.py"},
        "cli/api/openapi.json": {"tests/test_a.py"},
    }


def test_recorder_links_a_read_by_other_code_to_nobody(
    recorder: test_map_reads.Recorder,
) -> None:
    """Only the test file's own code links a read to it: a fixture elsewhere can read once.

    A session fixture in conftest.py reads a policy for two tests; the second test
    uses the cached policy and opens nothing. A link to the first test alone would
    skip the second one, so the read belongs to nobody and means the full suite.
    """
    root = Path(recorder.root)
    policy = root / "backend/tests/snapshots/a.yaml"
    data = root / "backend/src/pkg/data.json"

    recorder.current = "tests/test_a.py::test_first"
    _run_as(recorder, "backend/tests/conftest.py", lambda: _open(recorder, policy))
    _run_as(recorder, "backend/src/pkg/mod.py", lambda: _open(recorder, data))
    # A helper imported from another test file is not the running test's own code.
    _run_as(recorder, "backend/tests/test_other.py", lambda: _open(recorder, data))
    # Nor is a script outside backend/ that the test calls.
    _run_as(recorder, "scripts/ci/tool.py", lambda: _open(recorder, data))
    recorder.current = "tests/test_a.py::test_second"  # Uses the cached policy: no open.
    _run_as(recorder, "backend/tests/test_a.py", lambda: _open(recorder, data))

    assert dict(recorder.reads) == {
        "backend/tests/snapshots/a.yaml": {""},
        "backend/src/pkg/data.json": {"", "tests/test_a.py"},
    }


def test_recorder_skips_its_own_folder_but_not_a_folder_with_a_longer_name(
    recorder: test_map_reads.Recorder,
) -> None:
    root = Path(recorder.root)
    own = test_map_reads.Recorder(
        root, root / "backend/test-map-reads", "pytest-coverage-junit-1.xml", "gw0"
    )
    _write_tree(root, {"backend/test-map-reads/r.json": "", "backend/test-map-reads-x/r.json": ""})
    own.current = "tests/test_a.py::test_b"

    def reads() -> None:
        _open(own, root / "backend/test-map-reads/r.json")
        _open(own, root / "backend/test-map-reads-x/r.json")

    _run_as(own, "backend/tests/test_a.py", reads)

    assert dict(own.reads) == {"backend/test-map-reads-x/r.json": {"tests/test_a.py"}}


def test_recorder_names_the_test_file_or_nobody_outside_a_test(
    recorder: test_map_reads.Recorder,
) -> None:
    """Outside a test, the innermost frame under backend/ says who read the file."""
    root = Path(recorder.root)
    snapshot = root / "backend/tests/snapshots/a.yaml"
    data = root / "backend/src/pkg/data.json"
    for owner_file, target in (
        ("backend/tests/test_x.py", snapshot),
        ("backend/src/pkg/mod.py", data),
    ):
        code = compile("read(target)\n", str(root / owner_file), "exec")
        exec(code, {"read": lambda p: _open(recorder, p), "target": target})

    assert dict(recorder.reads) == {
        "backend/tests/snapshots/a.yaml": {"tests/test_x.py"},
        "backend/src/pkg/data.json": {""},
    }


def test_recorder_records_listed_folders_and_the_paths_of_programs(
    recorder: test_map_reads.Recorder,
) -> None:
    root = Path(recorder.root)
    recorder.current = "tests/test_a.py::test_b"

    def reads() -> None:
        recorder.audit("os.scandir", (str(root / "backend/src/pkg/templates"),))
        recorder.audit(
            "subprocess.Popen",
            (
                "helm",
                ["helm", "template", "chart", "--values=chart/values.yaml"],
                str(root / "deploy"),
                None,
            ),
        )
        # A program in backend/ or the repository root could read anything: not recorded.
        recorder.audit("subprocess.Popen", ("make", ["make"], str(root / "backend"), None))
        recorder.audit("subprocess.Popen", ("git", "git status", str(root), None))

    _run_as(recorder, "backend/tests/test_a.py", reads)

    assert dict(recorder.reads) == {
        "backend/src/pkg/templates/": {"tests/test_a.py"},
        "deploy/**": {"tests/test_a.py"},
        "deploy/chart/**": {"tests/test_a.py"},
        "deploy/chart/values.yaml": {"tests/test_a.py"},
        test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"},
    }


def test_recorder_records_a_listing_and_a_program_by_other_code_as_unknown(
    recorder: test_map_reads.Recorder,
) -> None:
    """A conftest.py lists a folder and a helper starts a program, while one test runs.

    Other tests can use what they found, so the folder and the paths get the
    unknown reader. The running test started the program, so it is a starter.
    """
    root = Path(recorder.root)
    _write_tree(root, {"backend/tests/data/x.json": "{}", "deploy/chart/values.yaml": ""})
    recorder.current = "tests/test_a.py::test_b"

    _run_as(
        recorder,
        "backend/tests/conftest.py",
        lambda: recorder.audit("os.listdir", (str(root / "backend/tests/data"),)),
    )
    _run_as(
        recorder,
        "backend/tests/_helper.py",
        lambda: recorder.audit(
            "subprocess.Popen",
            ("tool", ["tool", "chart/values.yaml", "chart"], str(root / "deploy"), None),
        ),
    )

    assert dict(recorder.reads) == {
        "backend/tests/data/": {""},
        "deploy/**": {""},
        "deploy/chart/**": {""},
        "deploy/chart/values.yaml": {""},
        test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"},
    }


def test_recorder_names_who_starts_a_program_outside_a_test(
    recorder: test_map_reads.Recorder,
) -> None:
    """At import, a test file's own program start names that file; other code names nobody."""

    def start() -> None:
        recorder.audit("subprocess.Popen", ("/sbin/ldconfig", ["/sbin/ldconfig", "-p"], None, None))

    _run_as(recorder, "backend/tests/test_x.py", start)
    _run_as(recorder, "backend/src/pkg/mod.py", start)

    assert dict(recorder.reads) == {test_map_reads.PROGRAMS: {"tests/test_x.py"}}


def test_recorder_records_a_template_jinja_takes_from_its_cache(
    recorder: test_map_reads.Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import jinja2

    monkeypatch.setattr(jinja2.Environment, "get_template", jinja2.Environment.get_template)
    monkeypatch.setattr(jinja2.Environment, "select_template", jinja2.Environment.select_template)
    recorder.patch_jinja()
    root = Path(recorder.root)
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(root / "backend/src/pkg/templates"), autoescape=True
    )

    def open_and_record(filename: str, *args: Any, **kwargs: Any) -> Any:
        _open(recorder, Path(filename))  # What the audit hook sees for Jinja's own open.
        return open(filename, *args, **kwargs)

    monkeypatch.setattr(jinja2.loaders, "open", open_and_record, raising=False)

    def lookups() -> None:
        recorder.current = "tests/test_a.py::test_first"
        env.get_template("page.html").render(x=1)
        recorder.current = "tests/test_a.py::test_second"
        env.get_template("page.html").render(x=2)  # From the cache: no open.
        env.select_template(["missing.html", "page.html"]).render(x=3)

    # The source looks the template up: the lookup still belongs to the running test.
    _run_as(recorder, "backend/src/pkg/mod.py", lookups)

    assert dict(recorder.reads) == {
        "backend/src/pkg/templates/page.html": {
            "tests/test_a.py::test_first",
            "tests/test_a.py::test_second",
        }
    }


def test_recorder_writes_one_record_per_process_that_ran_a_test(
    recorder: test_map_reads.Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records go into public CI data: the file name holds a random id, no host name."""
    monkeypatch.setattr(socket, "gethostname", lambda: "build-host-7")
    recorder.pytest_sessionfinish()
    assert not recorder.out_dir.exists(), "the xdist controller runs no test and writes nothing"

    recorder.ran_tests = 1
    recorder.reads["cli/api/openapi.json"].update({"tests/test_a.py::test_b", ""})
    recorder.pytest_sessionfinish()

    [written] = recorder.out_dir.glob("reads.*.json")
    assert re.fullmatch(r"reads\.[0-9a-f]{16}\.json", written.name), written.name
    assert "build-host-7" not in written.name
    assert json.loads(written.read_text(encoding="utf-8")) == {
        "junit": "pytest-coverage-junit-1.xml",
        "worker": "gw0",
        "reads": {"cli/api/openapi.json": ["", "tests/test_a.py::test_b"]},
    }


def test_recorder_audit_hook_sees_real_opens(tmp_path: Path) -> None:
    """In a fresh Python, with the hook on: open() and Path.read_text() are recorded."""
    root = tmp_path / "repo"
    _write_tree(root, {"backend/data.json": "{}", "backend/more.yaml": ""})
    # The reads come from the code of the running test's own file.
    test_code = (
        f"open({str(root / 'backend/data.json')!r}).close()\n"
        f"Path({str(root / 'backend/more.yaml')!r}).read_text()\n"
    )
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from tests import _test_map_reads as r\n"
        f"rec = r.Recorder(Path({str(root)!r}), Path({str(tmp_path / 'out')!r}), 'j.xml', 'gw0')\n"
        "sys.addaudithook(rec.audit)\n"
        "rec.current = 'tests/test_a.py::test_b'\n"
        f"code = {test_code!r}\n"
        f"exec(compile(code, {str(root / 'backend/tests/test_a.py')!r}, 'exec'))\n"
        "rec.ran_tests = 1\n"
        "rec.pytest_sessionfinish()\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=BACKEND_DIR, check=True)

    [written] = (tmp_path / "out").glob("reads.*.json")
    assert json.loads(written.read_text(encoding="utf-8"))["reads"] == {
        "backend/data.json": ["tests/test_a.py"],
        "backend/more.yaml": ["tests/test_a.py"],
    }


# --- four more shapes of a test: shared fixtures, os.system, relative folders, the root ---


_SHARED_FIXTURE_TREE = {
    "backend/pytest.ini": (
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = session\n"
    ),
    "backend/tests/conftest.py": (
        "import asyncio\nimport subprocess\nimport sys\n\nimport pytest\n\n\n"
        '@pytest.fixture(scope="session")\n'
        "def tool():\n"
        '    subprocess.run([sys.executable, "-c", "pass"], check=True)\n\n\n'
        '@pytest.fixture(scope="session")\n'
        "async def async_tool():\n"
        '    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")\n'
        "    await proc.wait()\n"
    ),
    "backend/tests/test_a.py": (
        "import subprocess\nimport sys\n\nimport pytest\n\n\n"
        '@pytest.fixture(scope="module")\n'
        "def stopped_at_teardown():\n"
        "    yield\n"
        '    subprocess.run([sys.executable, "-c", "pass"], check=True)\n\n\n'
        "def test_one(tool):\n    pass\n\n\n"
        "def test_two(tool):\n    pass\n\n\n"
        "def test_three():\n    pass\n\n\n"
        "def test_four(stopped_at_teardown):\n    pass\n\n\n"
        "def test_five(stopped_at_teardown):\n    pass\n"
    ),
    "backend/tests/test_b.py": (
        "def test_six(tool):\n    pass\n\n\n"
        "def test_seven(async_tool):\n    pass\n\n\n"
        "def test_eight(async_tool):\n    pass\n\n\n"
        "def test_nine():\n    pass\n"
    ),
}


def _run_recorded_pytest(tmp_path: Path, tree: dict[str, str]) -> dict[str, list[str]]:
    """Run pytest on ``tree`` in a fresh Python with the recorder on; return its reads."""
    root = tmp_path / "repo"
    _write_tree(root, tree)
    out = tmp_path / "out"
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "from tests import _test_map_reads as r\n"
        f"rec = r.Recorder(Path({str(root)!r}), Path({str(out)!r}), 'j.xml', 'gw0')\n"
        "class TurnOn:\n"  # Like tests/conftest.py: on from pytest_configure.
        "    def pytest_configure(self, config):\n"
        "        sys.addaudithook(rec.audit)\n"
        "        config.pluginmanager.register(rec)\n"
        f"args = [{str(root / 'backend/tests')!r}, '-q', '-p', 'no:cacheprovider',\n"
        "        '-p', 'no:randomly', '-o', 'tmp_path_retention_policy=failed',\n"
        f"        '--rootdir', {str(root / 'backend')!r},\n"
        f"        '-c', {str(root / 'backend/pytest.ini')!r}]\n"
        "sys.exit(pytest.main(args, plugins=[TurnOn()]))\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", script], cwd=BACKEND_DIR, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout + run.stderr

    [written] = out.glob("reads.*.json")
    return cast("dict[str, list[str]]", json.loads(written.read_text(encoding="utf-8"))["reads"])


def test_recorder_links_a_program_of_a_shared_fixture_to_every_test_that_uses_it(
    tmp_path: Path,
) -> None:
    """Shape 1: a session or module fixture starts a program once for many tests.

    A real pytest run in a fresh Python, with the recorder on. The program of
    ``tool`` starts during ``test_one`` and the one of ``stopped_at_teardown``
    at the end of ``test_five``; the other tests that use them read what the
    program made, so they are starters too. Pytest's own listing of the test
    folders while it collects is no read (rule 4 of the task).
    """
    reads = _run_recorded_pytest(tmp_path, _SHARED_FIXTURE_TREE)
    assert reads[test_map_reads.PROGRAMS] == [
        "tests/test_a.py::test_five",
        "tests/test_a.py::test_four",
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two",
        "tests/test_b.py::test_eight",
        "tests/test_b.py::test_seven",
        "tests/test_b.py::test_six",
    ]
    assert "backend/" not in reads
    assert "backend/tests/" not in reads


def test_recorder_keeps_the_test_file_of_a_program_a_teardown_callback_starts(
    tmp_path: Path,
) -> None:
    """A module fixture's ``request.addfinalizer`` callback starts a program at teardown.

    The callback is not the fixture's own code and runs during the last test
    that uses it. So the whole test file of the fixture is kept: ``test_one``
    uses the fixture too, but only ``test_two`` runs when the program starts.
    """
    tree = {
        "backend/pytest.ini": "[pytest]\n",
        "backend/tests/test_a.py": (
            "import subprocess\nimport sys\n\nimport pytest\n\n\n"
            '@pytest.fixture(scope="module")\n'
            "def tool(request):\n"
            "    request.addfinalizer(\n"
            '        lambda: subprocess.run([sys.executable, "-c", "pass"], check=True)\n'
            "    )\n\n\n"
            "def test_one(tool):\n    pass\n\n\n"
            "def test_two(tool):\n    pass\n"
        ),
    }

    reads = _run_recorded_pytest(tmp_path, tree)

    assert reads[test_map_reads.PROGRAMS] == ["tests/test_a.py", "tests/test_a.py::test_two"]


def test_recorder_counts_a_test_that_fetches_a_shared_fixture_as_its_user(
    tmp_path: Path,
) -> None:
    """``test_two`` gets ``tool`` with ``request.getfixturevalue()``: pytest does not list it."""
    tree = {
        "backend/pytest.ini": "[pytest]\n",
        "backend/tests/conftest.py": (
            "import subprocess\nimport sys\n\nimport pytest\n\n\n"
            '@pytest.fixture(scope="session")\n'
            "def tool():\n"
            '    subprocess.run([sys.executable, "-c", "pass"], check=True)\n'
        ),
        "backend/tests/test_a.py": (
            "def test_one(tool):\n    pass\n\n\n"
            "def test_two(request):\n"
            '    request.getfixturevalue("tool")\n'
        ),
        "backend/tests/test_b.py": "def test_three():\n    pass\n",
    }

    reads = _run_recorded_pytest(tmp_path, tree)

    assert reads[test_map_reads.PROGRAMS] == [
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two",
    ]


def test_recorder_keeps_a_system_lookup_of_a_shared_fixture_to_the_running_test(
    recorder: test_map_reads.Recorder,
) -> None:
    """``platform.architecture`` starts ``file`` in a session fixture: no repository read.

    A session fixture that imports every module is used by every test. If its
    system lookups counted for all of them, every file that is not Python would
    pick every test.
    """
    fixture = compile("lookup()\n", str(Path(recorder.root) / "backend/tests/conftest.py"), "exec")
    recorder.shared[fixture] = "_force_import"
    lookup = compile(
        "audit('subprocess.Popen', ('file', ['file', '-b', '/usr/bin/python3'], None, None))\n",
        next(iter(test_map_reads._SYSTEM_LOOKUPS)),
        "exec",
    )
    recorder.current = "tests/test_a.py::test_b"

    exec(fixture, {"lookup": lambda: exec(lookup, {"audit": recorder.audit})})

    assert recorder.program_fixtures == set()
    assert dict(recorder.reads) == {test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"}}


def test_recorder_names_nobody_when_no_test_uses_the_shared_fixture(
    recorder: test_map_reads.Recorder,
) -> None:
    """Shape 1: the users of a shared fixture that started a program are not known."""
    recorder.ran_tests = 1
    recorder.program_fixtures.add("tool")
    recorder.pytest_sessionfinish()

    [written] = recorder.out_dir.glob("reads.*.json")
    assert json.loads(written.read_text(encoding="utf-8"))["reads"] == {
        test_map_reads.PROGRAMS: [""]
    }


def test_shared_fixture_program_with_unknown_users_means_the_full_suite(repo: Path) -> None:
    _save_map(
        repo,
        _map_with_reads(
            {
                "backend/data.json": ["tests/test_core.py::test_core"],
                test_map.PROGRAMS: ["tests/test_api.py::test_api", ""],
            }
        ),
    )

    picked = _pick(repo, ["backend/data.json"])

    assert picked.tests == []
    assert picked.line == (
        "full suite: a shared fixture started a program for tests that are not known"
        " (backend/data.json)"
    )


def test_recorder_records_a_program_started_with_os_system(
    recorder: test_map_reads.Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shape 2: ``os.system`` and ``os.posix_spawn`` start a program too."""
    root = Path(recorder.root)
    monkeypatch.chdir(root / "deploy")
    recorder.current = "tests/test_a.py::test_b"

    def starts() -> None:
        recorder.audit("os.system", (b"helm template chart --values='chart/values.yaml'",))
        recorder.audit("os.system", ("echo 'unbalanced",))
        recorder.audit("os.posix_spawn", ("/bin/ls", ["ls", "chart"], {}))

    _run_as(recorder, "backend/tests/test_a.py", starts)

    assert dict(recorder.reads) == {
        "deploy/chart/**": {"tests/test_a.py"},
        "deploy/chart/values.yaml": {"tests/test_a.py"},
        test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"},
    }


# Program starts of the os module that the read recorder does not see on every
# system: os.spawn* raises no audit event it reads on Linux and macOS.
_UNSEEN_STARTS = re.compile(r"spawn\w*|posix_spawnp?|fork\w*|exec\w*")
# Unit test files that may start a program this way: file -> reason. Empty on purpose.
UNSEEN_START_EXCEPTIONS: dict[str, str] = {}


def _unseen_program_starts(backend: Path) -> list[str]:
    """Return each place where a unit test file starts a program the recorder cannot see."""
    skip = {"tests/test_unit_test_map.py", *UNSEEN_START_EXCEPTIONS}
    hits = []
    for path in sorted((backend / "tests").rglob("test_*.py")):
        rel = path.relative_to(backend).as_posix()
        if rel in skip or rel.startswith(("tests/integration/", "tests/migrations/")):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                names, line = ([node.attr] if node.value.id == "os" else []), node.lineno
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                names, line = [alias.name for alias in node.names], node.lineno
            else:
                continue
            hits += [
                f"{rel}:{line}: os.{name} starts a program the test map does not see;"
                " use subprocess"
                for name in names
                if _UNSEEN_STARTS.fullmatch(name)
            ]
    return hits


def test_guard_finds_a_program_start_the_recorder_cannot_see(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "tests/test_x.py": "import os\n\n\ndef test_x():\n"
            '    os.posix_spawn("/bin/ls", ["ls"], {})\n',
            "tests/test_y.py": "import os\nimport subprocess\n\n\ndef test_y():\n"
            '    subprocess.run(["ls"], check=True, env=dict(os.environ))\n',
            "tests/integration/test_z.py": "import os\n\nos.fork()\n",
        },
    )

    assert _unseen_program_starts(tmp_path) == [
        "tests/test_x.py:5: os.posix_spawn starts a program the test map does not see;"
        " use subprocess"
    ]


def test_no_unit_test_file_starts_a_program_the_recorder_cannot_see() -> None:
    """A test map pick can skip a test whose program start left no record."""
    hits = _unseen_program_starts(BACKEND_DIR)
    assert hits == [], "\n".join(hits)


def test_recorder_reads_the_paths_of_a_program_in_a_relative_folder(
    recorder: test_map_reads.Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shape 3: the folder of the program is relative to the folder of the test process."""
    root = Path(recorder.root)
    monkeypatch.chdir(root)
    recorder.current = "tests/test_a.py::test_b"

    def starts() -> None:
        recorder.audit(
            "subprocess.Popen",
            ("helm", ["helm", "template", "--values=chart/values.yaml"], "deploy", None),
        )
        recorder.audit("subprocess.Popen", ("cat", ["cat", "api/openapi.json"], Path("cli"), None))

    _run_as(recorder, "backend/tests/test_a.py", starts)

    assert dict(recorder.reads) == {
        "cli/**": {"tests/test_a.py"},
        "cli/api/openapi.json": {"tests/test_a.py"},
        "deploy/**": {"tests/test_a.py"},
        "deploy/chart/values.yaml": {"tests/test_a.py"},
        test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"},
    }


def test_recorder_records_a_listing_of_the_repository_root(
    recorder: test_map_reads.Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shape 4: a new file at the top of the repository changes what the listing sees."""
    root = Path(recorder.root)
    monkeypatch.chdir(root)
    recorder.current = "tests/test_a.py::test_b"

    def lists() -> None:
        recorder.audit("os.scandir", (str(root),))
        recorder.audit("os.listdir", (None,))  # The current folder: the root here.
        # A program at the root could read anything: still no folder record for it.
        recorder.audit("subprocess.Popen", ("git", ["git", "status"], str(root), None))

    _run_as(recorder, "backend/tests/test_a.py", lists)
    _run_as(recorder, "backend/tests/conftest.py", lambda: recorder.audit("os.scandir", (".",)))

    assert dict(recorder.reads) == {
        "/": {"tests/test_a.py", ""},
        test_map_reads.PROGRAMS: {"tests/test_a.py::test_b"},
    }


def test_listing_of_the_repository_root_adds_its_tests_to_every_file(repo: Path) -> None:
    _save_map(
        repo,
        _map_with_reads(
            {
                "backend/data.json": ["tests/test_core.py::test_core"],
                "/": ["tests/test_api.py::test_api"],
            }
        ),
    )
    assert _pick(repo, ["backend/data.json"]).tests == [
        CONTRACT,
        "tests/test_api.py::test_api",
        "tests/test_core.py::test_core",
    ]

    _save_map(
        repo, _map_with_reads({"backend/data.json": ["tests/test_core.py::test_core"], "/": [""]})
    )
    picked = _pick(repo, ["backend/data.json"])
    assert picked.tests == []
    assert picked.line == "full suite: / is read outside a test (backend/data.json)"


def test_recorder_skips_the_folder_listing_of_pytest_collection(
    recorder: test_map_reads.Recorder,
) -> None:
    """Rule 4 of the task: pytest lists the test folders to find Python test files only."""
    root = Path(recorder.root)
    pytest_file = str(Path(test_map_reads._PYTEST_DIR) / "pathlib.py")
    collect = compile("audit('os.scandir', (folder,))\n", pytest_file, "exec")

    exec(collect, {"audit": recorder.audit, "folder": str(root / "backend/tests")})
    # When a test file's own code drives it, the listing is still a read.
    recorder.current = "tests/test_a.py::test_b"
    _run_as(
        recorder,
        "backend/tests/test_a.py",
        lambda: exec(collect, {"audit": recorder.audit, "folder": str(root / "backend/src")}),
    )

    assert dict(recorder.reads) == {"backend/src/": {"tests/test_a.py"}}


def test_recorder_skips_the_folder_listing_of_a_search_for_installed_packages(
    recorder: test_map_reads.Recorder,
) -> None:
    """``importlib.metadata`` lists each folder of ``sys.path`` for *.dist-info only.

    The source calls it at import, so without the skip ``backend/src/`` gets the
    unknown reader, and every file under it that is not Python means the full suite.
    """
    root = Path(recorder.root)
    metadata_file = str(Path(test_map_reads._METADATA_DIR) / "__init__.py")
    search = compile("audit('os.listdir', (folder,))\n", metadata_file, "exec")

    _run_as(
        recorder,
        "backend/src/pkg/mod.py",
        lambda: exec(search, {"audit": recorder.audit, "folder": str(root / "backend/src")}),
    )

    assert dict(recorder.reads) == {}
