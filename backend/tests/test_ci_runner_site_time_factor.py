# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the time factor of the unit shards on a runner site.

The second and the third runner site run a unit shard slower than our own
pool. Each site job sets ``MEHO_CI_SITE_TIME_FACTOR`` in its ``env``. Then:

* the time limit of one test is 180 s times the factor;
* the shard budget prints a warning and does not fail the job;
* the cap of the whole job is the cap of our own pool times the factor.

This holds for the first attempt only, which runs on the site. A later
attempt runs on our own pool, so it gets no factor and the cap of our own
pool. Every other unit shard job keeps 180 s, fails on the budget and keeps its
cap. The budget and limit part of the pytest step runs for real in bash,
with ``uv`` and ``date`` replaced by small fakes on ``PATH``.
"""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_ci_second_runner_site import _ci_jobs, _expression, _step

_OWN_POOL_JOB = "python-unit-shard"
_SITE_JOBS = ("python-unit-shard-second-site", "python-unit-shard-third-site")
_OTHER_JOBS = (_OWN_POOL_JOB, "python-unit-shard-hosted")
_FACTOR_VAR = "MEHO_CI_SITE_TIME_FACTOR"
_PYTEST_STEP = "Pytest (unit shard ${{ matrix.shard }}/6)"
_SITE_LABELS = {
    "python-unit-shard-second-site": "meho-runners-ci-heavy-site2",
    "python-unit-shard-third-site": "meho-runners-ci-heavy-site3",
}
_OWN_POOL_LABEL = "meho-runners-ci-heavy"


def _on_attempt(value: object, attempt: str) -> object:
    """A job value as GitHub works it out for run attempt ``attempt``."""
    return _expression(str(value), {"github.run_attempt": attempt})


def _site_factor(job: str, attempt: str = "1") -> str:
    return str(_on_attempt(_ci_jobs()[job]["env"][_FACTOR_VAR], attempt))


def _site_cap(job: str, attempt: str = "1") -> int:
    return int(str(_on_attempt(_ci_jobs()[job]["timeout-minutes"], attempt)))


def _pytest_script(job: str) -> str:
    return str(_step(job, _PYTEST_STEP)["run"])


def _budget_part(script: str) -> str:
    """The part of the pytest step from the budget to its end."""
    return script[script.index("budget_s=") :]


def test_each_site_job_sets_the_factor_in_its_env() -> None:
    for job in _SITE_JOBS:
        assert float(_site_factor(job)) == 1.5, job


def test_other_unit_shard_jobs_set_no_factor() -> None:
    jobs = _ci_jobs()
    for job in _OTHER_JOBS:
        assert _FACTOR_VAR not in jobs[job].get("env", {}), job
        steps = jobs[job]["steps"]
        assert all(_FACTOR_VAR not in step.get("env", {}) for step in steps), job


def test_site_job_cap_grows_by_its_factor() -> None:
    jobs = _ci_jobs()
    base = jobs[_OWN_POOL_JOB]["timeout-minutes"]
    assert base == 40
    for job in _SITE_JOBS:
        assert _site_cap(job) == math.ceil(base * float(_site_factor(job))), job


def test_other_unit_shard_jobs_keep_their_cap() -> None:
    jobs = _ci_jobs()
    for job in _OTHER_JOBS:
        assert jobs[job]["timeout-minutes"] == 40, job


def test_job_cap_leaves_room_for_setup_and_the_budget() -> None:
    """A slow shard must fail on the budget with its time, not be cut by the cap."""
    found = re.search(r"^budget_s=(\d+)$", _pytest_script(_OWN_POOL_JOB), re.MULTILINE)
    assert found is not None
    setup_s = 5 * 60  # measured: 2 to 3 minutes
    cap_s = _ci_jobs()[_OWN_POOL_JOB]["timeout-minutes"] * 60
    assert int(found[1]) + setup_s < cap_s


def test_every_unit_shard_job_runs_the_same_pytest_step() -> None:
    script = _pytest_script(_OWN_POOL_JOB)
    for job in (*_SITE_JOBS, "python-unit-shard-hosted"):
        assert _pytest_script(job) == script, job
    assert '--timeout="${test_limit_s}"' in script
    assert "--timeout=180" not in script


def _run_budget_part(
    tmp_path: Path, *, seconds: int, factor: str | None
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the budget part with a pytest that takes ``seconds``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_file = tmp_path / "uv-args.txt"
    uv = bin_dir / "uv"
    uv.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{args_file}"\n')
    # The first call gives the start, the second the end of the pytest run.
    count = tmp_path / "date-calls"
    date = bin_dir / "date"
    date.write_text(
        "#!/bin/bash\n"
        f'if [ -e "{count}" ]; then echo {1000 + seconds}; else touch "{count}"; echo 1000; fi\n'
    )
    uv.chmod(0o755)
    date.chmod(0o755)
    prefix = "SHARD=4\nTOTAL=6\nSHARD_FILES=(tests/test_example.py)\n"
    path = tmp_path / "step.sh"
    path.write_text(prefix + _budget_part(_pytest_script(_OWN_POOL_JOB)))
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    if factor is not None:
        env[_FACTOR_VAR] = factor
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, args_file.read_text()


# 1579 s: the slowest shard on 2026-12-24 whose tests all passed.
@pytest.mark.parametrize("seconds", [1200, 1579, 1800, 1801, 1914])
def test_own_pool_keeps_180_s_and_fails_over_the_budget(tmp_path: Path, seconds: int) -> None:
    result, args = _run_budget_part(tmp_path, seconds=seconds, factor=None)
    assert "--timeout=180" in args.splitlines()
    assert f"::notice title=Unit pytest wall (shard 4/6)::{seconds}s" in result.stdout
    if seconds > 1800:
        assert result.returncode == 1
        assert "::error title=Unit perf budget exceeded (shard 4/6)::" in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "::error" not in result.stdout


def test_site_gets_a_longer_test_limit_and_only_a_warning(tmp_path: Path) -> None:
    result, args = _run_budget_part(tmp_path, seconds=1914, factor="1.5")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--timeout=270" in args.splitlines()
    assert "::notice title=Unit pytest wall (shard 4/6)::1914s" in result.stdout
    assert "::warning title=Unit perf budget exceeded on a runner site (shard 4/6)::" in (
        result.stdout
    )
    assert "::error" not in result.stdout


def test_site_under_the_budget_prints_no_warning(tmp_path: Path) -> None:
    result, args = _run_budget_part(tmp_path, seconds=1400, factor="1.5")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--timeout=270" in args.splitlines()
    assert "::warning" not in result.stdout


@pytest.mark.parametrize("job", _SITE_JOBS)
@pytest.mark.parametrize("attempt", ["1", "2"])
def test_a_later_attempt_of_a_site_job_gets_the_limits_of_our_own_pool(
    tmp_path: Path, job: str, attempt: str
) -> None:
    runs_on = _on_attempt(_ci_jobs()[job]["runs-on"], attempt)
    factor = _site_factor(job, attempt)
    cap = _site_cap(job, attempt)
    result, args = _run_budget_part(tmp_path, seconds=1914, factor=factor)
    if attempt == "1":
        assert runs_on == _SITE_LABELS[job]
        assert cap == 60
        assert "--timeout=270" in args.splitlines()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "::warning title=Unit perf budget exceeded on a runner site" in result.stdout
        assert "::error" not in result.stdout
    else:
        assert runs_on == _OWN_POOL_LABEL
        assert factor == ""
        assert cap == 40
        assert "--timeout=180" in args.splitlines()
        assert result.returncode == 1
        assert "::error title=Unit perf budget exceeded (shard 4/6)::" in result.stdout
        assert "::warning" not in result.stdout
