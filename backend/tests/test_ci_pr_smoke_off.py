# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The per-PR cluster smoke workflow is turned off until its cluster is ready.

No pull request starts ``pr-smoke.yml``: its only trigger is
``workflow_dispatch``. A run started by hand has no pull request, so the
job-level gate skips the job. ``docs/codebase/devops.md`` says that the
smoke test is off and what turns it on. When it is turned on, change
these tests with it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "pr-smoke.yml"
_DEVOPS_DOC = _REPO_ROOT / "docs" / "codebase" / "devops.md"


def _workflow() -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return loaded


def test_no_pull_request_starts_the_smoke_workflow() -> None:
    # PyYAML reads the bare key `on` as True.
    triggers = _workflow()[True]
    assert set(triggers) == {"workflow_dispatch"}


def test_a_run_started_by_hand_skips_the_job() -> None:
    job_if = _workflow()["jobs"]["smoke"]["if"]
    # Both clauses must stay: the fork guard is false without a pull
    # request, and the enable variable stays the second switch.
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job_if
    assert "vars.RKE2_SMOKE_ENABLED == 'true'" in job_if


def test_devops_doc_says_the_smoke_test_is_off_and_how_to_turn_it_on() -> None:
    text = _DEVOPS_DOC.read_text(encoding="utf-8")
    section = text.split("### Turned off for now", 1)[1].split("\n### ", 1)[0]
    assert "The smoke test is off" in section
    for needed in ("rke2-ci", "RKE2_SMOKE_ENABLED", "RKE2_OIDC_AUDIENCE", "pull_request_target"):
        assert needed in section
