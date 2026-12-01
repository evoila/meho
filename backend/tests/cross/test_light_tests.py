# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Guards for the light tests (tests/_light_tests.py) and their CI job.

The light tests run in the job ``python-light-tests`` of
``.github/workflows/ci.yml``. The six unit shards leave them out on a full
run. These tests check that the list matches the scan, that the six shards
plus the list hold every unit test file exactly once, and that the CI steps
fail when the list command fails or prints nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import _light_tests as light
from tests import _outside_backend_tests as outside
from tests import _unit_shard_split as splitter

# backend/tests/cross/<this> -> parents[3] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = _REPO_ROOT / "backend"
TESTS_DIR = BACKEND_DIR / "tests"
CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
UNIT_SHARDS = 6


def _jobs() -> dict[str, Any]:
    workflow = cast("dict[str, Any]", yaml.safe_load(CI_WORKFLOW.read_text()))
    return cast("dict[str, Any]", workflow["jobs"])


def _step(job: str, name: str) -> dict[str, Any]:
    for step in _jobs()[job]["steps"]:
        if step.get("name") == name:
            return cast("dict[str, Any]", step)
    raise AssertionError(f"step {name!r} not found in job {job}")


def _ci_unit_files() -> list[str]:
    """The file list the shard step gives to the light filter."""
    return sorted(
        str(path.relative_to(BACKEND_DIR))
        for path in TESTS_DIR.rglob("test_*.py")
        if path.relative_to(TESTS_DIR).parts[0] not in ("integration", "migrations")
    )


# --- The list ----------------------------------------------------------------


def test_list_matches_the_scan() -> None:
    found = light.scan()
    listed = set(light.LIGHT_TESTS)
    assert not found - listed, (
        f"light test files missing from LIGHT_TESTS: {sorted(found - listed)}. "
        "Add them to backend/tests/_light_tests.py."
    )
    assert not listed - found, (
        f"LIGHT_TESTS holds files the scan does not find: {sorted(listed - found)}. "
        "Remove them from backend/tests/_light_tests.py."
    )


def test_list_is_sorted_unique_and_part_of_the_outside_list() -> None:
    assert list(light.LIGHT_TESTS) == sorted(set(light.LIGHT_TESTS))
    assert set(light.LIGHT_TESTS) <= set(outside.OUTSIDE_BACKEND_TESTS)
    assert light.LIGHT_TESTS


def test_six_shards_plus_the_light_set_hold_every_unit_file_once() -> None:
    files = _ci_unit_files()
    heavy = light.exclude(files)
    shards = splitter.split(heavy, splitter.load_durations(), UNIT_SHARDS)
    together = [name for shard in shards for name in shard] + list(light.LIGHT_TESTS)

    assert len(together) == len(set(together)), "a file runs twice"
    assert sorted(together) == files
    assert all(shards)
    assert not set(light.LIGHT_TESTS) & {name for shard in shards for name in shard}


# --- The scan rule -----------------------------------------------------------

_READS_ROOT = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[3]\n"


