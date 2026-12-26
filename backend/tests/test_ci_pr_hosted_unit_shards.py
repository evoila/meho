# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for unit shards 1-3 of a pull request on GitHub-hosted runners.

With the repository variable ``MEHO_CI_PR_HOSTED`` set to ``on``, the job
``python-unit-shard-hosted`` runs unit shards 1-3 of a pull request on
``ubuntu-latest``. The promises these tests check:

* only the free ``ubuntu-latest`` label, and a re-run uses our own pool;
* the job names no secret, no ``environment`` and no ``id-token``, and its
  steps are the steps of the second-site job, as aliases;
* never in the merge queue, the nightly run or for a fork;
* the shard split for every case, and the required check still needs all
  six shards;
* ``python-unit-shard``, the one job that checks the pinned vendor API
  files, keeps a shard on our own pool in every switch state;
* ``scripts/ci/pick_pr_hosted.sh`` picks the hosted runners only when every
  rule holds.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import _outside_backend_tests as outside
from tests.test_ci_backend_python_skip import _detect
from tests.test_ci_second_runner_site import (
    _CI,
    _assert_ci_outside_jobs_names_no_secret,
    _assert_no_secret_environment_or_id_token,
    _bash_step,
    _ci_jobs,
    _expression,
    _fake,
    _iso,
    _job_text,
    _run,
    _smoke_run,
    _step,
    _without_comments,
)

_JOB = "python-unit-shard-hosted"
_SHARD_JOB = "python-unit-shard"
_SECOND_SITE = "python-unit-shard-second-site"
_THIRD_SITE = "python-unit-shard-third-site"
# backend/tests/<this> -> parents[2] == repo root
_PICK = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "pick_pr_hosted.sh"
_REPO = "example-org/example-repo"
_HEAVY = "meho-runners-ci-heavy"
_LEFT_OUT = {
    "Check that this runner is on the second site",
    "Hide the proxy name in the test reports",
    "Upload per-test times (input for the shard split)",
}


def _context(
    event: str = "pull_request",
    head: str = _REPO,
    attempt: str = "1",
    **outputs: str,
) -> dict[str, Any]:
    values = {
        "docs_only": "false",
        "backend_python": "true",
        "single_connector": "",
        "test_map": "false",
        "test_map_matrix": "",
        "second_site": "",
        "third_site": "",
        "second_site_more": "",
        "third_site_more": "",
        "pr_hosted": "",
        **outputs,
    }
    return {
        "github.event_name": event,
        "github.event.pull_request.head.repo.full_name": head,
        "github.repository": _REPO,
        "github.run_attempt": attempt,
        **{f"needs.changes.outputs.{key}": value for key, value in values.items()},
    }


def _runs(job: str, context: dict[str, Any]) -> bool:
    return bool(_expression("${{ " + _ci_jobs()[job]["if"] + " }}", context))


def _runner(job: str, context: dict[str, Any]) -> str:
    return cast("str", _expression(_ci_jobs()[job]["runs-on"], context))


def _shard_matrix(job: str, context: dict[str, Any]) -> list[int]:
    value = _ci_jobs()[job]["strategy"]["matrix"]["shard"]
    if isinstance(value, list):
        return cast("list[int]", value)
    text = str(value)
    inner = re.fullmatch(r"\$\{\{ fromJSON\((?P<body>.*)\) \}\}", text)
    assert inner is not None, text
    return cast("list[int]", json.loads(_expression("${{ " + inner.group("body") + " }}", context)))


def _placement(context: dict[str, Any]) -> dict[int, str]:
    """Which runner each of the six shards gets in this case."""
    placed: dict[int, str] = {}
    for job in (_SHARD_JOB, _JOB, _SECOND_SITE, _THIRD_SITE):
        if _runs(job, context):
            for shard in _shard_matrix(job, context):
                assert shard not in placed, f"shard {shard} runs twice"
                placed[shard] = _runner(job, context)
    return placed


