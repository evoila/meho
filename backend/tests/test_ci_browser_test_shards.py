# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the two halves of ``scripts/browser-tests.sh``.

The real script runs here with a stand-in for ``uv`` that writes down each
command, so no browser starts. The promises:

* the two shards together run every file in ``tests/browser/``, none twice;
* the page-freeze test runs once, alone, in the shard that has its file;
* a wrong ``--shard`` value stops the script before it installs anything;
* a failed test run fails the script;
* the workflow runs both shards.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "browser-tests.sh"
_WORKFLOW = _ROOT / ".github" / "workflows" / "topology-browser.yml"
_BROWSER_DIR = _ROOT / "backend" / "tests" / "browser"
_FREEZE = "test_opening_a_card_does_not_freeze_the_page"
_ESTATE = "tests/browser/estate_browser.py"


def _run(
    tmp_path: Path, *args: str, fail_on: str = ""
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Run a copy of the script; return its result and each ``uv`` command."""
    root = tmp_path / "repo"
    shutil.rmtree(root, ignore_errors=True)
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    script = shutil.copy(_SCRIPT, root / "scripts")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = root / "uv.log"
    log.touch()
    # One line for each command, its arguments separated by tabs.
    (fake_bin / "uv").write_text(
        "#!/bin/bash\n"
        '(IFS=$\'\\t\'; echo "$*" >> "$UV_LOG")\n'
        'if [ -n "$FAIL_ON" ] && [[ "$*" == *"$FAIL_ON"* ]]; then exit 1; fi\n'
    )
    (fake_bin / "tailwind").write_text("#!/bin/bash\n")
    for tool in fake_bin.iterdir():
        tool.chmod(0o755)
    result = subprocess.run(
        ["bash", str(script), *args],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "TAILWIND_BIN": str(fake_bin / "tailwind"),
            "UV_LOG": str(log),
            "FAIL_ON": fail_on,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, [line.split("\t") for line in log.read_text().splitlines()]


def _pytest_runs(commands: list[list[str]]) -> list[list[str]]:
    return [command for command in commands if "pytest" in command]


def _files(command: list[str]) -> list[str]:
    return [arg for arg in command if arg.startswith("tests/browser/")]


def _test_files_on_disk() -> list[str]:
    return sorted(
        f"tests/browser/{path.name}"
        for path in _BROWSER_DIR.glob("*.py")
        if re.search(r"^\s*(async )?def test_", path.read_text(encoding="utf-8"), re.MULTILINE)
    )


def test_the_two_shards_run_every_browser_test_file_once(tmp_path: Path) -> None:
    halves = []
    for shard in ("1/2", "2/2"):
        result, commands = _run(tmp_path, "--shard", shard)
        assert result.returncode == 0, result.stderr
        halves.append(_files(_pytest_runs(commands)[0]))
    assert all(halves), "a shard has no test files"
    assert sorted(halves[0] + halves[1]) == _test_files_on_disk()


def test_without_a_shard_all_files_run(tmp_path: Path) -> None:
    result, commands = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert sorted(_files(_pytest_runs(commands)[0])) == _test_files_on_disk()


def test_the_freeze_test_runs_once_and_alone(tmp_path: Path) -> None:
    alone = []
    for shard in ("1/2", "2/2"):
        _, commands = _run(tmp_path, "--shard", shard)
        batch, *rest = _pytest_runs(commands)
        assert f"not {_FREEZE}" in batch
        assert (_ESTATE in batch) == bool(rest)
        alone += rest
    assert len(alone) == 1
    assert _files(alone[0]) == [_ESTATE]
    assert _FREEZE in alone[0]
    assert "-n" not in alone[0]


def test_pytest_options_go_to_the_chosen_shard(tmp_path: Path) -> None:
    _, plain = _run(tmp_path, "--shard", "2/2")
    result, commands = _run(tmp_path, "--shard", "2/2", "-k", "two words")
    assert result.returncode == 0, result.stderr
    (only,) = _pytest_runs(commands)
    assert only[-2:] == ["-k", "two words"]
    assert _files(only) == _files(_pytest_runs(plain)[0])


@pytest.mark.parametrize(
    "args",
    [
        ("--shard",),
        ("--shard", ""),
        ("--shard", "0/2"),
        ("--shard", "3/2"),
        ("--shard", "1/3"),
        ("--shard", "1"),
        ("--shard", " 1/2"),
        ("--shard", "-k", "dense"),
    ],
)
def test_a_wrong_shard_stops_before_any_work(tmp_path: Path, args: tuple[str, ...]) -> None:
    result, commands = _run(tmp_path, *args)
    assert result.returncode == 2
    assert "--shard must be 1/2 or 2/2" in result.stderr
    assert commands == []


@pytest.mark.parametrize("fail_on", ["playwright", f"not {_FREEZE}", f"-k {_FREEZE}"])
def test_a_failed_step_fails_the_script(tmp_path: Path, fail_on: str) -> None:
    result, _ = _run(tmp_path, "--shard", "1/2", fail_on=fail_on)
    assert result.returncode != 0


def test_the_workflow_runs_both_shards() -> None:
    job = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["browser"]
    assert job["strategy"]["matrix"] == {"shard": ["1/2", "2/2"]}
    assert job["strategy"]["fail-fast"] is False
    assert job["timeout-minutes"] == 25
    assert job["steps"][-1]["run"] == "./scripts/browser-tests.sh --shard ${{ matrix.shard }}"
