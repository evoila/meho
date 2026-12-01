# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the light merge-queue jobs on GitHub-hosted runners.

With the repository variable ``MEHO_CI_QUEUE_LIGHT_HOSTED`` set to ``on``,
the light jobs of a merge-queue run use ``ubuntu-latest`` instead of our
small pool. These tests work out the ``runs-on`` of each job for each
event and switch state, and check that no other job reads the switch.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from tests.test_ci_second_runner_site import _expression, _workflow

# backend/tests/<this> -> parents[2] == repo root
_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

_SWITCH = "MEHO_CI_QUEUE_LIGHT_HOSTED"
_POOL = "meho-runners-ci"
_HOSTED = "ubuntu-latest"
_LIGHT_JOBS = [
    ("ci.yml", "python-lint"),
    ("ci.yml", "connector-package-template"),
    ("ci.yml", "go-lint-test"),
    ("ci.yml", "cli-api-snapshot-freshness"),
    ("ci.yml", "python-light-tests"),
    ("chart.yml", "validate"),
]
_EVENTS = ["pull_request", "push", "schedule", "workflow_dispatch"]


def _runner(workflow: str, job: str, event: str, switch: str | None) -> str:
    context: dict[str, Any] = {
        "github.event_name": event,
        # GitHub gives an empty string for a variable that is not set.
        f"vars.{_SWITCH}": "" if switch is None else switch,
    }
    runs_on = _workflow(workflow)["jobs"][job]["runs-on"]
    return cast("str", _expression(runs_on, context))


@pytest.mark.parametrize(("workflow", "job"), _LIGHT_JOBS)
def test_merge_queue_uses_hosted_runners_only_when_the_switch_is_on(
    workflow: str, job: str
) -> None:
    assert _runner(workflow, job, "merge_group", "on") == _HOSTED
    for value in (None, "", "off", "true", "1", "yes"):
        assert _runner(workflow, job, "merge_group", value) == _POOL


@pytest.mark.parametrize(("workflow", "job"), _LIGHT_JOBS)
@pytest.mark.parametrize("event", _EVENTS)
@pytest.mark.parametrize("switch", [None, "on", "off"])
def test_other_runs_keep_the_hosted_runner(
    workflow: str, job: str, event: str, switch: str | None
) -> None:
    assert _runner(workflow, job, event, switch) == _HOSTED


def test_only_the_light_jobs_read_the_switch() -> None:
    readers = set()
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        for name, job in (_workflow(path.name).get("jobs") or {}).items():
            if _SWITCH in str(job):
                readers.add((path.name, name))
    assert readers == set(_LIGHT_JOBS)


def test_the_switch_is_read_only_in_runs_on() -> None:
    for workflow, job in _LIGHT_JOBS:
        body = dict(_workflow(workflow)["jobs"][job])
        assert _SWITCH in body.pop("runs-on")
        assert _SWITCH not in str(body)


def test_redaction_compare_stays_on_our_pool_in_the_merge_queue() -> None:
    # It pulls its image through the image proxy, which only our runners reach.
    runs_on = _workflow("ci.yml")["jobs"]["redaction-compare"]["runs-on"]
    for switch in ("", "on"):
        context = {"github.event_name": "merge_group", f"vars.{_SWITCH}": switch}
        assert _expression(runs_on, context) == _POOL
