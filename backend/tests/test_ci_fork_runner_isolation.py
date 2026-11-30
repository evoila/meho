# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Untrusted-PR runner-isolation invariant across every workflow (F06).

The `meho-runners-ci` / `-ci-heavy` self-hosted pool is internal
infrastructure. A workflow that runs on that pool in response to a
**fork** pull request executes attacker-controlled code (the fork's
checked-out content, and for a fork `pull_request` event the fork's own
copy of the workflow body) on internal infrastructure — the class of
self-hosted-runner risk GitHub documents in its secure-use reference.

The finding  was that the fix for this had only been
applied to the principal CI file: `migration-compat.yml`,
`dependency-license-check.yml`, `readme-version-check.yml`,
`secret-scan.yml` and `security-scan.yml` scheduled the internal pool on
`pull_request` with no fork guard. This test pins the invariant across
**every** workflow so a future addition cannot silently reopen it — the
exact "audit every workflow, not just the principal CI file" mandate of
the finding.

Invariant: no job reachable by a fork `pull_request` /
`pull_request_target` may run on the internal pool unless it is either
skipped on fork PRs (a fork guard `if:`) or routes fork PRs to a
disposable GitHub-hosted runner. The check is deliberately a structural
heuristic on the established idioms in `docs/codebase/devops.md`
("Untrusted pull-request isolation"); it catches the gross regression
(an unconditional internal-pool job that a fork PR can schedule), which
is precisely the F06 bug.

The authoritative enforcement is GitHub settings (fork-PR approval
policy + runner-group access), which a PR cannot edit and this test
cannot read; this test guards the in-repo arm.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

# backend/tests/<this> → parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS_DIR = _REPO_ROOT / ".github" / "workflows"

# Any label naming the internal self-hosted pool (meho-runners-ci,
# meho-runners-ci-heavy, and the legacy meho-runners form).
_INTERNAL_POOL_MARKER = "meho-runners"
# The fork guard the publish workflows use: on a pull_request the job
# runs only when the head repo IS this repo (fork excluded).
_FORK_GUARD = "head.repo.full_name == github.repository"
# The disposable-runner routing expression: a fork pull_request resolves
# runs-on to a GitHub-hosted label instead of the internal pool.
_ROUTE_COND = "head.repo.full_name != github.repository"
_HOSTED_TARGET = "ubuntu-latest"
# A job gated to push only is not reachable by a pull_request at all.
_PUSH_ONLY = "github.event_name == 'push'"
# A job whose `if:` is this, alone or followed by `&&` terms with no `||`,
# never runs on a pull_request. On a pull_request_target the event
# name differs, so this counts only in a workflow without that trigger.
_NOT_PULL_REQUEST = re.compile(r"github\.event_name != 'pull_request'(?: &&[^|]*)?")
# The merge-queue-only route (#6325): the job uses an internal pool only on
# a merge_group event, and a GitHub-hosted runner on every other event.
# Forks never start merge_group runs. Only this exact expression counts.
_MERGE_QUEUE_ROUTE = re.compile(
    r"\$\{\{ github\.event_name == 'merge_group' && '(?P<pool>[^']+)' \|\| 'ubuntu-latest' \}\}"
)
# The same route with the switch for light jobs: the job uses the internal
# pool only on a merge_group event and only while the repository variable is
# not "on". Every other case gets a GitHub-hosted runner, so a fork pull
# request still never reaches the pool.
_SWITCHED_MERGE_QUEUE_ROUTE = re.compile(
    r"\$\{\{ github\.event_name == 'merge_group' && "
    r"vars\.MEHO_CI_QUEUE_LIGHT_HOSTED != 'on' && '(?P<pool>[^']+)' \|\| 'ubuntu-latest' \}\}"
)
# The internal pool labels the merge-queue route may name.
_KNOWN_POOLS = frozenset(
    {"meho-runners-ci", "meho-runners-ci-heavy", "meho-runners-ci-heavy-queue"}
)


def _load_workflow(path: Path) -> dict[Any, Any]:
    with path.open() as fh:
        return cast("dict[Any, Any]", yaml.safe_load(fh))


def _triggers(wf: dict[Any, Any]) -> Any:
    # PyYAML parses the bare `on:` key as the boolean True (YAML 1.1
    # treats on/off/yes/no as booleans), so the trigger block lands under
    # the True key, not the string "on".
    return wf.get("on", wf.get(True))


def _trigger_names(triggers: Any) -> set[str]:
    if isinstance(triggers, dict):
        return {str(k) for k in triggers}
    if isinstance(triggers, list):
        return {str(k) for k in triggers}
    if triggers is None:
        return set()
    return {str(triggers)}


def _is_fork_reachable_workflow(wf: dict[Any, Any]) -> bool:
    names = _trigger_names(_triggers(wf))
    return "pull_request" in names or "pull_request_target" in names


