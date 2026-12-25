#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Decide if a push to a pull request may reuse an earlier full green CI run.

The step ``carry-over`` of the ``changes`` job in ``ci.yml`` runs this. It
says yes only when all of this is true:

* the switch MEHO_CI_CARRY_OVER is ``on``, the event is ``pull_request``, the
  branch is in this repository, and it is the first attempt of the run;
* no earlier CI run of this pull request that is newer than the full green run
  is red, cancelled or still running;
* the full green run really ran everything: its job list holds the lint job,
  the light tests, all six unit shards and both required final checks, each
  with the result ``success``. So a run that itself reused a result, or that
  ran only a part of the tests, is never reused;
* since that run, the pull request itself changed only docs, or nothing. A
  file that came in from ``main`` does not count.

Docs are the files under ``docs/`` and ``.md`` files outside ``backend/``: a
test can read a ``.md`` file under ``backend/``.

Every doubt means the full run. The script then writes no output and prints
one notice that says why. It never fails the job.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

FULL_RUN_JOBS = frozenset(
    {
        "Python lint + typecheck (ruff + mypy)",
        "Python light tests (CI files, chart, docs)",
        "Python (ruff + mypy + pytest)",
        "Python (integration testcontainers)",
        *(f"Python unit shard {shard}/6" for shard in range(1, 7)),
    }
)
# How many earlier green runs to look at. Each one costs one API read.
MAX_RUNS = 10
_SHA = re.compile(r"[0-9a-f]{40}")


class FullRunError(Exception):
    """This run must test everything. The text says why."""


def _command(what: str, *args: str) -> str:
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=60).stdout
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        # The error text of a tool can name a host, and the log is public.
        raise FullRunError(f"could not {what}") from exc


def _api(what: str, path: str) -> dict[str, Any]:
    try:
        answer = json.loads(_command(what, "gh", "api", path))
    except ValueError as exc:
        raise FullRunError(f"could not {what}") from exc
    if not isinstance(answer, dict):
        raise FullRunError(f"could not {what}")
    return answer


def _commit(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise FullRunError("a commit id is missing or has a wrong form")
    return value


def is_docs(path: str) -> bool:
    return path.startswith("docs/") or (path.endswith(".md") and not path.startswith("backend/"))


def _changed(old: str, new: str) -> set[str]:
    # -z: git prints every path as it is, with no quotes.
    out = _command(
        "compare two commits", "git", "diff", "--name-only", "--no-renames", "-z", old, new
    )
    return {path for path in out.split("\0") if path}


def _ran_everything(repo: str, run_id: int) -> bool:
    answer = _api(
        f"read the jobs of run {run_id}", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    )
    jobs = answer["jobs"]
    if answer["total_count"] != len(jobs):
        raise FullRunError(f"the job list of run {run_id} is not complete")
    results: dict[str, set[object]] = {}
    for job in jobs:
        results.setdefault(job["name"], set()).add(job["conclusion"])
    return all(results.get(name) == {"success"} for name in FULL_RUN_JOBS)


def full_green_run(repo: str, branch: str, number: int, run_number: int) -> tuple[int, str]:
    """The newest full green run of the pull request: its id and its commit."""
    # gh sends -f values as a query only with --method GET; a branch name can
    # hold characters that mean something in a URL.
    out = _command(
        "list the earlier runs",
        *("gh", "api", "--method", "GET", f"repos/{repo}/actions/workflows/ci.yml/runs"),
        *("-f", "event=pull_request", "-f", f"branch={branch}", "-f", "per_page=100"),
    )
    runs = [
        run
        for run in json.loads(out)["workflow_runs"]
        if run["run_number"] < run_number
        and run["event"] == "pull_request"
        and run["head_repository"]["full_name"] == repo
        and number in [pull["number"] for pull in run["pull_requests"]]
    ]
    runs.sort(key=lambda run: run["run_number"], reverse=True)
    for run in runs[:MAX_RUNS]:
        run_id, commit = int(run["id"]), _commit(run["head_sha"])
        if run["status"] != "completed" or run["conclusion"] != "success":
            state = "is not finished" if run["status"] != "completed" else "is not green"
            raise FullRunError(f"the earlier run {run_id} on commit {commit[:9]} {state}")
        if _ran_everything(repo, run_id):
            return run_id, commit
    raise FullRunError("this pull request has no earlier full green run")


def own_change(repo: str, old_head: str, head: str) -> str:
    """What the pull request itself changed between two of its commits.

    HEAD is the test merge: the pull request on top of the newest ``main``.
    """
    if _command("read the test merge", "git", "rev-parse", "HEAD^2").strip() != head:
        raise FullRunError("the checkout is not the test merge of this commit")
    main = _commit(_command("read the test merge", "git", "rev-parse", "HEAD^1").strip())
    answer = _api("find the base of the earlier run", f"repos/{repo}/compare/{main}...{old_head}")
    old_base = _commit(answer["merge_base_commit"]["sha"])
    _command(
        "fetch the commit of the earlier run",
        *("git", "fetch", "--quiet", "--no-tags", "--depth=1", "--filter=blob:none"),
        *("origin", old_head, old_base),
    )
    # The files where the pull request differed from `main` then, and now.
    own_then, own_now = _changed(old_base, old_head), _changed(main, "HEAD")
    # A file in neither set has the text of `main` in both runs. A file in one
    # set only is a new change, or one that is gone: also a merge that dropped
    # an edit of `main`. A file in both sets counts when its text is new, or
    # when `main` changed it too: that mix was never tested.
    changed = (own_then ^ own_now) | (
        (_changed(old_head, "HEAD") | _changed(old_base, main)) & own_then & own_now
    )
    other = sorted(path for path in changed if not is_docs(path))
    if other:
        raise FullRunError(
            f"since the earlier full green run, this pull request changed {len(other)}"
            " file(s) that are not docs"
        )
    if changed:
        return f"docs only ({len(changed)} files)"
    return "none (same commit)" if old_head == head else "none (only main merged in)"


def decide(env: Mapping[str, str]) -> str:
    """The line of the check "CI scope" for a reused result."""
    if env.get("MEHO_CI_CARRY_OVER") != "on":
        raise FullRunError("the switch MEHO_CI_CARRY_OVER is not on")
    if env.get("EVENT_NAME") != "pull_request":
        raise FullRunError("only a pull request run may reuse a result")
    repo = env["GITHUB_REPOSITORY"]
    if env.get("HEAD_REPO") != repo:
        raise FullRunError("a pull request from a fork runs in full")
    if env.get("RUN_ATTEMPT") != "1":
        raise FullRunError("a re-run tests everything")
    head = _commit(env.get("HEAD_SHA"))
    run_id, commit = full_green_run(
        repo, env["HEAD_BRANCH"], int(env["PR_NUMBER"]), int(env["GITHUB_RUN_NUMBER"])
    )
    change = own_change(repo, commit, head)
    return f"carried over from run {run_id} on commit {commit}; own change since then: {change}"


def main() -> int:
    try:
        line = decide(os.environ)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"carry_line={line}\ncarried_over=true\n")
    except FullRunError as reason:
        print(f"::notice title=No earlier result reused::{reason}")
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        # An answer or an input with a shape this script does not know.
        print(f"::notice title=No earlier result reused::unexpected data ({type(exc).__name__})")
    else:
        print(f"::notice title=Earlier result reused::{line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