_POOL = dict.fromkeys(range(1, 7), _HEAVY)
_HOSTED_1_3 = {**_POOL, 1: "ubuntu-latest", 2: "ubuntu-latest", 3: "ubuntu-latest"}
_SITE2 = "meho-runners-ci-heavy-site2"


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (_context(), _POOL),
        (_context(pr_hosted="on"), _HOSTED_1_3),
        (_context(second_site="on"), {**_POOL, 5: _SITE2, 6: _SITE2}),
        (
            _context(pr_hosted="on", second_site="on"),
            {**_HOSTED_1_3, 1: _HEAVY, 5: _SITE2, 6: _SITE2},
        ),
        (_context(event="merge_group"), dict.fromkeys(range(1, 7), "meho-runners-ci-heavy-queue")),
        (_context(event="schedule"), _POOL),
        (_context(head="someone/fork"), {}),
        # "Re-run failed jobs" keeps the old `changes` output.
        (_context(attempt="2", pr_hosted="on"), _POOL),
    ],
    ids=[
        "switch-off",
        "switch-on",
        "site-on-switch-off",
        "switch-on-and-site-on",
        "merge-queue",
        "nightly",
        "fork",
        "re-run",
    ],
)
def test_each_shard_gets_its_runner(context: dict[str, Any], expected: dict[int, str]) -> None:
    assert _placement(context) == expected


_VERIFY = "Verify spec-shelf provisioned the pinned specs"
_SWITCH_STATES = [
    {"pr_hosted": "", "second_site": ""},
    {"pr_hosted": "", "second_site": "on"},
    {"pr_hosted": "on", "second_site": ""},
    {"pr_hosted": "on", "second_site": "on"},
]


@pytest.mark.parametrize(
    "state", _SWITCH_STATES, ids=lambda s: f"{s['pr_hosted']}-{s['second_site']}"
)
def test_the_pool_job_runs_the_spec_shelf_check_in_every_switch_state(
    state: dict[str, str],
) -> None:
    context = _context(**state)
    placement = _placement(context)
    assert sorted(placement) == [1, 2, 3, 4, 5, 6]
    assert _runs(_SHARD_JOB, context)
    pool_shards = _shard_matrix(_SHARD_JOB, context)
    assert pool_shards
    assert all(placement[shard] == _HEAVY for shard in pool_shards)
    # The verify step is only in python-unit-shard.
    jobs = _ci_jobs()
    holders = [
        name
        for name, job in jobs.items()
        if any(s.get("name") == _VERIFY for s in job.get("steps", []))
    ]
    assert _SHARD_JOB in holders
    assert not {_JOB, _SECOND_SITE, _THIRD_SITE} & set(holders)


@pytest.mark.parametrize("event", ["merge_group", "schedule", "push", "workflow_dispatch"])
def test_job_never_runs_outside_a_pull_request(event: str) -> None:
    assert not _runs(_JOB, _context(event=event, pr_hosted="on"))


def test_job_never_runs_for_a_fork() -> None:
    assert not _runs(_JOB, _context(head="someone/fork", pr_hosted="on"))


def test_job_runs_only_when_the_pick_says_on() -> None:
    assert _runs(_JOB, _context(pr_hosted="on"))
    for value in ("", "ON", "off", "true"):
        assert not _runs(_JOB, _context(pr_hosted=value))


@pytest.mark.parametrize(
    ("attempt", "label"), [("1", "ubuntu-latest"), ("2", _HEAVY), ("3", _HEAVY)]
)
def test_only_the_free_label_and_a_re_run_goes_home(attempt: str, label: str) -> None:
    assert _runner(_JOB, {"github.run_attempt": attempt}) == label
    labels = set(re.findall(r"'([^']+)'", _ci_jobs()[_JOB]["runs-on"])) - {"1"}
    assert labels == {"ubuntu-latest", _HEAVY}


def test_job_shape() -> None:
    jobs = _ci_jobs()
    job = jobs[_JOB]
    assert job["name"] == "Python unit shard ${{ matrix.shard }}/6"
    assert set(job["strategy"]["matrix"]) == {"shard"}
    assert _shard_matrix(_JOB, _context(pr_hosted="on")) == [1, 2, 3]
    assert _shard_matrix(_JOB, _context(pr_hosted="on", second_site="on")) == [2, 3]

    assert job["needs"] == "changes"
    assert job["permissions"] == {"contents": "read"}
    assert job["cache-mode"] == "read"
    assert "continue-on-error" not in job
    assert job["timeout-minutes"] == jobs[_SHARD_JOB]["timeout-minutes"]


def test_split_when_both_switches_are_on() -> None:
    context = _context(pr_hosted="on", second_site="on")
    assert _shard_matrix(_SHARD_JOB, context) == [1, 4]
    assert _shard_matrix(_JOB, context) == [2, 3]
    assert _shard_matrix(_SECOND_SITE, context) == [5, 6]
    assert sorted(_placement(context)) == [1, 2, 3, 4, 5, 6]


