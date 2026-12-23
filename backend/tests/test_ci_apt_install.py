# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""CI installs Ubuntu packages with ``scripts/ci/apt_install.sh``.

The Ubuntu package mirror sometimes answers with an error for a minute
(``E: Failed to fetch .../InRelease`` with answer 520 or 522). A job that
ran ``apt-get`` once then failed, and its pull request left the merge
queue. So:

1. The script tries ``apt-get update`` and ``apt-get install`` up to five
   times, and waits 10, 20, 40 and 60 seconds between the tries. After the
   last try it fails with apt's exit code, and apt's own error is in the log.
2. Every workflow step that runs ``apt-get`` uses the script, except the
   steps named in ``_OWN_APT_STEPS``.

The script tests use a stand-in ``apt-get``, ``sudo``, ``sleep`` and ``id``
on the PATH.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "ci" / "apt_install.sh"
_MIRROR_ERROR = "E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/noble/InRelease  520"

# Steps that keep their own apt commands:
# - "Install PHP CLI", "Install the GBK locale data", and "Install gawk and
#   busybox" have their own two tries and short per-file apt timeouts (plus
#   package caches for PHP and locales) with step time limits set for those
#   tries.
# - The quality gate job must not run any file from its checkout.
_OWN_APT_STEPS = {
    ("ci.yml", "Install PHP CLI"),
    ("ci.yml", "Install the GBK locale data"),
    ("ci.yml", "Install gawk and busybox"),
    ("quality-gate.yml", "Ensure dirmngr is available (for sonar-scanner GPG verify)"),
}

# Each call of the stand-in apt-get takes the next line of the plan file
# ("ok" or "fail"); the last line repeats.
_FAKE_APT = """#!/bin/bash
echo "apt-get DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-} $*" >> "$CALLS"
step="$(head -n 1 "$PLAN")"
if [[ "$(wc -l < "$PLAN")" -gt 1 ]]; then
  sed -i 1d "$PLAN"
fi
if [[ "$step" == ok ]]; then
  exit 0
fi
echo "$MIRROR_ERROR" >&2
exit 100
"""

_FAKE_SUDO = """#!/bin/bash
echo "sudo $*" >> "$CALLS"
[[ "$1" == -n ]] && shift
exec "$@"
"""

_FAKE_SLEEP = """#!/bin/bash
echo "sleep $1" >> "$CALLS"
"""

_FAKE_ID = """#!/bin/bash
echo "$FAKE_UID"
"""


def _run(
    tmp_path: Path, plan: list[str], *packages: str, uid: str = "1001"
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (
        ("apt-get", _FAKE_APT),
        ("sudo", _FAKE_SUDO),
        ("sleep", _FAKE_SLEEP),
        ("id", _FAKE_ID),
    ):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    for tool in ("bash", "env", "head", "wc", "sed"):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} is needed")
        (bin_dir / tool).symlink_to(found)
    calls = tmp_path / "calls.log"
    calls.touch()
    plan_file = tmp_path / "plan"
    plan_file.write_text("".join(f"{step}\n" for step in plan))
    done = subprocess.run(
        ["bash", str(_SCRIPT), *packages],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            "PATH": str(bin_dir),
            "CALLS": str(calls),
            "PLAN": str(plan_file),
            "MIRROR_ERROR": _MIRROR_ERROR,
            "FAKE_UID": uid,
        },
    )
    return done, calls.read_text().splitlines()


def _apt_calls(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("apt-get ")]


def _sleeps(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("sleep ")]


def test_success_on_the_first_try_does_not_wait(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, ["ok"], "make")

    assert done.returncode == 0, done.stderr
    assert _apt_calls(calls) == [
        "apt-get DEBIAN_FRONTEND=noninteractive update -y",
        "apt-get DEBIAN_FRONTEND=noninteractive install -y --no-install-recommends make",
    ]
    assert _sleeps(calls) == []
    assert "sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update -y" in calls


def test_mirror_that_fails_twice_then_works_succeeds_after_waits(tmp_path: Path) -> None:
    # Update and install both fail in tries 1 and 2; try 3 works.
    plan = ["fail", "fail", "fail", "fail", "ok", "ok"]
    done, calls = _run(tmp_path, plan, "gcc", "libc6-dev")

    assert done.returncode == 0, done.stderr
    assert len(_apt_calls(calls)) == 6
    assert _sleeps(calls) == ["sleep 10", "sleep 20"]
    assert "try 1 of 5" in done.stdout
    assert "try 2 of 5" in done.stdout
    assert "::error::" not in done.stdout


def test_mirror_that_always_fails_fails_after_the_last_try_with_the_real_error(
    tmp_path: Path,
) -> None:
    done, calls = _run(tmp_path, ["fail"], "make")

    assert done.returncode == 100
    installs = [line for line in _apt_calls(calls) if " install " in line]
    assert len(installs) == 5
    assert _sleeps(calls) == ["sleep 10", "sleep 20", "sleep 40", "sleep 60"]
    assert _MIRROR_ERROR in done.stderr
    assert "::error::apt-get install make failed after 5 tries" in done.stdout


def test_failed_update_is_a_warning_when_the_install_works(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, ["fail", "ok"], "jq")

    assert done.returncode == 0, done.stderr
    assert len(_apt_calls(calls)) == 2
    assert _sleeps(calls) == []
    assert "::warning::apt-get update failed (try 1 of 5)" in done.stdout


def test_root_job_runs_apt_without_sudo(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, ["ok"], "gettext-base", uid="0")

    assert done.returncode == 0, done.stderr
    assert not [line for line in calls if line.startswith("sudo ")]
    assert len(_apt_calls(calls)) == 2


def test_no_package_is_a_usage_error(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, ["ok"])

    assert done.returncode == 2
    assert "usage:" in done.stderr
    assert _apt_calls(calls) == []


_APT_LINE = re.compile(r"^(?!\s*#).*\bapt-get\b", re.MULTILINE)


def _steps(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        steps = node.get("steps")
        if isinstance(steps, list):
            yield from (step for step in steps if isinstance(step, dict))
        for value in node.values():
            yield from _steps(value)
    elif isinstance(node, list):
        for value in node:
            yield from _steps(value)


def _apt_steps() -> Iterator[tuple[str, str, str]]:
    files = sorted((_REPO / ".github" / "workflows").glob("*.yml"))
    files += sorted((_REPO / ".github" / "actions").glob("*/action.yml"))
    for path in files:
        doc = yaml.safe_load(path.read_text())
        for step in _steps(doc):
            run = step.get("run")
            if isinstance(run, str) and _APT_LINE.search(run):
                yield path.name, str(step.get("name", "")), run


def test_every_apt_step_uses_the_shared_script() -> None:
    found = {(file, name) for file, name, _run in _apt_steps()}

    assert found >= _OWN_APT_STEPS, "a step in _OWN_APT_STEPS was renamed or removed"
    wrong = sorted(found - _OWN_APT_STEPS)
    assert wrong == [], f"these steps run apt-get without scripts/ci/apt_install.sh: {wrong}"


@pytest.mark.parametrize(
    ("run", "found"),
    [
        ("apt-get update\napt-get install -y make\n", True),
        ("  apt-get install -y make\n", True),
        ("sudo apt-get install -y make\n", True),
        ("# apt-get install -y make\n", False),
        ("bash scripts/ci/apt_install.sh make\n", False),
    ],
)
def test_the_workflow_check_finds_every_apt_get_line(run: str, found: bool) -> None:
    assert bool(_APT_LINE.search(run)) is found