def _runs_on_str(job: dict[str, Any]) -> str:
    runs_on = job.get("runs-on")
    if runs_on is None:
        return ""
    if isinstance(runs_on, list):
        return " ".join(str(x) for x in runs_on)
    return str(runs_on)


def _job_is_safe(job: dict[str, Any], triggers: set[str]) -> bool:
    runs_on = _runs_on_str(job)
    job_if = str(job.get("if", ""))

    # Reusable-workflow job (no runs-on, delegates to `uses:`): the runner
    # is defined in the called workflow, out of scope here.
    if not runs_on and "uses" in job:
        return True

    # Not on the internal pool at all -> disposable / GitHub-hosted.
    if _INTERNAL_POOL_MARKER not in runs_on:
        return True

    # The merge-queue-only route (#6325), plain or with the switch. Safe only
    # when the whole runs-on is one of the two expressions, it names a known
    # pool, and the workflow has no pull_request_target trigger. No other
    # rule can rescue such a job.
    route = _MERGE_QUEUE_ROUTE.fullmatch(runs_on) or _SWITCHED_MERGE_QUEUE_ROUTE.fullmatch(runs_on)
    if route is not None:
        return route.group("pool") in _KNOWN_POOLS and "pull_request_target" not in triggers

    # References the internal pool. Safe only if one of:
    #   1. it routes fork PRs to a GitHub-hosted runner, or
    #   2. a fork guard skips the job on fork PRs, or
    #   3. the job runs on push events only (never a pull_request).
    if _ROUTE_COND in runs_on and _HOSTED_TARGET in runs_on:
        return True
    if _FORK_GUARD in job_if:
        return True
    if "pull_request_target" not in triggers and _NOT_PULL_REQUEST.fullmatch(job_if.strip()):
        return True
    return _PUSH_ONLY in job_if


def _workflow_files() -> list[Path]:
    files = sorted(_WORKFLOWS_DIR.glob("*.yml")) + sorted(_WORKFLOWS_DIR.glob("*.yaml"))
    return files


def test_workflows_directory_present() -> None:
    assert _WORKFLOWS_DIR.is_dir(), f"missing {_WORKFLOWS_DIR}"
    assert _workflow_files(), "no workflow files found"


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_no_fork_reachable_job_schedules_internal_pool(path: Path) -> None:
    wf = _load_workflow(path)
    if not _is_fork_reachable_workflow(wf):
        pytest.skip(f"{path.name} has no pull_request trigger")

    triggers = _trigger_names(_triggers(wf))
    jobs = wf.get("jobs", {})
    offenders = [
        name
        for name, job in jobs.items()
        if isinstance(job, dict) and not _job_is_safe(job, triggers)
    ]
    assert not offenders, (
        f"{path.name}: job(s) {offenders} can be scheduled on the internal "
        f"'{_INTERNAL_POOL_MARKER}*' pool by a fork pull_request without a "
        "fork guard or a disposable-runner route. See docs/codebase/devops.md "
        "'Untrusted pull-request isolation' (F06)."
    )


def test_migration_compat_routes_fork_off_internal_pool() -> None:
    # AC3: a fork PR touching only scripts/ci/check_migration_compat.py
    # cannot schedule an internal runner.
    wf = _load_workflow(_WORKFLOWS_DIR / "migration-compat.yml")
    check = wf["jobs"]["check"]
    runs_on = _runs_on_str(check)
    assert _ROUTE_COND in runs_on and _HOSTED_TARGET in runs_on, (
        "migration-compat.yml 'check' job must route fork PRs to a "
        f"disposable runner; runs-on is {runs_on!r}"
    )


def test_security_scan_skips_fork_prs() -> None:
    # security-scan runs inside an internal Harbor-proxied container that a
    # GitHub-hosted runner cannot reach, so it must skip fork PRs (the
    # required context still runs on merge_group + push).
    wf = _load_workflow(_WORKFLOWS_DIR / "security-scan.yml")
    semgrep = wf["jobs"]["semgrep"]
    assert _FORK_GUARD in str(semgrep.get("if", "")), (
        "security-scan.yml 'semgrep' job must carry the fork guard"
    )


_MQ_ROUTE = "${{ github.event_name == 'merge_group' && 'meho-runners-ci' || 'ubuntu-latest' }}"


@pytest.mark.parametrize(
    ("job_if", "triggers", "safe"),
    [
        ("github.event_name != 'pull_request'", {"pull_request"}, True),
        ("github.event_name != 'pull_request' && x != 'true'", {"pull_request"}, True),
        # A `||` can let a pull request in again.
        ("github.event_name != 'pull_request' && a || b", {"pull_request"}, False),
        ("x != 'true' && github.event_name != 'pull_request'", {"pull_request"}, False),
        # On pull_request_target the event name is not 'pull_request'.
        (
            "github.event_name != 'pull_request' && x != 'true'",
            {"pull_request", "pull_request_target"},
            False,
        ),
    ],
)
def test_job_that_skips_every_pull_request_is_safe(
    job_if: str, triggers: set[str], safe: bool
) -> None:
    job = {"if": job_if, "runs-on": "meho-runners-ci"}
    assert _job_is_safe(job, triggers) is safe


