# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behaviour and wiring tests for the "Install gawk and busybox" unit-shard step.

``tests/test_connectors_logs_read_limits.py`` runs the log-read awk scripts
under ``gawk``, ``mawk``, and ``busybox awk`` and skips when ``gawk`` or
``busybox`` is missing. ``tests/_skip_limits.json`` allows 0 skips for that
file, so alternate runner site images that ship only ``mawk`` fail the shard.

These tests check that:
1. Every unit shard job (including second-site, third-site, and GitHub-hosted)
   runs the shared ``&unit-awk-install`` step before pytest and names no secret.
2. The real ``run:`` script takes the fast 0 ms path when both tools exist,
   installs ``gawk`` and ``busybox`` with short apt timeouts when either is
   missing, keeps ``/usr/bin/mawk`` as the default ``awk`` alternative, checks
   all three tools, and fails closed with ``SETUP FAILURE`` after 2 failed tries.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_STEP_NAME = "Install gawk and busybox"
_UNIT_SHARD_JOBS = (
    "python-unit-shard",
    "python-unit-shard-second-site",
    "python-unit-shard-third-site",
    "python-unit-shard-hosted",
)

_FAKE_APT = """#!/bin/bash
echo "apt-get $*" >> "$FAKE_LOG"
case " $* " in
  *" update "*)
    case " $* " in
      *Acquire::http::Timeout=10*) exit "${APT_UPDATE_RC:-100}" ;;
      *) sleep 30 ;;
    esac
    ;;
  *" install "*)
    if [ "${APT_INSTALL_OK:-1}" = "1" ]; then
      printf '#!/bin/bash\\necho "GNU Awk 5.2.1"\\n' > "$FAKE_BIN/gawk"
      chmod +x "$FAKE_BIN/gawk"
      if [ "${BUSY_OK:-1}" = "1" ]; then
        printf '#!/bin/bash\\necho "ok"\\n' > "$FAKE_BIN/busybox"
      else
        printf '#!/bin/bash\\nexit 1\\n' > "$FAKE_BIN/busybox"
      fi
      chmod +x "$FAKE_BIN/busybox"
      exit 0
    fi
    echo "E: Unable to locate package gawk" >&2
    exit 100
    ;;
esac
"""

_FAKE_UPDATE_ALTERNATIVES = """#!/bin/bash
echo "update-alternatives $*" >> "$FAKE_LOG"
exit "${UPDATE_ALT_RC:-0}"
"""

_FAKE_SUDO = """#!/bin/bash
while [ $# -gt 0 ]; do
  case "$1" in
    -n) shift ;;
    *=*) shift ;;
    *) break ;;
  esac
done
exec "$@"
"""

_FAKE_TIMEOUT = """#!/bin/bash
shift
exec timeout.real 3 "$@"
"""


def _jobs() -> dict[str, Any]:
    doc = yaml.safe_load(_WORKFLOW.read_text())
    return cast(dict[str, Any], doc["jobs"])


def _step_script() -> str:
    jobs = _jobs()
    found = [
        step["run"]
        for job in jobs.values()
        for step in job.get("steps", [])
        if step.get("name") == _STEP_NAME
    ]
    assert len(set(found)) == 1, "ci.yml must have exactly one Install gawk and busybox step"
    return cast("str", found[0])


