# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A pull request runs the integration test files it adds or changes.

* ``tests/_integration_pr_select.py`` picks what runs: nothing, the changed
  test files (up to a limit), the shards that hold them, or all four shards
  when a shared helper changed.
* The job ``python-integration-pr`` runs it on the heavy pool, with the same
  steps and settings as the merge-queue shards. A fork never starts it.
* The required check ``Python (ruff + mypy + pytest)`` needs it: red when it
  fails, green when it is skipped because nothing was picked.

The workflow tests run the real step scripts from ``.github/workflows/ci.yml``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests._integration_pr_select import (
    DURATIONS,
    FILE_LIMIT,
    SHARDS,
    all_test_files,
    select,
)
from tests._unit_shard_split import load_durations, split
from tests.test_ci_backend_python_skip import _REPO_ROOT, _bash, _fan_in, _git, _jobs
from tests.test_ci_fork_runner_isolation import _FORK_GUARD, _job_is_safe

_JOB = "python-integration-pr"
_SHARD_JOB = "python-integration-shard"
_PREFIX = "backend/tests/integration/"
_ALL = ["1", "2", "3", "4"]


def _test_files() -> list[str]:
    return all_test_files()


def _durations() -> dict[str, float]:
    return load_durations(DURATIONS)


def _pick(changed: list[str]) -> tuple[list[str], list[str]]:
    selection = select(changed, _test_files(), _durations())
    return selection.legs, selection.files


# --- The pick tool -----------------------------------------------------------


def test_one_changed_test_file_selects_that_file() -> None:
    name = _test_files()[0]
    assert _pick([f"backend/{name}", "backend/src/meho_backplane/x.py"]) == (["files"], [name])


def test_changed_test_files_up_to_the_limit_run_in_one_leg() -> None:
    names = _test_files()[:FILE_LIMIT]
    assert _pick([f"backend/{n}" for n in reversed(names)]) == (["files"], sorted(names))


def test_above_the_limit_the_shards_that_hold_the_files_run() -> None:
    names = _test_files()[: FILE_LIMIT + 1]
    legs, files = _pick([f"backend/{n}" for n in names])
    shards = split(_test_files(), _durations(), SHARDS)
    expected = [str(i + 1) for i, shard in enumerate(shards) if set(names) & set(shard)]
    assert files == []
    assert legs == expected


@pytest.mark.parametrize(
    "helper",
    [
        "conftest.py",
        "__init__.py",
        "_image_tags.py",
        "_fixtures/meho-integration-realm.json",
        "_fixtures/notes.md",
        "README.md",
    ],
)
def test_a_changed_helper_selects_all_shards(helper: str) -> None:
    assert _pick([f"{_PREFIX}{helper}", f"backend/{_test_files()[0]}"]) == (_ALL, [])


def test_a_changed_markdown_fixture_alone_selects_all_shards() -> None:
    assert _pick([f"{_PREFIX}_fixtures/notes.md"]) == (_ALL, [])


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(["backend/src/meho_backplane/main.py", "docs/x.md"], id="no-integration-file"),
        pytest.param(["backend/tests/notes.md"], id="markdown-outside-the-folder"),
        pytest.param([f"{_PREFIX}test_gone_pg.py"], id="deleted-test-file"),
        pytest.param(["backend/tests/test_integration_like.py"], id="unit-test"),
        pytest.param([], id="empty"),
    ],
)
def test_no_integration_file_selects_nothing(changed: list[str]) -> None:
    assert _pick(changed) == ([], [])


@pytest.mark.parametrize(
    "path",
    [
        f"{_PREFIX}test_a b.py",
        f"{_PREFIX}test_$(id).py",
        f'"{_PREFIX}test_\\303\\251.py"',
        f"{_PREFIX}../test_x.py",
    ],
)
def test_a_path_that_is_not_plain_selects_all_shards(path: str) -> None:
    assert _pick([path]) == (_ALL, [])


def test_the_tool_prints_the_outputs(tmp_path: Path) -> None:
    name = _test_files()[0]
    result = subprocess.run(
        ["python3", str(_REPO_ROOT / "backend/tests/_integration_pr_select.py")],
        input=f"backend/{name}\n",
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    )
    assert result.stdout.splitlines() == [
        'integration_pr_legs=["files"]',
        f"integration_pr_files={name}",
    ]