def test_merge_queue_only_route_is_safe() -> None:
    # #6325: the own pool is used only on merge_group, which a fork cannot
    # start; every other event gets a GitHub-hosted runner. No fork guard.
    job = {"if": "github.event_name == 'merge_group'", "runs-on": _MQ_ROUTE}
    assert _job_is_safe(job, {"pull_request", "merge_group", "push"})


_SWITCHED_MQ_ROUTE = (
    "${{ github.event_name == 'merge_group' && vars.MEHO_CI_QUEUE_LIGHT_HOSTED != 'on'"
    " && 'meho-runners-ci' || 'ubuntu-latest' }}"
)


def test_switched_merge_queue_route_is_safe() -> None:
    # The switch only adds a condition before the own pool, so the pool is
    # still used only on merge_group, which a fork cannot start.
    job = {"runs-on": _SWITCHED_MQ_ROUTE}
    assert _job_is_safe(job, {"pull_request", "merge_group", "push"})


@pytest.mark.parametrize(
    ("runs_on", "triggers"),
    [
        (
            _SWITCHED_MQ_ROUTE.replace("'meho-runners-ci'", "'meho-runners-other'"),
            {"pull_request", "merge_group"},
        ),
        (_SWITCHED_MQ_ROUTE, {"pull_request_target", "merge_group"}),
        # The switch with an own pool as the fallback.
        (
            _SWITCHED_MQ_ROUTE.replace("'ubuntu-latest'", "'meho-runners-ci'"),
            {"pull_request", "merge_group"},
        ),
        # The switch that sends a pull request to the own pool.
        (
            _SWITCHED_MQ_ROUTE.replace("'merge_group'", "'pull_request'"),
            {"pull_request", "merge_group"},
        ),
    ],
    ids=["unknown-pool", "pull-request-target", "own-pool-fallback", "pull-request-event"],
)
def test_switched_merge_queue_route_variants_fail(runs_on: str, triggers: set[str]) -> None:
    assert not _job_is_safe({"runs-on": runs_on}, triggers)


@pytest.mark.parametrize(
    ("runs_on", "job_if", "triggers"),
    [
        # Another expression with an own pool: the fallback is not hosted.
        (
            "${{ github.event_name == 'merge_group' && 'meho-runners-ci'"
            " || 'meho-runners-ci-heavy' }}",
            "",
            {"pull_request", "merge_group"},
        ),
        # The exact expression, but the pool is not a known label.
        (
            "${{ github.event_name == 'merge_group' && 'meho-runners-other' || 'ubuntu-latest' }}",
            "",
            {"pull_request", "merge_group"},
        ),
        # The exact expression in a workflow that runs on pull_request_target,
        # even with a fork guard.
        (
            _MQ_ROUTE,
            "github.event.pull_request.head.repo.full_name == github.repository",
            {"pull_request_target", "merge_group"},
        ),
        # A pull_request event reaches the own-pool side of the expression.
        (
            "${{ (github.event_name == 'merge_group' || github.event_name == 'pull_request')"
            " && 'meho-runners-ci' || 'ubuntu-latest' }}",
            "github.event_name == 'pull_request' || github.event_name == 'merge_group'",
            {"pull_request", "merge_group"},
        ),
    ],
    ids=["own-pool-fallback", "unknown-pool", "pull-request-target", "pull-request-reaches-pool"],
)
def test_merge_queue_route_variants_fail(runs_on: str, job_if: str, triggers: set[str]) -> None:
    job = {"if": job_if, "runs-on": runs_on}
    assert not _job_is_safe(job, triggers)


# --- merge_group jobs must not use a hosted label (#6325) -------------------
#
# A merge-queue run waits for a GitHub-hosted runner when a job uses one, and
# the queue stops when none is free. Every job a merge_group event can start
# must resolve to an own pool.