def test_job_names_no_secret_environment_or_id_token() -> None:
    _assert_no_secret_environment_or_id_token(_without_comments(_job_text(_JOB)))
    job = _ci_jobs()[_JOB]
    # The job as GitHub reads it: with every alias filled in.
    _assert_no_secret_environment_or_id_token(yaml.safe_dump(job))
    assert "environment" not in job
    assert set(job["env"]) == {"MEHO_CONSUMER_DOCS_ROOT"}
    _assert_ci_outside_jobs_names_no_secret(_CI.read_text())


def test_a_secret_in_a_shared_step_is_found() -> None:
    text = _CI.read_text()
    marker = "      - &unit-helm\n        name: Install Helm\n"
    assert text.count(marker) == 1
    changed = text.replace(marker, marker + "        env:\n          T: ${{ secrets.X }}\n", 1)
    with pytest.raises(AssertionError):
        _assert_no_secret_environment_or_id_token(yaml.safe_dump(_ci_jobs(changed)[_JOB]))


def test_steps_are_aliases_of_the_second_site_steps() -> None:
    jobs = _ci_jobs()
    second_site = [s for s in jobs[_SECOND_SITE]["steps"] if s["name"] not in _LEFT_OUT]
    assert jobs[_JOB]["steps"] == second_site
    # Aliases, not copies: every step line of the job is `- *name`.
    lines = _without_comments(_job_text(_JOB)).splitlines()
    step_lines = [line for line in lines if line.startswith("      - ")]
    assert step_lines
    assert all(re.fullmatch(r"      - \*[a-z0-9-]+", line) for line in step_lines), step_lines
    uses = [str(s.get("uses", "")) for s in jobs[_JOB]["steps"]]
    assert not any(u.startswith(("actions/upload-artifact@", "actions/cache/save@")) for u in uses)


def test_the_trial_job_is_gone() -> None:
    assert "python-unit-shard-hosted-trial" not in _CI.read_text()


# --- The required check ------------------------------------------------------


def _fan_in(
    tmp_path: Path, *, pr_hosted: str, second_site: str, shards: str, site2: str, hosted: str
) -> subprocess.CompletedProcess[str]:
    script = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["run"]
    values = {
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CHANGES_DOCS_ONLY": "false",
        "CHANGES_BACKEND_PYTHON": "true",
        "CHANGES_SINGLE_CONNECTOR": "",
        "LINT_RESULT": "success",
        "SHARDS_RESULT": shards,
        "CHANGES_SECOND_SITE": second_site,
        "SECOND_SITE_RESULT": site2,
        "CHANGES_THIRD_SITE": "",
        "THIRD_SITE_RESULT": "skipped",
        "CHANGES_PR_HOSTED": pr_hosted,
        "HOSTED_RESULT": hosted,
        "OUTSIDE_RESULT": "skipped",
        "LIGHT_RESULT": "success",
        "INTEGRATION_PR_RESULT": "skipped",
    }
    return _bash_step(script, tmp_path, values)


@pytest.mark.parametrize(
    ("pr_hosted", "second_site", "shards", "site2", "hosted", "passes"),
    [
        # Switch on, site off: shards 4-6 and shards 1-3 must both pass.
        ("on", "", "success", "skipped", "success", True),
        ("on", "", "success", "skipped", "failure", False),
        ("on", "", "success", "skipped", "cancelled", False),
        ("on", "", "success", "skipped", "skipped", False),
        ("on", "", "failure", "skipped", "success", False),
        ("on", "", "skipped", "skipped", "success", False),
        ("on", "", "success", "success", "success", False),
        # Switch on, site on: python-unit-shard runs shards 1 and 4 and must pass.
        ("on", "on", "success", "success", "success", True),
        ("on", "on", "success", "failure", "success", False),
        ("on", "on", "success", "success", "failure", False),
        ("on", "on", "skipped", "success", "success", False),
        ("on", "on", "success", "skipped", "success", False),
        # Switch off: the hosted job must be skipped.
        ("", "", "success", "skipped", "skipped", True),
        ("", "", "success", "skipped", "success", False),
        ("", "", "success", "skipped", "failure", False),
        ("", "on", "success", "success", "skipped", True),
        ("", "on", "success", "success", "success", False),
    ],
)
def test_the_required_check_needs_all_six_shards(
    tmp_path: Path,
    pr_hosted: str,
    second_site: str,
    shards: str,
    site2: str,
    hosted: str,
    passes: bool,
) -> None:
    result = _fan_in(
        tmp_path,
        pr_hosted=pr_hosted,
        second_site=second_site,
        shards=shards,
        site2=site2,
        hosted=hosted,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    "state", _SWITCH_STATES, ids=lambda s: f"{s['pr_hosted']}-{s['second_site']}"
)
@pytest.mark.parametrize("pool", ["skipped", "", "failure", "cancelled", "success"])
def test_the_required_check_needs_the_spec_shelf_job(
    tmp_path: Path, state: dict[str, str], pool: str
) -> None:
    result = _fan_in(
        tmp_path,
        pr_hosted=state["pr_hosted"],
        second_site=state["second_site"],
        shards=pool,
        site2="success" if state["second_site"] == "on" else "skipped",
        hosted="success" if state["pr_hosted"] == "on" else "skipped",
    )
    assert (result.returncode == 0) is (pool == "success"), result.stdout + result.stderr
    if pool != "success":
        assert "no job checked the pinned vendor API files" in result.stdout