def test_the_shard_count_matches_the_merge_queue_job() -> None:
    assert _jobs()[_SHARD_JOB]["strategy"]["matrix"]["shard"] == list(range(1, SHARDS + 1))


# --- The `changes` step ------------------------------------------------------


def _changes_step() -> dict[str, Any]:
    return next(s for s in _jobs()["changes"]["steps"] if s.get("id") == "integration-pr")


def _run_changes_step(tmp_path: Path, changed: list[str], *, tool: str | None = None) -> str:
    repo = tmp_path / "repo"
    tests = repo / "backend" / "tests"
    tests.mkdir(parents=True)
    for name in ("_integration_pr_select.py", "_unit_shard_split.py"):
        (tests / name).write_text((_REPO_ROOT / "backend/tests" / name).read_text())
    if tool is not None:
        (tests / "_integration_pr_select.py").write_text(tool)
    (tests / "_integration_shard_durations.json").write_text(DURATIONS.read_text())
    (tests / "integration").mkdir()
    (tests / "integration" / "test_kept_pg.py").write_text("base\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    for name in changed:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    output = tmp_path / "github_output"
    output.write_text("")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = {"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(runner_temp)}
    result = _bash(_changes_step()["run"], repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    return output.read_text()


pytest_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest_git
def test_changes_step_writes_the_picked_file(tmp_path: Path) -> None:
    out = _run_changes_step(tmp_path, [f"{_PREFIX}test_kept_pg.py"])
    assert out.splitlines() == [
        'integration_pr_legs=["files"]',
        "integration_pr_files=tests/integration/test_kept_pg.py",
    ]


@pytest_git
def test_changes_step_writes_nothing_without_an_integration_file(tmp_path: Path) -> None:
    out = _run_changes_step(tmp_path, ["backend/src/x.py"])
    assert out.splitlines() == ["integration_pr_legs=", "integration_pr_files="]


@pytest_git
def test_changes_step_runs_all_shards_when_the_tool_fails(tmp_path: Path) -> None:
    out = _run_changes_step(tmp_path, ["backend/src/x.py"], tool="raise SystemExit(3)\n")
    assert out.splitlines() == ['integration_pr_legs=["1", "2", "3", "4"]', "integration_pr_files="]


def test_changes_step_skips_forks_and_the_merge_queue() -> None:
    condition = " ".join(str(_changes_step()["if"]).split())
    assert condition == (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository"
    )
    outputs = _jobs()["changes"]["outputs"]
    assert outputs["integration_pr_legs"] == (
        # Empty when this run reuses an earlier full green run (#7104).
        "${{ steps.carry-over.outputs.carried_over != 'true'"
        " && steps.integration-pr.outputs.integration_pr_legs || '' }}"
    )


# --- The job -----------------------------------------------------------------


def test_a_fork_pull_request_never_starts_the_job() -> None:
    job = _jobs()[_JOB]
    condition = " ".join(str(job["if"]).split())
    assert condition == (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "needs.changes.outputs.integration_pr_legs != ''"
    )
    assert "||" not in condition
    assert _FORK_GUARD in condition
    assert _job_is_safe(job, {"pull_request", "merge_group"})


def test_the_job_name_is_fixed_so_a_skipped_job_reads_well() -> None:
    # GitHub does not fill in an expression in the name of a skipped matrix
    # job, so a skipped job would show the raw expression. A fixed name gets
    # the leg added by GitHub when the job runs.
    name = str(_jobs()[_JOB]["name"])
    assert name == "Python integration tests of this pull request"
    assert "${{" not in name


def test_the_job_runs_on_the_heavy_pool_of_the_pull_request_unit_shards() -> None:
    unit = str(_jobs()["python-unit-shard"]["runs-on"])
    assert _jobs()[_JOB]["runs-on"] == "meho-runners-ci-heavy"
    assert "|| 'meho-runners-ci-heavy' }}" in unit


def test_the_job_uses_the_settings_and_steps_of_the_merge_queue_shards() -> None:
    job, shard = _jobs()[_JOB], _jobs()[_SHARD_JOB]
    assert job["env"] == shard["env"]
    assert job["timeout-minutes"] == shard["timeout-minutes"]

    def same(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [s for s in steps if not str(s.get("name", "")).startswith(("Pytest", "Upload"))]

    assert same(job["steps"]) == same(shard["steps"])
    pr_pytest = next(s for s in job["steps"] if str(s["name"]).startswith("Pytest"))
    shard_pytest = next(s for s in shard["steps"] if str(s["name"]).startswith("Pytest"))
    pr_env = dict(pr_pytest["env"])
    assert pr_env.pop("LEG") == "${{ matrix.leg }}"
    assert pr_env.pop("INTEGRATION_FILES") == "${{ needs.changes.outputs.integration_pr_files }}"
    assert pr_env == shard_pytest["env"]
    for part in (
        "uv run pytest -x -rs -o junit_family=xunit1",
        "--junitxml=pytest-integration-shard.xml",
        "--durations tests/_integration_shard_durations.json",
    ):
        assert part in pr_pytest["run"]
        assert part in shard_pytest["run"]
    assert "${{" not in pr_pytest["run"]


def test_the_merge_queue_still_runs_every_shard() -> None:
    assert _jobs()[_SHARD_JOB]["if"] == "github.event_name != 'pull_request'"


def _pytest_step_script(leg: str, files: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    step = next(s for s in _jobs()[_JOB]["steps"] if str(s["name"]).startswith("Pytest"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # A stand-in `uv` that prints its arguments, one per line.
    (bin_dir / "uv").write_text('#!/bin/sh\nfor a in "$@"; do echo "arg:$a"; done\n')
    (bin_dir / "uv").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "LEG": leg,
        "INTEGRATION_FILES": files,
        "MEHO_CI_PROGRESS_DIR": str(tmp_path / "progress"),
        "RUNNER_TEMP": str(tmp_path),
    }
    return _bash(step["run"], tmp_path, env)


def test_the_files_leg_passes_each_file_to_pytest(tmp_path: Path) -> None:
    files = "tests/integration/test_a.py tests/integration/test_b.py"
    result = _pytest_step_script("files", files, tmp_path)
    assert result.returncode == 0, result.stderr
    args = [line[4:] for line in result.stdout.splitlines() if line.startswith("arg:")]
    assert args[-2:] == ["tests/integration/test_a.py", "tests/integration/test_b.py"]


def test_the_files_leg_fails_without_files(tmp_path: Path) -> None:
    result = _pytest_step_script("files", "", tmp_path)
    assert result.returncode != 0


# --- The required unit lane ----------------------------------------------------


def test_the_unit_lane_needs_the_job() -> None:
    lane = _jobs()["python-unit-lane"]
    assert _JOB in lane["needs"]
    step = lane["steps"][0]
    assert step["env"]["INTEGRATION_PR_RESULT"] == f"${{{{ needs.{_JOB}.result }}}}"
    assert step["env"]["CHANGES_INTEGRATION_PR_LEGS"] == (
        "${{ needs.changes.outputs.integration_pr_legs }}"
    )


@pytest.mark.parametrize(
    ("legs", "result", "passes"),
    [
        # Nothing picked: the job is skipped and the check is green.
        ("", "skipped", True),
        ("", "success", False),
        ("", "failure", False),
        # Picked: the job must pass.
        ('["files"]', "success", True),
        ('["files"]', "failure", False),
        ('["files"]', "cancelled", False),
        ('["files"]', "skipped", False),
        ('["1", "3"]', "success", True),
        ('["1", "3"]', "failure", False),
    ],
)
def test_the_unit_lane_reads_the_job_result(
    tmp_path: Path, legs: str, result: str, passes: bool
) -> None:
    run = _fan_in(
        tmp_path,
        docs_only="false",
        backend_python="true",
        lint="success",
        shards="success",
        outside="skipped",
        env={"CHANGES_INTEGRATION_PR_LEGS": legs, "INTEGRATION_PR_RESULT": result},
    )
    assert (run.returncode == 0) is passes, run.stdout + run.stderr