_FORK_ROUTE = re.compile(
    r"\$\{\{ \(github\.event_name == 'pull_request' && "
    r"github\.event\.pull_request\.head\.repo\.full_name != github\.repository\) && "
    r"'ubuntu-latest' \|\| '(?P<pool>[^']+)' \}\}"
)
# A job `if:` that names one other event first never starts on merge_group.
_OTHER_EVENT_ONLY = re.compile(
    r"github\.event_name == '(push|workflow_dispatch|pull_request|schedule)'(\s*&&.*)?",
    re.S,
)
# Jobs that stay on a hosted label although their workflow has a merge_group
# trigger. Each needs a reason.
_HOSTED_ON_MERGE_GROUP_ALLOWED: dict[tuple[str, str], str] = {
    (
        "docs-site.yml",
        "deploy",
    ): "runs only for tag pushes and main pushes; a merge-queue branch is neither",
    (
        "docs-site.yml",
        "build",
    ): "about 30 seconds; two pull requests can break the strict build together, so it stays",
    (
        "plugin-version-check.yml",
        "plugin-version",
    ): "about a minute; two pull requests can raise the same plugin version, so it stays",
    (
        "ci.yml",
        "changes",
    ): "about 13 seconds of git diff; the other jobs need its answer",
    (
        "ci.yml",
        "python-unit-lane",
    ): "only adds up the results of other jobs (about 6 seconds)",
    (
        "ci.yml",
        "python-integration",
    ): "only adds up the results of other jobs (about 6 seconds)",
    (
        "ci.yml",
        "helm-lint-template",
    ): "about 20 seconds with public tools only; a short job that stays in the queue",
    (
        "chart.yml",
        "changes",
    ): "about 4 seconds of git diff; the chart jobs need its answer",
    (
        "chart.yml",
        "helm-test-gate",
    ): "only adds up the results of the chart jobs (about 5 seconds)",
    (
        "migration-heads.yml",
        "check",
    ): "about 40 seconds; it can break only when two pull requests meet, so it stays in the queue",
    (
        "private-names-check.yml",
        "check",
    ): "a few seconds of git diff and one script; it has no heavy work and uses no own pool",
    (
        "ci.yml",
        "second-site-watchdog",
    ): (
        "not a required check, so the queue never waits for it; it only reads the jobs "
        "of the run with gh and jq, and must not need a runner site"
    ),
    ("chart.yml", "helm-test"): (
        "kind installs need more CPU than the own heavy-queue pool has today; "
        "back to an own pool when the second runner pool exists (#6026)"
    ),
    ("chart.yml", "helm-test-byo"): (
        "kind installs need more CPU than the own heavy-queue pool has today; "
        "back to an own pool when the second runner pool exists (#6026)"
    ),
}

# The light jobs whose runs-on has the switch: with the repository variable
# MEHO_CI_QUEUE_LIGHT_HOSTED set to "on", a merge-queue run sends them to a
# GitHub-hosted runner (see devops.md, "Light merge-queue jobs on
# GitHub-hosted runners"). Only these jobs, and only with the switched route,
# may do that. Each needs a reason.
_SWITCHED_HOSTED_ON_MERGE_GROUP_ALLOWED: dict[tuple[str, str], str] = {
    ("ci.yml", "python-lint"): "uv, ruff and mypy from public sources; no secret, no image",
    ("ci.yml", "connector-package-template"): "public Python packages only; no secret, no image",
    ("ci.yml", "go-lint-test"): "Go and golangci-lint from public sources; no secret",
    ("ci.yml", "cli-api-snapshot-freshness"): "uv, Go and make from public sources; no secret",
    ("chart.yml", "validate"): "helm and kubeconform from public sources; no cluster, no secret",
}


# The merge-queue route whose other side is an own pool too.
_MERGE_QUEUE_OWN_ROUTE = re.compile(
    r"\$\{\{ github\.event_name == 'merge_group' && '(?P<pool>[^']+)' \|\| "
    r"'meho-runners-[^']+' \}\}"
)


# The route of a unit shard job on a runner site: the first attempt goes to
# the site (not GitHub-hosted, and not the heavy pool of pull requests), a
# re-run of a merge-queue run to the merge-queue pool, any other re-run to
# the heavy pool.
_SITE_ROUTE = re.compile(
    r"\$\{\{ github\.run_attempt == '1' && 'meho-runners-ci-heavy-site[0-9]+' \|\| "
    r"github\.event_name == 'merge_group' && '(?P<pool>[^']+)' \|\| "
    r"'meho-runners-ci-heavy' \}\}"
)


def _merge_group_label(runs_on: str) -> str:
    """The runner label a job gets when the event is merge_group.

    Only the routes listed here are read. Any other expression is returned
    as it is, so the caller reports it instead of guessing. For a runner
    site job it is the label of a re-run.
    """
    for route in (_MERGE_QUEUE_ROUTE, _MERGE_QUEUE_OWN_ROUTE, _FORK_ROUTE, _SITE_ROUTE):
        match = route.fullmatch(runs_on)
        if match is not None:
            return match.group("pool")
    return runs_on