def _run_step(
    tmp_path: Path,
    *,
    with_gawk: bool = False,
    with_busybox: bool = False,
    with_mawk: bool = True,
    **env: str,
) -> tuple[subprocess.CompletedProcess[str], str]:
    real_timeout = shutil.which("timeout")
    real_bash = shutil.which("bash")
    if real_timeout is None or real_bash is None:
        pytest.skip("bash and timeout are needed")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (
        ("apt-get", _FAKE_APT),
        ("update-alternatives", _FAKE_UPDATE_ALTERNATIVES),
        ("sudo", _FAKE_SUDO),
        ("timeout", _FAKE_TIMEOUT),
    ):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (bin_dir / "timeout.real").symlink_to(real_timeout)
    (bin_dir / "bash").symlink_to(real_bash)
    for tool in ("sleep", "chmod", "printf"):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} is needed")
        (bin_dir / tool).symlink_to(found)
    if with_gawk:
        (bin_dir / "gawk").write_text('#!/bin/bash\necho "GNU Awk 5.2.1"\n')
        (bin_dir / "gawk").chmod(0o755)
    if with_busybox:
        (bin_dir / "busybox").write_text('#!/bin/bash\necho "ok"\n')
        (bin_dir / "busybox").chmod(0o755)
    if with_mawk:
        (bin_dir / "mawk").write_text('#!/bin/bash\necho "mawk 1.3.4"\n')
        (bin_dir / "mawk").chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    script = tmp_path / "step.sh"
    script.write_text(_step_script())
    done = subprocess.run(
        [real_bash, "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": str(bin_dir),
            "FAKE_LOG": str(log),
            "FAKE_BIN": str(bin_dir),
            **env,
        },
        check=False,
    )
    return done, log.read_text()


@pytest.mark.parametrize("job_name", _UNIT_SHARD_JOBS)
def test_unit_shard_job_installs_awk_tools_before_pytest_without_secrets(job_name: str) -> None:
    steps = _jobs()[job_name]["steps"]
    awk_indices = [i for i, s in enumerate(steps) if s.get("name") == _STEP_NAME]
    pytest_indices = [
        i for i, s in enumerate(steps) if str(s.get("name", "")).startswith("Pytest (")
    ]
    assert len(awk_indices) == 1, f"{job_name} must have exactly one {_STEP_NAME!r} step"
    assert len(pytest_indices) == 1, f"{job_name} must have exactly one Pytest step"
    assert awk_indices[0] < pytest_indices[0], f"{job_name}: {_STEP_NAME} must run before pytest"

    step = steps[awk_indices[0]]
    serialized = yaml.safe_dump(step)
    assert "secrets." not in serialized
    assert "env" not in step


def test_gawk_and_busybox_already_on_runner_skips_apt(tmp_path: Path) -> None:
    done, log = _run_step(tmp_path, with_gawk=True, with_busybox=True)
    assert done.returncode == 0
    assert "awk tools ready" in done.stdout
    assert log == ""


@pytest.mark.parametrize(
    ("with_gawk", "with_busybox"),
    [(False, False), (True, False), (False, True)],
)
def test_missing_tool_installs_sets_mawk_alternative_and_verifies(
    tmp_path: Path, with_gawk: bool, with_busybox: bool
) -> None:
    done, log = _run_step(tmp_path, with_gawk=with_gawk, with_busybox=with_busybox)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "::warning::apt-get update could not refresh" in done.stdout
    assert "install -y --fix-broken --no-install-recommends gawk busybox" in log
    assert "update-alternatives --set awk /usr/bin/mawk" in log
    for line in log.splitlines():
        if line.startswith("apt-get"):
            assert "Acquire::http::Timeout=10" in line
            assert "Acquire::https::Timeout=10" in line
            assert "Acquire::Retries=0" in line


def test_update_alternatives_failure_does_not_fail_step(tmp_path: Path) -> None:
    done, log = _run_step(tmp_path, UPDATE_ALT_RC="2")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "update-alternatives --set awk /usr/bin/mawk" in log


def test_failed_install_retries_twice_and_reports_setup_failure(tmp_path: Path) -> None:
    done, log = _run_step(tmp_path, APT_INSTALL_OK="0")
    assert done.returncode == 1
    assert "SETUP FAILURE, not a test failure" in done.stdout
    assert log.count("install -y") == 2


def test_verification_fails_closed_when_busybox_awk_breaks(tmp_path: Path) -> None:
    done, _ = _run_step(tmp_path, BUSY_OK="0")
    assert done.returncode != 0


def test_verification_fails_closed_when_mawk_is_missing(tmp_path: Path) -> None:
    done, _ = _run_step(tmp_path, with_mawk=False)
    assert done.returncode != 0