def test_the_required_check_keeps_its_name_and_needs_the_hosted_job() -> None:
    lane = _ci_jobs()["python-unit-lane"]
    assert lane["name"] == "Python (ruff + mypy + pytest)"
    assert _JOB in lane["needs"]
    assert lane["if"] == "always()"


# --- The decision: pick_pr_hosted.sh ------------------------------------------


def _pick(
    tmp_path: Path, *, hosted_file_content: str | None = "ok 0 1 1 1\n", **overrides: str | None
) -> tuple[str, str]:
    hosted_file = tmp_path / "hosted-waiting.txt"
    if hosted_file_content is not None:
        hosted_file.write_text(hosted_file_content)
    env: dict[str, str | None] = {
        "MEHO_CI_PR_HOSTED": "on",
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": _REPO,
        "RUN_ATTEMPT": "1",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "false",
        "HOSTED_WAITING_FILE": str(hosted_file),
        **overrides,
    }
    output = tmp_path / "output"
    output.write_text("")
    result = _run(
        _PICK,
        tmp_path,
        {"GITHUB_OUTPUT": str(output), **{k: v for k, v in env.items() if v is not None}},
    )
    assert result.returncode == 0, result.stderr
    return output.read_text(), result.stdout


def test_pick_on_when_every_rule_holds(tmp_path: Path) -> None:
    output, notice = _pick(tmp_path)
    assert output == "pr_hosted=on\n"
    assert "::notice title=Unit shards 1-3::" in notice


@pytest.mark.parametrize(
    "overrides",
    [
        {"MEHO_CI_PR_HOSTED": None},
        {"MEHO_CI_PR_HOSTED": ""},
        {"MEHO_CI_PR_HOSTED": "ON"},
        {"MEHO_CI_PR_HOSTED": "true"},
        {"EVENT_NAME": "merge_group"},
        {"EVENT_NAME": "schedule"},
        {"EVENT_NAME": None},
        {"HEAD_REPO": "someone/fork"},
        {"HEAD_REPO": None},
        {"RUN_ATTEMPT": "2"},
        {"RUN_ATTEMPT": None},
        {"DOCS_ONLY": "true"},
        {"DOCS_ONLY": None},
        {"BACKEND_PYTHON": "false"},
        {"SINGLE_CONNECTOR": "vault"},
        {"TEST_MAP": "true"},
    ],
)
def test_pick_keeps_today_s_pool(tmp_path: Path, overrides: dict[str, str | None]) -> None:
    output, notice = _pick(tmp_path, **overrides)
    assert output == "pr_hosted=\n"
    assert "today's pool" in notice


def test_pick_step_can_never_break_the_changes_job() -> None:
    changes = _ci_jobs()["changes"]
    step = _step("changes", "Pick the runners for unit shards 1-3")
    # The last step, so no step depends on it.
    assert step == changes["steps"][-1]
    assert step["id"] == "pr-hosted"
    assert step["env"]["TEST_MAP"] == changes["outputs"]["test_map"]
    assert step["env"]["RUN_ATTEMPT"] == "${{ github.run_attempt }}"
    assert step["continue-on-error"] is True
    assert step["timeout-minutes"] == 2
    assert step["run"] == "bash scripts/ci/pick_pr_hosted.sh"
    assert step["env"]["MEHO_CI_PR_HOSTED"] == "${{ vars.MEHO_CI_PR_HOSTED }}"
    assert changes["outputs"]["pr_hosted"] == "${{ steps.pr-hosted.outputs.pr_hosted }}"
    # Shares the hosted-waiting count file with the runner-site pick (zero extra reads).
    site_step = _step("changes", "Pick the runner sites for unit shards 2-6")
    assert step["env"]["HOSTED_WAITING_FILE"] == site_step["env"]["HOSTED_WAITING_FILE"]
    assert step["env"]["HOSTED_WAITING_FILE"].startswith("${{ runner.temp }}/")