def _fake_backend(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = tmp_path / "backend" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path / "backend" / "tests"


def test_scan_keeps_only_outside_files_without_heavy_imports(tmp_path: Path) -> None:
    tests_dir = _fake_backend(
        tmp_path,
        {
            "tests/__init__.py": "",
            "tests/_product_helper.py": "from meho_backplane.app import app\n",
            "tests/_middle_helper.py": "from tests._product_helper import app\n",
            "tests/_plain_helper.py": "import json\n",
            "tests/helpers/__init__.py": "import meho_backplane\n",
            "tests/helpers/paths.py": "X = 1\n",
            "scripts/__init__.py": "",
            "scripts/render.py": "def render():\n    from meho_backplane import x\n",
            "tests/test_light.py": _READS_ROOT + "from tests import _plain_helper\n",
            "tests/test_direct.py": _READS_ROOT + "import meho_backplane.app\n",
            "tests/test_through_two.py": _READS_ROOT + "from tests._middle_helper import app\n",
            "tests/test_multi_line.py": _READS_ROOT
            + "from tests import (\n    _plain_helper,\n    _product_helper,\n)\n",
            "tests/test_package.py": _READS_ROOT + "from tests.helpers import paths\n",
            "tests/test_script.py": _READS_ROOT + "from scripts.render import render\n",
            "tests/test_inside_only.py": "from tests import _plain_helper\n",
            "tests/test_container.py": _READS_ROOT
            + "def f():\n    from testcontainers.core.config import testcontainers_config\n",
            "tests/test_docker.py": _READS_ROOT + "import docker.errors\n",
            "tests/test_two_names.py": _READS_ROOT + "import json, meho_backplane\n",
        },
    )

    assert light.scan(tests_dir) == {"tests/test_light.py"}


# --- The command line --------------------------------------------------------


def test_cli_prints_the_list(capfd: pytest.CaptureFixture[str]) -> None:
    assert light._main([]) == 0
    assert capfd.readouterr().out.split() == list(light.LIGHT_TESTS)


def test_cli_exclude_drops_the_light_files(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    first = light.LIGHT_TESTS[0]
    monkeypatch.setattr("sys.stdin", io.StringIO(f"tests/test_b.py\n{first}\ntests/test_a.py\n"))
    assert light._main(["--exclude"]) == 0
    assert capfd.readouterr().out.split() == ["tests/test_b.py", "tests/test_a.py"]


def test_cli_fails_on_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(light, "LIGHT_TESTS", ())
    assert light._main([]) == 1
    assert light._main(["--exclude"]) == 1


def test_cli_rejects_an_unknown_argument() -> None:
    assert light._main(["--light"]) == 2


# --- The CI job and the shard filter -----------------------------------------


def test_light_job_runs_whenever_the_unit_shards_run() -> None:
    jobs = _jobs()
    job = jobs["python-light-tests"]
    assert job["needs"] == "changes"
    assert " ".join(job["if"].split()) == " ".join(jobs["python-unit-shard"]["if"].split())
    assert job["runs-on"] == jobs["python-lint"]["runs-on"]
    assert job["permissions"] == {"contents": "read"}
    assert "python-light-tests" in jobs["python-unit-lane"]["needs"]


def test_light_job_checks_its_skipped_tests() -> None:
    run = _step("python-light-tests", "Check the skipped tests of the light tests")["run"]
    assert "tests/_skip_limit_check.py --lane unit" in run
    assert '--selection "${RUNNER_TEMP}/light-files.txt" pytest-light.xml' in run
    assert "--without-secrets" not in run
    pytest_run = _step("python-light-tests", "Pytest (light tests)")["run"]
    assert "--junitxml=pytest-light.xml" in pytest_run
    assert "-o junit_family=xunit1" in pytest_run


def _fake_uv(tmp_path: Path, *, list_exit: int, list_output: str) -> Path:
    """A ``uv`` that answers the light list command and records a pytest run."""
    tool_dir = tmp_path / "bin"
    tool_dir.mkdir()
    marker = tmp_path / "pytest-ran"
    uv = tool_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'case " $* " in\n'
        f'  *" tests/_light_tests.py"*) printf "%b" "{list_output}"; exit {list_exit} ;;\n'
        f'  *" pytest "*) touch "{marker}"; exit 0 ;;\n'
        '  *" tests/_unit_shard_split.py "*) cat; exit 0 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    uv.chmod(0o755)
    return tool_dir


def _bash_4_or_newer() -> str | None:
    """The bash on the PATH of the test run, when its major version is 4 or more.

    The shell steps use ``mapfile``, which bash 3.2 (the macOS default) lacks.
    Found before _run_step replaces PATH.
    """
    bash = shutil.which("bash")
    if bash is None:
        return None
    major = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", "echo ${BASH_VERSINFO[0]}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bash if major.isdigit() and int(major) >= 4 else None


_BASH = _bash_4_or_newer()
_NEEDS_BASH_4 = pytest.mark.skipif(_BASH is None, reason="needs bash 4 or newer")


def _run_step(
    tmp_path: Path, script: str, tool_dir: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    (work / "tests" / "test_a.py").write_text("")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    path = tmp_path / "step.sh"
    path.write_text(script)
    return subprocess.run(
        [str(_BASH), "--noprofile", "--norc", "-eo", "pipefail", str(path)],
        cwd=work,
        env={
            "PATH": f"{tool_dir}:/usr/bin:/bin",
            "RUNNER_TEMP": str(runner_temp),
            **(env or {}),
        },
        capture_output=True,
        text=True,
        check=False,
    )


@_NEEDS_BASH_4
@pytest.mark.parametrize(
    ("list_exit", "list_output", "passes"),
    [
        (0, "tests/test_a.py\\n", True),
        # The list command fails: the step fails, pytest never starts.
        (1, "tests/test_a.py\\n", False),
        # The list is empty: the step fails, pytest never starts.
        (0, "", False),
    ],
)
def test_light_pytest_step_fails_closed(
    tmp_path: Path, list_exit: int, list_output: str, passes: bool
) -> None:
    script = _step("python-light-tests", "Pytest (light tests)")["run"]
    tool_dir = _fake_uv(tmp_path, list_exit=list_exit, list_output=list_output)
    result = _run_step(tmp_path, script, tool_dir)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert (tmp_path / "pytest-ran").exists() is passes


def _shard_script() -> str:
    script = cast(
        "str", _step("python-unit-shard", "Pytest (unit shard ${{ matrix.shard }}/6)")["run"]
    )
    return script.replace("${{ matrix.shard }}", "1")


def test_shard_step_leaves_the_light_set_out_on_a_full_run_only() -> None:
    script = _shard_script()
    full_run = script[script.index("\nelse\n") : script.index("\nfi\n")]
    assert "uv run python tests/_light_tests.py --exclude <" in full_run
    assert full_run.index("_light_tests.py --exclude") < full_run.index("_unit_shard_split.py")
    picked = script[: script.index("\nelse\n")]
    assert "_light_tests.py" not in picked
    # The hosted, second-site and third-site shard jobs share the same step.
    for job in (
        "python-unit-shard-hosted",
        "python-unit-shard-second-site",
        "python-unit-shard-third-site",
    ):
        step = _step(job, "Pytest (unit shard ${{ matrix.shard }}/6)")
        assert step["run"].replace("${{ matrix.shard }}", "1") == script


@_NEEDS_BASH_4
@pytest.mark.parametrize(("filter_exit", "passes"), [(0, True), (1, False)])
def test_shard_step_fails_when_the_light_filter_fails(
    tmp_path: Path, filter_exit: int, passes: bool
) -> None:
    tool_dir = _fake_uv(tmp_path, list_exit=filter_exit, list_output="tests/test_a.py\\n")
    env = {
        "MEHO_CI_PROGRESS_DIR": str(tmp_path / "progress"),
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "",
    }
    result = _run_step(tmp_path, _shard_script(), tool_dir, env)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert (tmp_path / "pytest-ran").exists() is passes