def _merge_group_hosted_jobs(path: Path, wf: dict[Any, Any]) -> list[str]:
    if "merge_group" not in _trigger_names(_triggers(wf)):
        return []
    found = []
    for name, job in (wf.get("jobs") or {}).items():
        job_if = " ".join(str(job.get("if", "")).split())
        if job_if and "merge_group" not in job_if and _OTHER_EVENT_ONLY.fullmatch(job_if):
            continue
        if "uses" in job and "runs-on" not in job:
            continue
        runs_on = _runs_on_str(job)
        switched = _SWITCHED_MERGE_QUEUE_ROUTE.fullmatch(runs_on)
        if switched is not None:
            # With the switch on, the job gets 'ubuntu-latest' on merge_group.
            if (
                switched.group("pool") in _KNOWN_POOLS
                and (path.name, name) in _SWITCHED_HOSTED_ON_MERGE_GROUP_ALLOWED
            ):
                continue
            found.append(f"{path.name}:{name} -> 'ubuntu-latest' (switch on)")
            continue
        label = _merge_group_label(runs_on)
        if label in _KNOWN_POOLS or (path.name, name) in _HOSTED_ON_MERGE_GROUP_ALLOWED:
            continue
        found.append(f"{path.name}:{name} -> {label!r}")
    return found


def test_no_merge_group_job_uses_a_hosted_label() -> None:
    bad: list[str] = []
    for path in _workflow_files():
        bad.extend(_merge_group_hosted_jobs(path, _load_workflow(path)))
    assert not bad, (
        "These jobs can run on a merge_group event but use a GitHub-hosted runner. "
        "A merge-queue run then waits for a hosted runner and the queue can stop. "
        "Use the merge-queue route with an own pool label (see devops.md): " + "; ".join(bad)
    )


# Jobs that keep the shared heavy label although their workflow has a
# merge_group trigger. Each needs a reason.
_SHARED_HEAVY_ON_MERGE_GROUP_ALLOWED: dict[tuple[str, str], str] = {
    (
        "ci.yml",
        "python-coverage",
    ): "its `if:` allows only the nightly run and a labelled pull request, never merge_group",
}


def _merge_group_shared_heavy_jobs(path: Path, wf: dict[Any, Any]) -> list[str]:
    """Jobs that a merge_group event sends to the heavy pool that pull requests use."""
    if "merge_group" not in _trigger_names(_triggers(wf)):
        return []
    found = []
    for name, job in (wf.get("jobs") or {}).items():
        job_if = " ".join(str(job.get("if", "")).split())
        if job_if and "merge_group" not in job_if and _OTHER_EVENT_ONLY.fullmatch(job_if):
            continue
        if "uses" in job and "runs-on" not in job:
            continue
        if (path.name, name) in _SHARED_HEAVY_ON_MERGE_GROUP_ALLOWED:
            continue
        if _merge_group_label(_runs_on_str(job)) == "meho-runners-ci-heavy":
            found.append(f"{path.name}:{name}")
    return found


def test_no_merge_group_job_uses_the_shared_heavy_pool() -> None:
    bad: list[str] = []
    for path in _workflow_files():
        bad.extend(_merge_group_shared_heavy_jobs(path, _load_workflow(path)))
    assert not bad, (
        "These jobs can run on a merge_group event and use the heavy pool that pull "
        "requests use. A merge-queue run then waits behind pull request runs. "
        "Use the merge-queue route with 'meho-runners-ci-heavy-queue': " + "; ".join(bad)
    )


def test_a_site_job_re_run_in_the_merge_queue_must_use_the_merge_queue_pool() -> None:
    site = "github.run_attempt == '1' && 'meho-runners-ci-heavy-site2'"
    wf = {
        "on": {"merge_group": {}, "pull_request": {}},
        "jobs": {
            "routed": {
                "runs-on": "${{ " + site + " || github.event_name == 'merge_group'"
                " && 'meho-runners-ci-heavy-queue' || 'meho-runners-ci-heavy' }}"
            },
            "shared": {
                "runs-on": "${{ " + site + " || github.event_name == 'merge_group'"
                " && 'meho-runners-ci-heavy' || 'meho-runners-ci-heavy' }}"
            },
        },
    }
    assert _merge_group_shared_heavy_jobs(Path("x.yml"), wf) == ["x.yml:shared"]
    assert _merge_group_hosted_jobs(Path("x.yml"), wf) == []


def test_merge_group_shared_heavy_check_flags_the_plain_label() -> None:
    wf = {
        "on": {"merge_group": {}, "pull_request": {}},
        "jobs": {
            "shared": {"runs-on": "meho-runners-ci-heavy"},
            "routed": {
                "runs-on": "${{ github.event_name == 'merge_group' && 'meho-runners-ci-heavy-queue'"
                " || 'meho-runners-ci-heavy' }}"
            },
            "nightly": {
                "if": "github.event_name == 'schedule'",
                "runs-on": "meho-runners-ci-heavy",
            },
        },
    }
    assert _merge_group_shared_heavy_jobs(Path("x.yml"), wf) == ["x.yml:shared"]


def test_merge_group_hosted_check_flags_a_hosted_job() -> None:
    wf = {
        "on": {"merge_group": {}, "pull_request": {}},
        "jobs": {
            "hosted": {"runs-on": "ubuntu-latest"},
            "ok-route": {"runs-on": _MQ_ROUTE},
            "ok-own": {"runs-on": "meho-runners-ci"},
            "pr-only": {"if": "github.event_name == 'pull_request'", "runs-on": "ubuntu-latest"},
        },
    }
    assert _merge_group_hosted_jobs(Path("x.yml"), wf) == ["x.yml:hosted -> 'ubuntu-latest'"]