# --- Queue-count gate: shared job lists from pick_second_site.sh --------------

_SITE_PICK = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "pick_second_site.sh"
_SMOKE2 = "second-site-smoke.yml"
_SMOKE3 = "third-site-smoke.yml"


def _run_both_picks(
    tmp_path: Path,
    *,
    site_runs: dict[str, str] | None = None,
    site_jobs: dict[str, str] | None = None,
    second_site: str = "on",
    third_site: str = "on",
    pr_hosted: str = "on",
    run_site_pick: bool = True,
) -> tuple[str, str, list[str]]:
    """Run ``pick_second_site.sh`` then ``pick_pr_hosted.sh`` sharing one file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    answers = tmp_path / "answers"
    answers.mkdir(parents=True, exist_ok=True)
    (answers / f"smoke-{_SMOKE2}").write_text(
        json.dumps({"workflow_runs": [_smoke_run(600, run_id=4242)]})
    )
    (answers / f"smoke-{_SMOKE3}").write_text(
        json.dumps({"workflow_runs": [_smoke_run(600, run_id=4343)]})
    )
    (answers / "pass-4242").write_text(
        json.dumps(
            {"jobs": [{"name": "Smoke check of the second runner site", "conclusion": "success"}]}
        )
    )
    (answers / "pass-4343").write_text(
        json.dumps(
            {"jobs": [{"name": "Smoke check of the third runner site", "conclusion": "success"}]}
        )
    )
    for workflow, text in (site_runs or {}).items():
        (answers / f"runs-{workflow}").write_text(text)
    for run_id, text in (site_jobs or {}).items():
        (answers / f"jobs-{run_id}").write_text(text)
    calls = tmp_path / "calls.log"
    _fake(
        bin_dir,
        "gh",
        f"""echo "$*" >> "{calls}"
args="$*"
case "$args" in
  *"status=completed"*)
    rest="${{args#*/actions/workflows/}}"
    file="{answers}/smoke-${{rest%%/*}}"; empty='{{"workflow_runs": []}}' ;;
  *"/attempts/"*)
    rest="${{args#*/actions/runs/}}"
    file="{answers}/pass-${{rest%%/*}}"; empty='{{"jobs": []}}' ;;
  *"/actions/workflows/"*)
    rest="${{args#*/actions/workflows/}}"
    file="{answers}/runs-${{rest%%/*}}"; empty='{{"workflow_runs": []}}' ;;
  *"/actions/runs/"*)
    rest="${{args#*/actions/runs/}}"
    file="{answers}/jobs-${{rest%%/*}}"; empty='{{"jobs": []}}' ;;
  *) exit 1 ;;
