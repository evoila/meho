# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The nightly CI run uses only a few heavy runners at a time (#7304).

The nightly run (the `schedule` trigger of ci.yml) shares the heavy runner
pool with pull request runs. When it started all its heavy jobs at once,
pull request jobs waited about 40 minutes for a runner. So on a `schedule`
run, and on the same run started by hand (`workflow_dispatch`), each heavy
matrix carries a `max-parallel` cap, and the caps add up to at most 6
runners. Pull request and merge queue runs carry no cap.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_CI_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"

_NIGHTLY_HEAVY_RUNNERS = 6
# GitHub runs at most 256 jobs from one matrix, so a cap of 256 is no cap.
_NO_CAP = 256
_HEAVY_MATRIX_JOBS = ("python-unit-shard", "python-coverage")
_CAP_EXPRESSION = re.compile(
    r"^\$\{\{\s*\(github\.event_name\s*==\s*'schedule'\s*\|\|\s*"
    r"github\.event_name\s*==\s*'workflow_dispatch'\)\s*&&\s*(\d+)\s*\|\|\s*(\d+)\s*\}\}$"
)
_CAPPED_EVENTS = ("schedule", "workflow_dispatch")


def _jobs() -> dict[str, Any]:
    workflow = cast("dict[str, Any]", yaml.safe_load(_CI_WORKFLOW.read_text()))
    return cast("dict[str, Any]", workflow["jobs"])


def _max_parallel(job: dict[str, Any], event: str) -> int:
    """Work out the job's `max-parallel` for one event."""
    raw = str(job["strategy"]["max-parallel"])
    match = _CAP_EXPRESSION.match(raw)
    assert match, f"max-parallel must have the form of the nightly cap, got {raw!r}"
    on_schedule, otherwise = (int(group) for group in match.groups())
    return on_schedule if event in _CAPPED_EVENTS else otherwise


def test_the_heavy_matrices_together_use_at_most_six_runners_at_night() -> None:
    jobs = _jobs()
    caps = [_max_parallel(jobs[name], "schedule") for name in _HEAVY_MATRIX_JOBS]
    assert all(cap >= 1 for cap in caps)
    assert sum(caps) <= _NIGHTLY_HEAVY_RUNNERS, (
        f"the nightly run may use {_NIGHTLY_HEAVY_RUNNERS} heavy runners at a time, "
        f"the caps add up to {sum(caps)}"
    )


def test_a_run_started_by_hand_has_the_nightly_cap() -> None:
    jobs = _jobs()
    for name in _HEAVY_MATRIX_JOBS:
        assert _max_parallel(jobs[name], "workflow_dispatch") == 3, (
            f"{name} must keep the nightly cap on a run started by hand"
        )


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_pull_request_and_merge_queue_runs_have_no_cap(event: str) -> None:
    jobs = _jobs()
    for name in _HEAVY_MATRIX_JOBS:
        assert _max_parallel(jobs[name], event) == _NO_CAP, (
            f"{name} must run all its legs at once on {event}"
        )


def test_both_heavy_matrices_share_one_cap() -> None:
    jobs = _jobs()
    caps = {str(jobs[name]["strategy"]["max-parallel"]) for name in _HEAVY_MATRIX_JOBS}
    assert len(caps) == 1, "the cap is one value, set in python-unit-shard"


# A job `if:` that starts with one of these never runs on the nightly run:
# only a pull request, or only a pull request and a merge-queue run.
_NOT_AT_NIGHT = (
    "github.event_name == 'pull_request' &&",
    "(github.event_name == 'pull_request' && "
    "github.event.pull_request.head.repo.full_name == github.repository || "
    "github.event_name == 'merge_group') &&",
)


def test_every_heavy_job_that_runs_at_night_carries_the_cap() -> None:
    """A new heavy job on the nightly run must not skip the cap."""
    for name, job in _jobs().items():
        if "meho-runners-ci-heavy" not in str(job.get("runs-on", "")):
            continue
        condition = " ".join(str(job.get("if", "")).split())
        if condition.startswith(_NOT_AT_NIGHT):
            continue  # never runs on the nightly run
        assert name in _HEAVY_MATRIX_JOBS, (
            f"{name} runs on a heavy runner on the nightly run; give it the nightly cap"
        )
        assert "max-parallel" in job["strategy"], f"{name} has no nightly cap"