def test_merge_group_hosted_check_allows_only_the_switched_light_jobs() -> None:
    wf = {
        "on": {"merge_group": {}, "pull_request": {}},
        "jobs": {
            # A listed job with the switched route passes.
            "python-lint": {"runs-on": _SWITCHED_MQ_ROUTE},
            # A listed job on a plain hosted label still fails.
            "go-lint-test": {"runs-on": "ubuntu-latest"},
            # A job that is not listed fails with the switched route.
            "redaction-compare": {"runs-on": _SWITCHED_MQ_ROUTE},
            # A listed job with the switched route and an unknown pool fails.
            "cli-api-snapshot-freshness": {
                "runs-on": _SWITCHED_MQ_ROUTE.replace("'meho-runners-ci'", "'meho-runners-x'")
            },
        },
    }
    assert _merge_group_hosted_jobs(Path("ci.yml"), wf) == [
        "ci.yml:go-lint-test -> 'ubuntu-latest'",
        "ci.yml:redaction-compare -> 'ubuntu-latest' (switch on)",
        "ci.yml:cli-api-snapshot-freshness -> 'ubuntu-latest' (switch on)",
    ]


def test_switched_light_jobs_are_the_jobs_that_have_the_switch() -> None:
    switched = set()
    for path in _workflow_files():
        for name, job in (_load_workflow(path).get("jobs") or {}).items():
            if _SWITCHED_MERGE_QUEUE_ROUTE.fullmatch(_runs_on_str(job)):
                switched.add((path.name, name))
    assert switched == set(_SWITCHED_HOSTED_ON_MERGE_GROUP_ALLOWED)


@pytest.mark.parametrize(
    "runs_on",
    [
        # Hosted on merge_group, own pool otherwise: the pool name must not
        # make the check pass.
        "${{ github.event_name == 'merge_group' && 'ubuntu-latest' || 'meho-runners-ci-heavy' }}",
        "${{ github.event_name != 'merge_group' && 'meho-runners-ci' || 'ubuntu-latest' }}",
        "${{ matrix.runner }}",
        "meho-runners-unknown",
    ],
    ids=["hosted-on-merge-group", "negated-event", "matrix", "unknown-pool"],
)
def test_merge_group_hosted_check_rejects_unknown_routes(runs_on: str) -> None:
    wf = {"on": {"merge_group": {}}, "jobs": {"job": {"runs-on": runs_on}}}
    found = _merge_group_hosted_jobs(Path("x.yml"), wf)
    assert len(found) == 1
    assert found[0].startswith("x.yml:job -> ")


@pytest.mark.parametrize(
    ("runs_on", "pool"),
    [
        (_MQ_ROUTE, "meho-runners-ci"),
        (
            "${{ github.event_name == 'merge_group' && 'meho-runners-ci-heavy-queue'"
            " || 'meho-runners-ci-heavy' }}",
            "meho-runners-ci-heavy-queue",
        ),
        (
            "${{ (github.event_name == 'pull_request' && "
            "github.event.pull_request.head.repo.full_name != github.repository) && "
            "'ubuntu-latest' || 'meho-runners-ci' }}",
            "meho-runners-ci",
        ),
        ("meho-runners-ci-heavy", "meho-runners-ci-heavy"),
    ],
    ids=["merge-queue-route", "merge-queue-own-route", "fork-route", "plain-label"],
)
def test_merge_group_label_reads_the_known_routes(runs_on: str, pool: str) -> None:
    assert _merge_group_label(runs_on) == pool


def test_merge_group_hosted_check_ignores_workflows_without_merge_group() -> None:
    wf = {"on": {"pull_request": {}}, "jobs": {"hosted": {"runs-on": "ubuntu-latest"}}}
    assert _merge_group_hosted_jobs(Path("x.yml"), wf) == []


def test_pull_request_workflows_cancel_old_runs_but_not_merge_group() -> None:
    # A new push cancels the run of the old commit; a merge-queue run is never
    # cancelled by a newer one.
    bad = []
    for path in _workflow_files():
        wf = _load_workflow(path)
        names = _trigger_names(_triggers(wf))
        if "pull_request" not in names and "pull_request_target" not in names:
            continue
        concurrency = wf.get("concurrency")
        if not isinstance(concurrency, dict) and path.name != "merge-queue-cleanup.yml":
            bad.append(f"{path.name}: no concurrency")
            continue
        if not isinstance(concurrency, dict):
            continue
        cancel = concurrency.get("cancel-in-progress")
        if cancel is False:
            bad.append(f"{path.name}: cancel-in-progress is false")
        elif (
            isinstance(cancel, str) and "merge_group" in names and "!= 'merge_group'" not in cancel
        ):
            bad.append(f"{path.name}: cancel-in-progress does not exclude merge_group")
        elif cancel is True and "merge_group" in names:
            bad.append(f"{path.name}: cancels merge_group runs")
    assert not bad, "; ".join(bad)


