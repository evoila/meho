# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The compatibility gate job keeps its token and its exits in the right steps.

The job in ``.github/workflows/compat-gates.yml`` has three steps that
matter here:

1. the check runs ``scripts/ci/check_contract_compat.py`` from the pull
   request. Exit 0 means no breaking change, exit 3 means one was found,
   and any other exit fails the job;
2. the read gets the current labels and text of the pull request. It is
   the only step with the token;
3. the decision runs the same script from the pull request.

Steps 1 and 3 run code from the pull request, so they get no token. The
workflow may only read the code and the pull request. Steps 2 and 3 run
only when the check found a breaking change.

This test reads the workflow file and fails when one of these rules
breaks.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import yaml

# backend/tests/<this> -> parents[2] is the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "compat-gates.yml"

_JOB = "compat"
_CHECK_ID = "check"
_READ_NAME = "Read the labels and the text of the pull request"
_DECIDE_NAME = "Decide with the labels and the text"

_PERMISSIONS = {"contents": "read", "pull-requests": "read"}
_TOKEN_KEYS = {"GH_TOKEN", "GITHUB_TOKEN"}
_TOKEN_VALUE = re.compile(r"github\.token|secrets\.GITHUB_TOKEN")
_FOUND_TRUE = "steps.check.outputs.found == 'true'"
_OUTPUT_FALSE = 'echo "found=false" >> "$GITHUB_OUTPUT"'
_OUTPUT_TRUE = 'echo "found=true" >> "$GITHUB_OUTPUT"'


def _workflow() -> dict[str, Any]:
    with _WORKFLOW.open(encoding="utf-8") as fh:
        return cast("dict[str, Any]", yaml.safe_load(fh))


def _job() -> dict[str, Any]:
    return cast("dict[str, Any]", _workflow()["jobs"][_JOB])


def _steps() -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", _job()["steps"])


def _step(*, step_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    found = [
        s
        for s in _steps()
        if (step_id is not None and s.get("id") == step_id)
        or (name is not None and s.get("name") == name)
    ]
    assert len(found) == 1, f"expected one step with id={step_id!r} name={name!r}, got {found}"
    return found[0]


def _has_token(env: dict[str, Any] | None) -> bool:
    if not env:
        return False
    return any(key in _TOKEN_KEYS or _TOKEN_VALUE.search(str(value)) for key, value in env.items())


def _case_branches(run: str) -> dict[str, str]:
    """The branches of the one ``case "$rc" in ... esac`` block: pattern -> action."""
    blocks = re.findall(r'case\s+"\$rc"\s+in\b(.*?)\besac\b', run, flags=re.DOTALL)
    assert len(blocks) == 1, f'expected one case "$rc" block in the check step, got {len(blocks)}'
    branches: dict[str, str] = {}
    for part in blocks[0].split(";;"):
        text = part.strip()
        if not text:
            continue
        pattern, sep, action = text.partition(")")
        assert sep, f"a case branch has no pattern: {text!r}"
        pattern = pattern.strip()
        assert pattern not in branches, f"the case pattern {pattern!r} appears twice"
        branches[pattern] = " ".join(action.split())
    return branches


def _condition(step: dict[str, Any]) -> str:
    raw = str(step.get("if", "")).strip()
    if raw.startswith("${{") and raw.endswith("}}"):
        raw = raw[3:-2]
    return " ".join(raw.split())


def test_permissions_are_read_only() -> None:
    assert _workflow().get("permissions") == _PERMISSIONS
    assert _job().get("permissions", _PERMISSIONS) == _PERMISSIONS


def test_only_the_read_step_has_the_token() -> None:
    assert not _has_token(_workflow().get("env")), "the workflow env has a token"
    assert not _has_token(_job().get("env")), "the job env has a token"
    with_token = [s.get("name") for s in _steps() if _has_token(s.get("env"))]
    assert with_token == [_READ_NAME]
    assert not _has_token(_step(step_id=_CHECK_ID).get("env"))
    assert not _has_token(_step(name=_DECIDE_NAME).get("env"))


def test_the_check_step_maps_its_exits() -> None:
    run = str(_step(step_id=_CHECK_ID)["run"])
    assert re.search(r"--check-only\s*\|\|\s*rc=\$\?", run), (
        "the check does not keep its exit in rc"
    )

    branches = _case_branches(run)
    assert set(branches) == {"0", "3", "*"}, f"case patterns are {sorted(branches)}"
    assert branches["0"] == _OUTPUT_FALSE
    assert branches["3"] == _OUTPUT_TRUE
    other = branches["*"]
    assert "found=" not in other, f"any other exit writes an output: {other!r}"
    assert re.search(r"\bexit\s+[1-9]\d*\b", other), f"any other exit does not fail: {other!r}"

    # found= is written only by the two branches above.
    assert run.count("found=") == 2


def test_the_read_and_decide_steps_run_only_on_a_found_break() -> None:
    assert _condition(_step(name=_READ_NAME)) == _FOUND_TRUE
    assert _condition(_step(name=_DECIDE_NAME)) == _FOUND_TRUE