esac
case "$args" in *"&page="*) page="${{args##*&page=}}"; page="${{page%%&*}}" ;; *) page=1 ;; esac
if [ -f "$file.p$page" ]; then file="$file.p$page"; fi
if [ ! -f "$file" ]; then echo "$empty"; exit 0; fi
if [ "$(cat "$file")" = FAIL ]; then exit 1; fi
cat "$file"
""",
    )
    hosted_file = tmp_path / "pr-hosted-waiting.txt"
    base_env = {
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": _REPO,
        "ACTOR": "someone",
        "COVERAGE_LABEL": "false",
        "RUN_ATTEMPT": "1",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "false",
        "HOSTED_WAITING_FILE": str(hosted_file),
    }
    if run_site_pick:
        site_output = tmp_path / "site-output"
        site_output.write_text("")
        site_res = _run(
            _SITE_PICK,
            tmp_path,
            {
                **base_env,
                "GITHUB_OUTPUT": str(site_output),
                "MEHO_CI_SECOND_SITE": second_site,
                "MEHO_CI_THIRD_SITE": third_site,
            },
        )
        assert site_res.returncode == 0, site_res.stderr

    hosted_output = tmp_path / "hosted-output"
    hosted_output.write_text("")
    hosted_res = _run(
        _PICK,
        tmp_path,
        {
            **base_env,
            "GITHUB_OUTPUT": str(hosted_output),
            "MEHO_CI_PR_HOSTED": pr_hosted,
        },
    )
    assert hosted_res.returncode == 0, hosted_res.stderr
    found = calls.read_text().splitlines() if calls.exists() else []
    return hosted_output.read_text(), hosted_res.stdout, found


def _ci_open_runs(*run_ids: int) -> str:
    return json.dumps(
        {
            "workflow_runs": [
                {"id": run_id, "status": "in_progress", "event": "pull_request"}
                for run_id in run_ids
            ]
        }
    )


def _jobs_payload(*jobs: dict[str, Any]) -> str:
    return json.dumps({"jobs": list(jobs)})


def test_max_hosted_waiting_default_is_three() -> None:
    match = re.search(r"^max_hosted_waiting=(\d+)$", _PICK.read_text(), re.MULTILINE)
    assert match is not None
    assert int(match.group(1)) == 3


@pytest.mark.parametrize("waiting", [0, 1, 2, 3])
def test_pick_on_when_hosted_waiting_is_at_most_limit(tmp_path: Path, waiting: int) -> None:
    output, notice = _pick(tmp_path, hosted_file_content=f"ok {waiting} 2 2 1\n")
    assert output == "pr_hosted=on\n"
    assert f"{waiting} jobs wait for a GitHub-hosted runner (limit 3" in notice


@pytest.mark.parametrize("waiting", [4, 12, 51])
def test_pick_keeps_today_s_pool_when_hosted_waiting_exceeds_limit(
    tmp_path: Path, waiting: int
) -> None:
    output, notice = _pick(tmp_path, hosted_file_content=f"ok {waiting} 2 2 1\n")
    assert output == "pr_hosted=\n"
    assert f"today's pool: {waiting} jobs wait for a GitHub-hosted runner (limit 3)" in notice


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "fail 1\n",
        "fail 2\n",
        "ok 0 0 0 1\n",
        "ok 1 1 3 0\n",
        "ok -1 1 1 1\n",
        "ok abc 1 1 1\n",
        "ok 0 1 1 2\n",
        "ok 0 1 1 1 extra\n",
        "garbage\n",
    ],
    ids=[
        "missing-file",
        "empty-file",
        "read-failed",
        "read-budget-exhausted",
        "zero-runs-read",
        "stopped-early-incomplete",
        "negative-waiting",
        "non-integer-waiting",
        "bad-complete-flag",
        "extra-tokens",
        "garbage",
    ],
)
def test_pick_fails_closed_on_missing_failed_or_malformed_hosted_count(
    tmp_path: Path, content: str | None
) -> None:
    output, notice = _pick(tmp_path, hosted_file_content=content)
    assert output == "pr_hosted=\n"
    assert "today's pool" in notice


def test_pick_fails_closed_when_hosted_waiting_file_env_is_unset(tmp_path: Path) -> None:
    output, notice = _pick(tmp_path, HOSTED_WAITING_FILE=None)
    assert output == "pr_hosted=\n"
    assert "today's pool" in notice


def test_pick_rejects_over_limit_even_when_site_pick_stopped_early(tmp_path: Path) -> None:
    output, notice = _pick(tmp_path, hosted_file_content="ok 4 1 3 0\n")
    assert output == "pr_hosted=\n"
    assert "today's pool: 4 jobs wait for a GitHub-hosted runner (limit 3)" in notice


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_switch_on_and_zero_hosted_waiting_picks_on(tmp_path: Path) -> None:
    output, notice, calls = _run_both_picks(
        tmp_path,
        site_runs={"ci.yml": _ci_open_runs(7)},
        site_jobs={
            "7": _jobs_payload(
                {"status": "in_progress", "labels": ["ubuntu-latest"]},
                {"status": "completed", "labels": ["ubuntu-latest"]},
                {"status": "queued", "labels": [_HEAVY]},
                {"status": "queued", "labels": ["self-hosted", "ubuntu-latest"]},
            )
        },
    )
    assert output == "pr_hosted=on\n"
    assert "0 jobs wait for a GitHub-hosted runner (limit 3" in notice
    assert calls  # site pick ran


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_switch_on_and_four_hosted_waiting_keeps_today_s_pool(tmp_path: Path) -> None:
    output, notice, _calls = _run_both_picks(
        tmp_path,
        site_runs={"ci.yml": _ci_open_runs(7, 8)},
        site_jobs={
            "7": _jobs_payload(
                {"status": "queued", "labels": ["ubuntu-latest"]},
                {"status": "waiting", "labels": ["ubuntu-24.04"]},
            ),
            "8": _jobs_payload(
                {"status": "requested", "labels": ["windows-latest"]},
                {"status": "pending", "labels": ["macos-latest"]},
            ),
        },
    )
    assert output == "pr_hosted=\n"
    assert "today's pool: 4 jobs wait for a GitHub-hosted runner (limit 3)" in notice


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_switch_on_and_unreadable_job_lists_keeps_today_s_pool(tmp_path: Path) -> None:
    output, notice, _calls = _run_both_picks(
        tmp_path,
        site_runs={"ci.yml": _ci_open_runs(7)},
        site_jobs={"7": "FAIL"},
    )
    assert output == "pr_hosted=\n"
    assert "today's pool: could not count the jobs that wait for a GitHub-hosted runner" in notice


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_switch_on_and_site_pick_off_or_empty_keeps_today_s_pool(
    tmp_path: Path,
) -> None:
    # Both runner sites off: site pick makes no job reads -> hosted stays on today's pool.
    output_off, notice_off, calls_off = _run_both_picks(
        tmp_path / "sites-off",
        second_site="",
        third_site="",
        pr_hosted="on",
    )
    assert output_off == "pr_hosted=\n"
    assert "today's pool" in notice_off
    assert calls_off == []

    # Site pick ran but read zero open ci.yml runs -> hosted stays on today's pool.
    output_empty, notice_empty, _calls_empty = _run_both_picks(
        tmp_path / "empty-runs",
        site_runs={"ci.yml": json.dumps({"workflow_runs": []})},
        pr_hosted="on",
    )
    assert output_empty == "pr_hosted=\n"
    assert "today's pool" in notice_empty


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_switch_off_keeps_today_s_pool_with_no_read(tmp_path: Path) -> None:
    output, notice, calls = _run_both_picks(
        tmp_path,
        run_site_pick=False,
        pr_hosted="",
    )
    assert output == "pr_hosted=\n"
    assert "not switched on" in notice
    assert calls == []


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_all_switches_on_stays_within_sixteen_reads(tmp_path: Path) -> None:
    """With all switches on and 16 open runs, reads stay <= 16 and hosted fails closed.

    Only the 8 newest open runs fit in the read cap, so runs 19-26 go unread
    and hosted shards must stay on today's pool rather than treat a cut-off
    count as complete.
    """
    first_page = json.dumps(
        {"workflow_runs": [{"id": i, "status": "completed"} for i in range(100, 200)]}
    )
    second_page = json.dumps(
        {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": "queued",
                    "event": "pull_request",
                    "created_at": _iso((run_id - 10) * 60),
                }
                for run_id in range(11, 27)
            ]
        }
    )
    output, notice, calls = _run_both_picks(
        tmp_path,
        site_runs={
            "ci.yml.p1": first_page,
            "ci.yml.p2": second_page,
            _SMOKE2: json.dumps(
                {"workflow_runs": [{"id": 9, "status": "queued", "created_at": _iso(30 * 60)}]}
            ),
            _SMOKE3: json.dumps(
                {"workflow_runs": [{"id": 10, "status": "queued", "created_at": _iso(40 * 60)}]}
            ),
        },
        site_jobs={
            str(run_id): _jobs_payload({"status": "in_progress", "labels": ["ubuntu-latest"]})
            for run_id in range(11, 19)
        },
    )
    assert output == "pr_hosted=\n"
    assert "could not finish counting" in notice
    assert "read 8 of 16 open runs" in notice
    assert len(calls) == 16


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_all_switches_on_with_eight_open_runs_picks_on(tmp_path: Path) -> None:
    """When all 8 open ci.yml runs are read cleanly, hosted turns on within <= 16 reads."""
    first_page = json.dumps(
        {"workflow_runs": [{"id": i, "status": "completed"} for i in range(100, 200)]}
    )
    second_page = json.dumps(
        {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": "queued",
                    "event": "pull_request",
                    "created_at": _iso((run_id - 10) * 60),
                }
                for run_id in range(11, 19)
            ]
        }
    )
    output, notice, calls = _run_both_picks(
        tmp_path,
        site_runs={
            "ci.yml.p1": first_page,
            "ci.yml.p2": second_page,
            _SMOKE2: json.dumps(
                {"workflow_runs": [{"id": 9, "status": "queued", "created_at": _iso(30 * 60)}]}
            ),
            _SMOKE3: json.dumps(
                {"workflow_runs": [{"id": 10, "status": "queued", "created_at": _iso(40 * 60)}]}
            ),
        },
        site_jobs={
            str(run_id): _jobs_payload({"status": "in_progress", "labels": ["ubuntu-latest"]})
            for run_id in range(11, 19)
        },
    )
    assert output == "pr_hosted=on\n"
    assert "0 jobs wait for a GitHub-hosted runner (limit 3, read 8 open run(s))" in notice
    assert len(calls) == 16


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_unread_older_runs_with_waiting_hosted_jobs_fail_closed(
    tmp_path: Path,
) -> None:
    """Waiting hosted jobs hidden in unread older open runs must not produce pr_hosted=on."""
    nine_open_runs = json.dumps(
        {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": "queued",
                    "event": "pull_request",
                    "created_at": _iso((run_id - 10) * 60),
                }
                for run_id in range(11, 20)
            ]
        }
    )
    jobs = {
        str(run_id): _jobs_payload({"status": "in_progress", "labels": ["ubuntu-latest"]})
        for run_id in range(11, 19)
    }
    jobs["19"] = _jobs_payload(*[{"status": "queued", "labels": ["ubuntu-latest"]}] * 40)
    output, notice, _calls = _run_both_picks(
        tmp_path,
        site_runs={"ci.yml": nine_open_runs},
        site_jobs=jobs,
    )
    assert output == "pr_hosted=\n"
    assert "could not finish counting" in notice
    assert "read 8 of 9 open runs" in notice


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_early_stop_fails_closed_when_count_is_within_limit(tmp_path: Path) -> None:
    """When both sites stop early on run 7, run 8 is unread -> fail closed."""
    site2_full = [{"status": "queued", "labels": ["meho-runners-ci-heavy-site2"]}] * 8
    site3_full = [{"status": "queued", "labels": ["meho-runners-ci-heavy-site3"]}] * 6
    output, notice, _calls = _run_both_picks(
        tmp_path / "under-limit",
        site_runs={"ci.yml": _ci_open_runs(7, 8)},
        site_jobs={
            "7": _jobs_payload(
                *site2_full,
                *site3_full,
                {"status": "queued", "labels": ["ubuntu-latest"]},
            ),
            "8": _jobs_payload({"status": "queued", "labels": ["ubuntu-latest"]}),
        },
    )
    assert output == "pr_hosted=\n"
    assert "could not finish counting" in notice

    # If the runs already read already exceed the limit, report the limit hit.
    output_over, notice_over, _calls_over = _run_both_picks(
        tmp_path / "over-limit",
        site_runs={"ci.yml": _ci_open_runs(7, 8)},
        site_jobs={
            "7": _jobs_payload(
                *site2_full,
                *site3_full,
                *[{"status": "queued", "labels": ["ubuntu-latest"]}] * 4,
            ),
            "8": _jobs_payload(),
        },
    )
    assert output_over == "pr_hosted=\n"
    assert "today's pool: 4 jobs wait for a GitHub-hosted runner (limit 3)" in notice_over


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_stale_hosted_file_is_cleared_when_sites_are_off(tmp_path: Path) -> None:
    """A leftover hosted count file cannot leak across runs when sites are off."""
    hosted_file = tmp_path / "pr-hosted-waiting.txt"
    hosted_file.write_text("ok 0 1 1 1\n")
    output, notice, calls = _run_both_picks(
        tmp_path,
        second_site="",
        third_site="",
        pr_hosted="on",
    )
    assert not hosted_file.exists()
    assert output == "pr_hosted=\n"
    assert "today's pool" in notice
    assert calls == []


@pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)
def test_end_to_end_unknown_hosted_job_status_fails_closed(tmp_path: Path) -> None:
    """An unknown status on a GitHub-hosted job fails closed to today's pool."""
    output, notice, _calls = _run_both_picks(
        tmp_path,
        site_runs={"ci.yml": _ci_open_runs(7)},
        site_jobs={"7": _jobs_payload({"status": "mystery", "labels": ["ubuntu-latest"]})},
    )
    assert output == "pr_hosted=\n"
    assert "today's pool: could not count the jobs that wait for a GitHub-hosted runner" in notice


# --- A change of only the pick script runs these tests ------------------------


def test_a_change_of_only_the_pick_script_runs_these_tests(tmp_path: Path) -> None:
    outputs = _detect(tmp_path, "pull_request", ["scripts/ci/pick_pr_hosted.sh"])
    # No backend change: only python-outside-backend runs, with this list.
    assert outputs["backend_python"] == "false"
    this_file = "tests/test_ci_pr_hosted_unit_shards.py"
    assert this_file in outside.scan()