# --- fork pull requests get an honest CI signal (#4835) ---------------------

_CI_FORK_GUARD = "head.repo.full_name == github.repository"
_FORK_OPEN_JOBS = [
    "changes",
    "python-lint",
    "python-unit-lane",
    "go-lint-test",
    "cli-api-snapshot-freshness",
    "helm-lint-template",
]


def _ci_jobs() -> dict[str, Any]:
    return cast("dict[str, Any]", _load_workflow(_WORKFLOWS_DIR / "ci.yml")["jobs"])


@pytest.mark.parametrize("name", _FORK_OPEN_JOBS)
def test_hosted_ci_jobs_run_on_a_fork_pull_request(name: str) -> None:
    # These jobs use a hosted runner on a pull request and read no secret, so
    # a fork pull request may run them.
    assert _CI_FORK_GUARD not in str(_ci_jobs()[name].get("if", ""))


def test_ci_jobs_on_the_own_pool_skip_a_fork_pull_request() -> None:
    # Every other pull_request job that can use an own pool keeps the guard.
    # A job that never runs on a pull request needs none.
    bad = []
    for name, job in _ci_jobs().items():
        if name in _FORK_OPEN_JOBS:
            continue
        runs_on = _runs_on_str(job)
        on_own_pool = (
            _INTERNAL_POOL_MARKER in runs_on
            and not _MERGE_QUEUE_ROUTE.fullmatch(runs_on)
            and not _SWITCHED_MERGE_QUEUE_ROUTE.fullmatch(runs_on)
        )
        job_if = " ".join(str(job.get("if", "")).split())
        if _NOT_PULL_REQUEST.fullmatch(job_if):
            continue
        if on_own_pool and _CI_FORK_GUARD not in job_if:
            bad.append(name)
    assert not bad, bad


def test_unit_lane_says_when_a_fork_pull_request_ran_no_unit_tests() -> None:
    step = _ci_jobs()["python-unit-lane"]["steps"][0]
    assert "head.repo.full_name != github.repository" in step["env"]["IS_FORK_PR"]
    script = step["run"]
    assert "the unit tests did not run" in script
    assert "merge queue" in script
    assert "Pull requests from forks" in script
    # ci.yml has no trigger for a plain branch push, so the maintainer
    # step must open a pull request to start CI.
    assert "draft pull request" in script
    assert "full SHA" in script


def test_contributing_fork_steps_start_a_ci_run() -> None:
    text = (_REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    section = text.split("### Pull requests from forks", 1)[1].split("\n## ", 1)[0]
    assert "gh pr create --draft" in section
    # The maintainer pushes the exact commit they read, not the fork branch.
    assert "git push origin <full-sha>:refs/heads/ci/pr-<number>" in section
    triggers = _triggers(_load_workflow(_WORKFLOWS_DIR / "ci.yml"))
    # A pushed ci/pr-<number> branch starts no run, because ci.yml has no
    # push trigger; the draft pull request starts the run. ci.yml can be
    # started by hand (#7236), but only a maintainer does that, never a push.
    assert "push" not in triggers


# --- values from pull request code reach a script only through env: ----------
#
# On a fork pull request the change detector runs code from the pull request.
# A job output or a pull request field must never sit inside the text of a
# `run:` script. It goes through `env:` and the script reads a shell variable.
# The rule holds in every workflow file that starts on `pull_request`.

_UNSAFE_IN_RUN = re.compile(
    r"\$\{\{[^}]*(\bneeds\.|\bsteps\.[\w-]+\.outputs\.|\bgithub\.head_ref\b"
    r"|\bgithub\.event\.pull_request\.|toJSON\(\s*needs\b)",
    re.IGNORECASE,
)

# Values the workflow itself fixes, or that a fork cannot change. Each entry:
# (file, job) -> why the value may stay in a `run:` text. Keep it short.
_RUN_VALUE_ALLOWED: dict[tuple[str, str], str] = {}


# The only terms that prove a fork pull request cannot start a job. Any other
# term, such as a negation, counts as reachable.
_FORK_CANNOT_START_TERMS = frozenset(
    {"github.event.pull_request.head.repo.full_name == github.repository", _PUSH_ONLY}
)


def _split_top_level(expr: str, operator: str) -> list[str]:
    parts, depth, start, i = [], 0, 0, 0
    while i < len(expr):
        char = expr[i]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and expr.startswith(operator, i):
            parts.append(expr[start:i])
            start = i + len(operator)
            i += len(operator) - 1
        i += 1
    parts.append(expr[start:])
    return [part.strip() for part in parts]


def _fork_cannot_start(condition: str) -> bool:
    """True when the whole `if:` condition is false for a fork pull request.

    An `||` holds only when every arm holds. An `&&` holds when one term holds.
    A term holds when it is exactly the same-repository check, exactly a
    push-only check, or a bracket group that holds. Any other form is reachable.
    """
    expr = condition.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if not expr:
        return False
    arms = _split_top_level(expr, "||")
    if len(arms) > 1:
        return all(_fork_cannot_start(arm) for arm in arms)
    terms = _split_top_level(expr, "&&")
    if len(terms) > 1:
        return any(_fork_cannot_start(term) for term in terms)
    term = terms[0]
    if term.startswith("(") and term.endswith(")"):
        return _fork_cannot_start(term[1:-1])
    return " ".join(term.split()) in _FORK_CANNOT_START_TERMS


def _unsafe_run_steps(jobs: dict[str, Any]) -> list[str]:
    found = []
    for job_name, job in jobs.items():
        if _fork_cannot_start(str(job.get("if", ""))):
            continue
        for index, step in enumerate(job.get("steps") or []):
            if _UNSAFE_IN_RUN.search(str(step.get("run", ""))):
                found.append(f"{job_name} step {index} ({step.get('name', '')})")
    return found


def _pull_request_workflows(paths: list[Path]) -> list[Path]:
    return [path for path in paths if "pull_request" in _triggers(_load_workflow(path))]


def test_run_scripts_of_fork_jobs_hold_no_job_output() -> None:
    bad = []
    for path in _pull_request_workflows(_workflow_files()):
        jobs = _load_workflow(path)["jobs"]
        for found in _unsafe_run_steps(jobs):
            job_name = found.split(" step ", 1)[0]
            if (path.name, job_name) not in _RUN_VALUE_ALLOWED:
                bad.append(f"{path.name}: {found}")
    assert not bad, (
        "These steps put a job result, a step output or a pull request field into "
        "the text of a run: script. Pass it through env: instead: " + "; ".join(bad)
    )


def test_pull_request_workflows_include_both_file_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.yml").write_text("on: pull_request\njobs: {}\n")
    (tmp_path / "b.yaml").write_text("on: [pull_request]\njobs: {}\n")
    (tmp_path / "c.yaml").write_text("on: push\njobs: {}\n")
    monkeypatch.setattr(sys.modules[__name__], "_WORKFLOWS_DIR", tmp_path)
    found = _pull_request_workflows(_workflow_files())
    assert [path.name for path in found] == ["a.yml", "b.yaml"]


def test_run_value_allow_list_has_a_reason_for_each_entry() -> None:
    assert all(reason.strip() for reason in _RUN_VALUE_ALLOWED.values())


@pytest.mark.parametrize(
    ("condition", "fork_cannot_start"),
    [
        ("github.event.pull_request.head.repo.full_name == github.repository", True),
        ("github.event_name == 'push'", True),
        ("always() && github.event.pull_request.head.repo.full_name == github.repository", True),
        (
            "github.event_name != 'pull_request' || "
            "(github.event.pull_request.head.repo.full_name == github.repository && "
            "needs.changes.outputs.chart == 'true')",
            False,
        ),
        (
            "(github.event.pull_request.head.repo.full_name == github.repository) || "
            "(github.event.pull_request.head.repo.full_name == github.repository && x)",
            True,
        ),
        ("a || github.event.pull_request.head.repo.full_name == github.repository", False),
        ("${{ !(github.event.pull_request.head.repo.full_name == github.repository) }}", False),
        ("!(github.event_name == 'push')", False),
        ("github.event.pull_request.head.repo.full_name == github.repository == false", False),
        ("github.event.pull_request.head.repo.full_name != github.repository", False),
        ("always()", False),
        ("", False),
    ],
)
def test_fork_cannot_start_reads_the_whole_condition(
    condition: str, fork_cannot_start: bool
) -> None:
    assert _fork_cannot_start(condition) is fork_cannot_start


@pytest.mark.parametrize(
    "expression",
    [
        "${{ needs.changes.outputs.docs_only }}",
        "${{ needs.changes.result }}",
        "${{ github.event.pull_request.head.ref }}",
        "${{ steps.package.outputs.tarball }}",
        "${{ github.head_ref }}",
        "${{ toJSON(needs) }}",
    ],
)
def test_unsafe_run_check_flags_an_expression_in_a_script(expression: str) -> None:
    jobs = {"lane": {"steps": [{"name": "s", "run": f"value='{expression}'"}]}}
    assert _unsafe_run_steps(jobs) == ["lane step 0 (s)"]


def test_unsafe_run_check_accepts_env() -> None:
    jobs = {
        "lane": {
            "steps": [
                {
                    "env": {"DOCS_ONLY": "${{ needs.changes.outputs.docs_only }}"},
                    "run": 'echo "${DOCS_ONLY}"',
                }
            ]
        }
    }
    assert _unsafe_run_steps(jobs) == []
