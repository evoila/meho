# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the third runner site in CI.

Unit test shard 4 of a pull request can run on a third runner site, in the
job ``python-unit-shard-third-site``, behind the repository variable
``MEHO_CI_THIRD_SITE``. The most important promises:

* nothing changes while the third site is off, missing or down, and the
  second site keeps working exactly as before;
* the two sites decide on their own: one full site does not stop the other;
* one pick reads each open run's job list once, for both sites;
* the new job has the safety shape of the second-site job;
* every shard runs once in every switch state, and ``python-unit-shard``
  keeps at least one shard;
* the required check needs the new job when it was picked;
* the watchdog watches shard 4 on the third site.

``scripts/ci/pick_second_site.sh`` and ``scripts/ci/second_site_watchdog.sh``
run for real in bash, with ``gh`` and ``sleep`` replaced by small fakes on
``PATH``. ``jq`` is real, so the tests skip where it is missing.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import _outside_backend_tests as outside
from tests.test_ci_backend_python_skip import _detect
from tests.test_ci_pr_hosted_unit_shards import (
    _SHARD_JOB,
    _context,
    _placement,
    _shard_matrix,
)
from tests.test_ci_second_runner_site import (
    _CI,
    _WORKFLOWS,
    _artifact_steps,
    _assert_ci_outside_jobs_names_no_secret,
    _assert_no_secret_environment_or_id_token,
    _bash_step,
    _cancels,
    _ci_jobs,
    _expression,
    _fake,
    _iso,
    _job_text,
    _run,
    _script_value,
    _site_jobs,
    _site_reads,
    _smoke,
    _smoke_run,
    _step,
    _uploaders,
    _watch,
    _watchdog_shard_names,
    _without_comments,
)

# backend/tests/<this> -> parents[2] == repo root
_PICK = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "pick_second_site.sh"
_REPO = "example-org/example-repo"
_JOB = "python-unit-shard-third-site"
_SECOND_JOB = "python-unit-shard-second-site"
_HOSTED_JOB = "python-unit-shard-hosted"
_SITE3 = "meho-runners-ci-heavy-site3"
_SITE2 = "meho-runners-ci-heavy-site2"
_HEAVY = "meho-runners-ci-heavy"
_HOSTED = "ubuntu-latest"
_SMOKE2 = "second-site-smoke.yml"
_SMOKE3 = "third-site-smoke.yml"
_SMOKE2_JOB = "Smoke check of the second runner site"
_SMOKE3_JOB = "Smoke check of the third runner site"
_SITE_CHECK = "Check that this runner is on the third site"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)


def _workflow(name: str) -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load((_WORKFLOWS / name).read_text()))


# --- The decision: pick_second_site.sh for both sites ---------------------------


def _smoke_job(name: str, conclusion: str = "success") -> str:
    return json.dumps({"jobs": [{"name": name, "conclusion": conclusion}]})


def _pick(
    tmp_path: Path,
    *,
    smoke: dict[str, str] | None = None,
    passes: dict[int, str] | None = None,
    site_runs: dict[str, str] | None = None,
    site_jobs: dict[str, str] | None = None,
    **overrides: str | None,
) -> tuple[str, str, list[str], list[str]]:
    """Run the picker with both switches on, unless ``overrides`` says else.

    ``smoke`` answers the list of smoke passes of a smoke workflow, and
    ``passes`` the jobs of a smoke pass by its run id. By default each site
    has a pass 10 minutes ago whose smoke job passed. ``site_runs`` answers
    the run list of a workflow that uses a site (a key ``<file>.p<page>``
    answers only that page), and ``site_jobs`` the job list of a run by its
    id (``<id>.p<page>`` the same). All lists are empty by default, and
    ``FAIL`` makes ``gh`` fail.

    Returns the two answers, the two notices and the ``gh`` calls.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    answers = tmp_path / "answers"
    answers.mkdir()
    smoke_answers = {
        _SMOKE2: json.dumps({"workflow_runs": [_smoke_run(600, run_id=4242)]}),
        _SMOKE3: json.dumps({"workflow_runs": [_smoke_run(600, run_id=4343)]}),
        **(smoke or {}),
    }
    pass_answers = {
        4242: _smoke_job(_SMOKE2_JOB),
        4343: _smoke_job(_SMOKE3_JOB),
        **(passes or {}),
    }
    for workflow, text in smoke_answers.items():
        (answers / f"smoke-{workflow}").write_text(text)
    for run_id, text in pass_answers.items():
        (answers / f"pass-{run_id}").write_text(text)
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
  *"status=success"*)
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
    output = tmp_path / "output.txt"
    env: dict[str, str | None] = {
        "GITHUB_OUTPUT": str(output),
        "MEHO_CI_SECOND_SITE": "on",
        "MEHO_CI_THIRD_SITE": "on",
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": _REPO,
        "ACTOR": "someone",
        "COVERAGE_LABEL": "false",
        "RUN_ATTEMPT": "1",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "false",
        **overrides,
    }
    result = _run(_PICK, tmp_path, {k: v for k, v in env.items() if v is not None})
    assert result.returncode == 0, result.stderr
    lines = output.read_text().splitlines()
    assert [line.split("=")[0] for line in lines] == [
        "second_site",
        "second_site_more",
        "third_site",
        "third_site_more",
    ], lines
    notices = [line for line in result.stdout.splitlines() if line.startswith("::notice")]
    assert len(notices) == 2, result.stdout
    assert notices[0].startswith("::notice title=Unit shards 5-6::")
    assert notices[1].startswith("::notice title=Unit shard 4::")
    found = calls.read_text().splitlines() if calls.exists() else []
    return lines[0].split("=", 1)[1], lines[2].split("=", 1)[1], notices, found


def _open_runs(*run_ids: int | str | None, event: str = "pull_request") -> str:
    runs: list[dict[str, Any]] = []
    for run_id in run_ids:
        run: dict[str, Any] = {"status": "queued", "event": event}
        if run_id is not None:
            run["id"] = run_id
        runs.append(run)
    return json.dumps({"workflow_runs": runs})


def _waiting(site2: int = 0, site3: int = 0, started: int = 0, started2: int = 0) -> str:
    """Jobs that wait for each site, and jobs of the third and second site that started."""
    jobs = [{"name": "Python unit shard 5/6", "status": "queued", "labels": [_SITE2]}] * site2
    jobs += [{"name": "Python unit shard 4/6", "status": "queued", "labels": [_SITE3]}] * site3
    jobs += [{"name": "Python unit shard 4/6", "status": "in_progress", "labels": [_SITE3]}] * (
        started
    )
    jobs += [{"name": "Python unit shard 5/6", "status": "in_progress", "labels": [_SITE2]}] * (
        started2
    )
    return json.dumps({"jobs": jobs})


def _without_times(calls: list[str]) -> list[str]:
    return [re.sub(r"created=%3E%3D[0-9T:Z-]+", "created=", call) for call in calls]


def _job_reads(calls: list[str]) -> list[int]:
    return [
        int(call.split("/actions/runs/")[1].split("/")[0])
        for call in calls
        if "/jobs?per_page=100&filter=all" in call
    ]


def test_both_sites_on_after_recent_smoke_passes(tmp_path: Path) -> None:
    second, third, notices, calls = _pick(tmp_path)
    assert (second, third) == ("on", "on")
    assert "shard 4 uses the third runner site" in notices[1]
    assert "shards 5-6 use the second runner site" in notices[0]
    assert f"repos/{_REPO}/actions/workflows/{_SMOKE3}/runs?branch=main" in calls[2]
    assert f"repos/{_REPO}/actions/runs/4343/attempts/1/jobs" in calls[3]


@pytest.mark.parametrize("switch", [None, "", "off", "ON", "on "])
def test_third_switch_off_keeps_shard_4_and_the_second_site_as_today(
    tmp_path: Path, switch: str | None
) -> None:
    (tmp_path / "today").mkdir()
    (tmp_path / "now").mkdir()
    queue: dict[str, Any] = {
        "site_runs": {"ci.yml": _open_runs(7), _SMOKE3: _open_runs(8)},
        "site_jobs": {"7": _waiting(site2=1, site3=9), "8": _waiting(site3=1)},
    }
    today = _pick(tmp_path / "today", MEHO_CI_THIRD_SITE=None, **queue)
    second, third, notices, calls = _pick(tmp_path / "now", MEHO_CI_THIRD_SITE=switch, **queue)
    assert third == ""
    assert notices[1].endswith("today's pool: the third runner site is not switched on")
    # The second site: the same answer, notice and reads as with no third switch.
    assert second == today[0] == "on"
    assert re.sub(r"\d+ s ago", "", notices[0]) == re.sub(r"\d+ s ago", "", today[2][0])
    # The time in `created=` is taken at each read, so it can differ by a second.
    assert _without_times(calls) == _without_times(today[3])
    assert not any(_SMOKE3 in call for call in calls)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"EVENT_NAME": "push"}, "only a pull request run may use the third site"),
        ({"HEAD_REPO": "stranger/fork"}, "a pull request from a fork never uses the third site"),
        ({"COVERAGE_LABEL": "true"}, "ci-coverage-validate"),
        ({"ACTOR": "dependabot[bot]"}, "Dependabot"),
        ({"RUN_ATTEMPT": "2"}, "re-run"),
        ({"SINGLE_CONNECTOR": "vault"}, "does not run all six unit shards"),
        ({"TEST_MAP": "true"}, "does not run all six unit shards"),
    ],
    ids=[
        "not-a-pull-request",
        "fork",
        "coverage-label",
        "dependabot",
        "attempt-2",
        "one-connector",
        "test-map",
    ],
)
def test_shared_rules_keep_today_s_pool(
    tmp_path: Path, overrides: dict[str, str], reason: str
) -> None:
    second, third, notices, calls = _pick(tmp_path, **overrides)
    assert (second, third) == ("", "")
    assert reason in notices[1]
    assert calls == []


@pytest.mark.parametrize(
    ("smoke", "passes", "reason"),
    [
        ({_SMOKE3: json.dumps({"workflow_runs": []})}, {}, "no smoke run passed"),
        (
            {_SMOKE3: json.dumps({"workflow_runs": [_smoke_run(45 * 60 + 120, run_id=4343)]})},
            {},
            "old",
        ),
        ({}, {4343: _smoke_job(_SMOKE3_JOB, "skipped")}, "the smoke job did not pass"),
        ({}, {4343: _smoke_job(_SMOKE2_JOB)}, "the smoke job did not pass"),
        ({_SMOKE3: "FAIL"}, {}, "could not read the smoke runs"),
        ({}, {4343: "FAIL"}, "could not read the jobs of the newest smoke pass"),
        ({_SMOKE3: "not json"}, {}, "no smoke run passed"),
        ({_SMOKE3: '{"workflow_runs": "x"}'}, {}, "no smoke run passed"),
    ],
    ids=[
        "no-pass",
        "old-pass",
        "skipped-smoke-job",
        "second-site-smoke-job",
        "api-error",
        "jobs-api-error",
        "not-json",
        "odd-answer",
    ],
)
def test_no_fresh_smoke_pass_of_the_third_site_keeps_today_s_pool(
    tmp_path: Path, smoke: dict[str, str], passes: dict[int, str], reason: str
) -> None:
    second, third, notices, _ = _pick(tmp_path, smoke=smoke, passes=passes)
    assert third == ""
    assert reason in notices[1]
    # The second site does not depend on the third.
    assert second == "on"


@pytest.mark.parametrize(("waiting", "expected"), [(3, "on"), (4, "")])
def test_third_site_takes_shard_4_only_with_a_free_runner_for_it(
    tmp_path: Path, waiting: int, expected: str
) -> None:
    second, third, notices, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7), _SMOKE3: _open_runs(8)},
        site_jobs={"7": _waiting(site3=waiting - 1, started=2), "8": _waiting(site3=1)},
    )
    assert third == expected
    assert second == "on"
    # 2 running jobs, the waiting jobs and shard 4 of this run, on 6 runners.
    if expected:
        assert "and 3 jobs wait there, 2 jobs run there, and the site has 6 runners" in notices[1]
    else:
        assert (
            "today's pool: the third runner site has no free runner for this run: 4 jobs wait"
            " there, 2 jobs run there, and the site has 6 runners"
        ) in notices[1]


def test_jobs_at_the_second_site_do_not_count_for_the_third(tmp_path: Path) -> None:
    second, third, notices, _ = _pick(
        tmp_path, site_runs={"ci.yml": _open_runs(7)}, site_jobs={"7": _waiting(site2=8)}
    )
    assert (second, third) == ("", "on")
    assert "and 0 jobs wait there" in notices[1]


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [((8, 0), ("", "on")), ((0, 6), ("on", ""))],
    ids=["second-full", "third-full"],
)
def test_one_full_site_does_not_stop_the_other(
    tmp_path: Path, jobs: tuple[int, int], expected: tuple[str, str]
) -> None:
    second, third, _, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7, 8)},
        site_jobs={"7": _waiting(*jobs), "8": _waiting()},
    )
    assert (second, third) == expected
    # The free site still needs every list: both runs are read.
    assert _job_reads(calls) == [7, 8]


def test_a_failed_read_of_the_third_smoke_runs_does_not_stop_the_second_site(
    tmp_path: Path,
) -> None:
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7), _SMOKE3: "FAIL"},
        site_jobs={"7": _waiting(1, 1)},
    )
    assert (second, third) == ("on", "")
    assert "could not count the jobs that wait for the third runner site" in notices[1]
    assert _job_reads(calls) == [7]


def test_each_open_run_is_read_once_for_both_sites(tmp_path: Path) -> None:
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7, 8), _SMOKE2: _open_runs(9), _SMOKE3: _open_runs(10)},
        site_jobs={
            "7": _waiting(1, 1),
            "8": _waiting(1, 1),
            "9": _waiting(1),
            "10": _waiting(0, 1),
        },
    )
    assert (second, third) == ("on", "on")
    assert _job_reads(calls) == [7, 8, 9, 10]
    assert "and 3 jobs wait there" in notices[0]
    assert "and 3 jobs wait there" in notices[1]
    run_lists = [
        call.split("/actions/workflows/")[1].split("/")[0] for call in calls if "created=" in call
    ]
    assert run_lists == ["ci.yml", _SMOKE2, _SMOKE3]
    # 2 smoke passes, 2 job lists of them, 3 run lists and 4 job lists.
    assert len(calls) == 11


def _dated(runs: dict[int, int]) -> str:
    """Open pull request runs of ci.yml: run id -> minutes since it was created."""
    return json.dumps(
        {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": "queued",
                    "event": "pull_request",
                    "created_at": _iso(minutes * 60),
                }
                for run_id, minutes in runs.items()
            ]
        }
    )


def test_one_pick_reads_at_most_sixteen_times(tmp_path: Path) -> None:
    """13 reads for the second site, and 3 more for the third.

    The third site adds its list of smoke passes, the jobs of its newest
    pass and one page of its smoke runs. The open smoke runs are older than
    the 8 newest pull request runs, so both sites need the same 8 job lists,
    and each is read once.
    """
    first = json.dumps(
        {"workflow_runs": [{"id": i, "status": "completed"} for i in range(100, 200)]}
    )
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={
            "ci.yml.p1": first,
            "ci.yml.p2": _dated({run_id: run_id - 10 for run_id in range(11, 27)}),
            _SMOKE2: json.dumps(
                {"workflow_runs": [{"id": 9, "status": "queued", "created_at": _iso(30 * 60)}]}
            ),
            _SMOKE3: json.dumps(
                {"workflow_runs": [{"id": 10, "status": "queued", "created_at": _iso(40 * 60)}]}
            ),
        },
    )
    assert (second, third) == ("on", "on")
    assert len(calls) == 16
    assert _job_reads(calls) == list(range(11, 19))
    assert "17 runs that can use the site are open" in notices[0]
    assert "17 runs that can use the site are open" in notices[1]


# --- Points A-D: how the open runs are counted ---------------------------------


def test_a_run_on_two_pages_is_read_and_counted_once(tmp_path: Path) -> None:
    """The run list changed between the two page reads: run 7 shows twice."""
    page_1 = json.loads(_open_runs(7))
    page_1["workflow_runs"] += [{"id": i, "status": "completed"} for i in range(100, 199)]
    second, _, notices, calls = _pick(
        tmp_path,
        MEHO_CI_THIRD_SITE=None,
        site_runs={"ci.yml.p1": json.dumps(page_1), "ci.yml.p2": _open_runs(7)},
        site_jobs={"7": _waiting(site2=2)},
    )
    assert _job_reads(calls) == [7]
    assert second == "on"
    assert (
        "and 2 jobs wait there, 0 jobs run there, and the site has 9 runners;"
        " 1 runs that can use the site are open"
    ) in notices[0]


@pytest.mark.parametrize("run_id", ["", None, "7", 0, -3, 7.5], ids=lambda v: repr(v))
def test_an_open_run_without_a_number_id_is_a_doubt(tmp_path: Path, run_id: object) -> None:
    runs = json.loads(_open_runs(8))
    run: dict[str, Any] = {"status": "queued", "event": "pull_request"}
    if run_id is not None:
        run["id"] = run_id
    runs["workflow_runs"].append(run)
    second, third, notices, calls = _pick(
        tmp_path, site_runs={"ci.yml": json.dumps(runs)}, site_jobs={"8": _waiting()}
    )
    assert (second, third) == ("", "")
    assert "could not count the jobs that wait for the second runner site" in notices[0]
    assert "could not count the jobs that wait for the third runner site" in notices[1]
    assert _job_reads(calls) == []


def test_a_count_that_stops_early_says_how_many_runs_were_read(tmp_path: Path) -> None:
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7, 8)},
        site_jobs={"7": _waiting(site2=8), "8": _waiting(site3=1)},
    )
    assert (second, third) == ("", "on")
    assert "has no free runner for this run: 8 jobs wait there" in notices[0]
    assert "the count stopped early: read 1 of 2 open runs" in notices[0]
    assert "the jobs of the newest 2 were read" in notices[1]
    # The third site still needed run 8.
    assert _job_reads(calls) == [7, 8]


def test_the_count_stops_when_both_sites_are_full(tmp_path: Path) -> None:
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7, 8, 9)},
        site_jobs={"7": _waiting(8, 6)},
    )
    assert (second, third) == ("", "")
    assert _job_reads(calls) == [7]
    for notice in notices:
        assert "read 1 of 3 open runs" in notice


def _many_jobs(waiting_site2: int = 0) -> str:
    started = [{"name": "Python lint", "status": "completed", "labels": [_HEAVY]}] * 100
    waiting = [{"name": "Python unit shard 5/6", "status": "queued", "labels": [_SITE2]}]
    return json.dumps({"jobs": started + waiting * waiting_site2})


def test_a_job_list_of_100_jobs_is_read_on_a_second_page(tmp_path: Path) -> None:
    full = json.loads(_many_jobs())
    second, _, notices, calls = _pick(
        tmp_path,
        MEHO_CI_THIRD_SITE=None,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7.p1": json.dumps(full), "7.p2": _waiting(site2=2)},
    )
    assert second == "on"
    assert "and 2 jobs wait there" in notices[0]
    reads = [call for call in calls if "/runs/7/jobs" in call]
    assert [call.rsplit("&page=", 1)[1] for call in reads] == ["1", "2"]


def test_long_job_lists_that_need_more_reads_than_allowed_are_a_doubt(tmp_path: Path) -> None:
    """Five runs with full job lists would need 10 pages, and 8 are allowed."""
    run_ids = list(range(11, 16))
    full = json.dumps({"jobs": json.loads(_many_jobs())["jobs"]})
    jobs = {f"{run_id}.p{page}": full for run_id in run_ids for page in (1, 2)}
    jobs.update({f"{run_id}.p2": _waiting() for run_id in run_ids})
    second, third, notices, calls = _pick(
        tmp_path, site_runs={"ci.yml": _open_runs(*run_ids)}, site_jobs=jobs
    )
    assert (second, third) == ("", "")
    for notice in notices:
        assert "(the reads of one pick ran out before every list was read)" in notice
    assert len(_job_reads(calls)) == 8


def _eight_runs_two_old_ones_wait_for_the_second_site() -> tuple[str, dict[str, str]]:
    """8 open pull request runs; 4 jobs wait for the second site in each of the 2 oldest."""
    runs = _dated({run_id: 60 - run_id for run_id in range(11, 19)})
    jobs = {"11": _waiting(site2=4), "12": _waiting(site2=4)}
    return runs, jobs


@pytest.mark.parametrize(
    ("smoke3_open", "third_switch"),
    [(True, "on"), (False, "on"), (True, None)],
    ids=["third-site-smoke-run-open", "no-smoke-run", "third-switch-off"],
)
def test_a_smoke_run_of_one_site_does_not_push_a_run_out_of_the_other_sites_count(
    tmp_path: Path, smoke3_open: bool, third_switch: str | None
) -> None:
    runs, jobs = _eight_runs_two_old_ones_wait_for_the_second_site()
    site_runs = {"ci.yml": runs}
    if smoke3_open:
        site_runs[_SMOKE3] = json.dumps(
            {"workflow_runs": [{"id": 30, "status": "queued", "created_at": _iso(60)}]}
        )
    second, _, notices, calls = _pick(
        tmp_path, MEHO_CI_THIRD_SITE=third_switch, site_runs=site_runs, site_jobs=jobs
    )
    assert second == ""
    assert "has no free runner" in notices[0] or "could not count" in notices[0]
    assert len(_job_reads(calls)) <= 8


@pytest.mark.parametrize(
    ("smoke", "expected", "doubt"),
    [(_SMOKE3, ("on", ""), 1), (_SMOKE2, ("", "on"), 0)],
    ids=["third-site-smoke-jobs-fail", "second-site-smoke-jobs-fail"],
)
def test_a_failed_read_of_one_sites_smoke_jobs_does_not_stop_the_other_site(
    tmp_path: Path, smoke: str, expected: tuple[str, str], doubt: int
) -> None:
    second, third, notices, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7, 8), smoke: _open_runs(9)},
        site_jobs={"7": _waiting(), "8": _waiting(), "9": "FAIL"},
    )
    assert (second, third) == expected
    assert "could not count the jobs that wait" in notices[doubt]
    assert "and 0 jobs wait there" in notices[1 - doubt]


@pytest.mark.parametrize(
    ("site", "shard"),
    [("third", "Python unit shard 4/6"), ("second", "Python unit shard 5/6")],
)
@pytest.mark.parametrize("labels", [{}, {"labels": [None]}], ids=["no-list", "entry-not-text"])
def test_a_waiting_job_without_labels_is_a_doubt(
    tmp_path: Path, site: str, shard: str, labels: dict[str, list[None]]
) -> None:
    switches = {"MEHO_CI_SECOND_SITE": None} if site == "third" else {"MEHO_CI_THIRD_SITE": None}
    jobs = json.dumps({"jobs": [{"name": shard, "status": "queued", **labels}] * 4})
    second, third, notices, _ = _pick(
        tmp_path, site_runs={"ci.yml": _open_runs(7)}, site_jobs={"7": jobs}, **switches
    )
    assert (second, third) == ("", "")
    notice = notices[1] if site == "third" else notices[0]
    assert f"could not count the jobs that wait for the {site} runner site" in notice


# --- Where each shard runs --------------------------------------------------------


_POOL = dict.fromkeys(range(1, 7), _HEAVY)


def _expected(hosted: bool, second: bool, third: bool) -> dict[int, str]:
    """The table of the Task: which runner each shard gets."""
    placed = dict(_POOL)
    if hosted:
        placed.update({1: _HOSTED, 2: _HOSTED, 3: _HOSTED})
    if second:
        placed.update({5: _SITE2, 6: _SITE2})
        if hosted:
            placed[1] = _HEAVY
    if third:
        placed[4] = _SITE3
    return placed


_STATES = [
    (hosted, second, third)
    for hosted in (False, True)
    for second in (False, True)
    for third in (False, True)
]


def _state_context(hosted: bool, second: bool, third: bool, attempt: str = "1") -> dict[str, Any]:
    return _context(
        attempt=attempt,
        pr_hosted="on" if hosted else "",
        second_site="on" if second else "",
        third_site="on" if third else "",
    )


@pytest.mark.parametrize(
    "state", _STATES, ids=lambda s: "-".join(("on" if v else "off") for v in s)
)
def test_every_shard_runs_once_in_every_switch_state(state: tuple[bool, bool, bool]) -> None:
    context = _state_context(*state)
    placement = _placement(context)
    assert placement == _expected(*state)
    pool_shards = _shard_matrix(_SHARD_JOB, context)
    assert pool_shards, "python-unit-shard must keep a shard: only it checks the spec shelf"
    assert all(placement[shard] == _HEAVY for shard in pool_shards)


def test_the_pool_matrix_of_the_task_table() -> None:
    rows = {
        (False, False, True): [1, 2, 3, 5, 6],
        (False, True, True): [1, 2, 3],
        (True, False, True): [5, 6],
        (True, True, True): [1],
    }
    for state, shards in rows.items():
        assert _shard_matrix(_SHARD_JOB, _state_context(*state)) == shards
    # Without the extra shards, the hosted and site matrices are as before.
    assert _shard_matrix(_HOSTED_JOB, _state_context(True, True, True)) == [2, 3]
    assert _shard_matrix(_HOSTED_JOB, _state_context(True, False, True)) == [1, 2, 3]
    assert _shard_matrix(_SECOND_JOB, _state_context(True, True, True)) == [5, 6]
    assert _shard_matrix(_JOB, _state_context(True, True, True)) == [4]


@pytest.mark.parametrize("outputs", [{"single_connector": "vault"}, {"test_map": "true"}])
def test_one_leg_runs_stay_as_today(outputs: dict[str, str]) -> None:
    assert _shard_matrix(_SHARD_JOB, _context(third_site="on", **outputs)) == [1]


def test_a_re_run_puts_shard_4_on_today_s_pool() -> None:
    # "Re-run failed jobs" keeps the old `changes` output.
    placement = _placement(_state_context(False, False, True, attempt="2"))
    assert placement == _POOL


# --- The job shape ----------------------------------------------------------------


def test_job_runs_only_for_a_pull_request_from_this_repository() -> None:
    job = _ci_jobs()[_JOB]
    assert " ".join(job["if"].split()) == (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "needs.changes.outputs.third_site == 'on'"
    )
    assert job["needs"] == "changes"
    assert job["name"] == "Python unit shard ${{ matrix.shard }}/6"


@pytest.mark.parametrize(("attempt", "label"), [("1", _SITE3), ("2", _HEAVY), ("3", _HEAVY)])
def test_job_uses_the_site_only_on_the_first_attempt(attempt: str, label: str) -> None:
    assert _expression(_ci_jobs()[_JOB]["runs-on"], {"github.run_attempt": attempt}) == label


def test_job_has_the_safety_shape_of_the_second_site_job() -> None:
    jobs = _ci_jobs()
    job = jobs[_JOB]
    _assert_no_secret_environment_or_id_token(_without_comments(_job_text(_JOB)))
    _assert_no_secret_environment_or_id_token(yaml.safe_dump(job))
    _assert_ci_outside_jobs_names_no_secret(_CI.read_text())
    assert job["permissions"] == {"contents": "read"}
    assert job["cache-mode"] == "read"
    assert set(job["env"]) == {"MEHO_CONSUMER_DOCS_ROOT", "MEHO_CI_SITE_TIME_FACTOR"}
    assert (
        job["env"]["MEHO_CI_SITE_TIME_FACTOR"]
        == jobs[_SECOND_JOB]["env"]["MEHO_CI_SITE_TIME_FACTOR"]
    )
    assert job["timeout-minutes"] == jobs[_SECOND_JOB]["timeout-minutes"]
    assert job["strategy"]["fail-fast"] is False
    assert "HF_TOKEN" not in yaml.safe_dump(job)


def test_steps_are_the_second_site_steps_as_aliases() -> None:
    jobs = _ci_jobs()
    steps = jobs[_JOB]["steps"]
    assert steps[0]["name"] == _SITE_CHECK
    assert steps[1:] == jobs[_SECOND_JOB]["steps"][1:]
    lines = _without_comments(_job_text(_JOB)).splitlines()
    step_lines = [line for line in lines if line.startswith("      - ")]
    assert step_lines[0] == f"      - name: {_SITE_CHECK}"
    assert all(re.fullmatch(r"      - \*[a-z0-9-]+", line) for line in step_lines[1:]), step_lines
    assert len(step_lines) == len(steps)


@pytest.mark.parametrize(
    ("site", "passes"),
    [("site3", True), ("site2", False), ("", False), ("SITE3", False), ("site3 ", False)],
)
def test_site_check_fails_off_the_third_site(tmp_path: Path, site: str, passes: bool) -> None:
    step = _ci_jobs()[_JOB]["steps"][0]
    assert step["if"] == "github.run_attempt == '1'"
    result = _bash_step(step["run"], tmp_path, {"MEHO_CI_SITE": site})
    assert (result.returncode == 0) is passes, result.stdout


def test_only_two_places_name_the_third_site_label() -> None:
    found = {
        path.name: path.read_text().count(_SITE3)
        for path in sorted(_WORKFLOWS.glob("*.y*ml"))
        if _SITE3 in path.read_text()
    }
    assert set(found) == {"ci.yml", _SMOKE3}, found
    assert _job_text(_JOB).count(_SITE3) == found["ci.yml"], (
        "in ci.yml only the job python-unit-shard-third-site may name the label"
    )
    assert _workflow(_SMOKE3)["jobs"]["smoke"]["runs-on"] == _SITE3


def test_coverage_job_downloads_no_artifact_of_the_third_site() -> None:
    jobs = _ci_jobs()
    downloads = _artifact_steps(jobs["python-coverage-combine"], "download")
    assert downloads
    for step in downloads:
        assert _JOB not in _uploaders(jobs, step["with"]["name"])


def test_pick_step_passes_the_third_switch_and_writes_its_output() -> None:
    changes = _ci_jobs()["changes"]
    (step,) = [s for s in changes["steps"] if s.get("id") == "second-site"]
    assert step["env"]["MEHO_CI_THIRD_SITE"] == "${{ vars.MEHO_CI_THIRD_SITE }}"
    assert changes["outputs"]["third_site"] == "${{ steps.second-site.outputs.third_site }}"


def test_only_the_watchdog_may_cancel_a_run() -> None:
    writers = sorted(
        name
        for name, job in _ci_jobs().items()
        if (job.get("permissions") or {}).get("actions") == "write"
    )
    assert writers == ["second-site-watchdog"]


# --- The required check -------------------------------------------------------------


def _fan_in(tmp_path: Path, *, third_site: str, shards: str, site3: str) -> bool:
    script = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["run"]
    values = {
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CHANGES_DOCS_ONLY": "false",
        "CHANGES_BACKEND_PYTHON": "true",
        "CHANGES_SINGLE_CONNECTOR": "",
        "LINT_RESULT": "success",
        "SHARDS_RESULT": shards,
        "CHANGES_SECOND_SITE": "",
        "SECOND_SITE_RESULT": "skipped",
        "CHANGES_THIRD_SITE": third_site,
        "THIRD_SITE_RESULT": site3,
        "CHANGES_PR_HOSTED": "",
        "HOSTED_RESULT": "skipped",
        "OUTSIDE_RESULT": "skipped",
        "LIGHT_RESULT": "success",
        "INTEGRATION_PR_RESULT": "skipped",
    }
    return _bash_step(script, tmp_path, values).returncode == 0


@pytest.mark.parametrize(
    ("third_site", "shards", "site3", "passes"),
    [
        ("on", "success", "success", True),
        ("on", "success", "failure", False),
        ("on", "success", "cancelled", False),
        ("on", "success", "skipped", False),
        ("on", "failure", "success", False),
        ("", "success", "skipped", True),
        ("", "success", "success", False),
        ("", "success", "failure", False),
        ("", "success", "", False),
    ],
)
def test_required_check_needs_the_third_site_job_when_it_was_picked(
    tmp_path: Path, third_site: str, shards: str, site3: str, passes: bool
) -> None:
    assert _fan_in(tmp_path, third_site=third_site, shards=shards, site3=site3) is passes


def test_required_check_waits_for_the_third_site_job() -> None:
    lane = _ci_jobs()["python-unit-lane"]
    assert lane["name"] == "Python (ruff + mypy + pytest)"
    assert _JOB in lane["needs"]
    env = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["env"]
    assert env["CHANGES_THIRD_SITE"] == "${{ needs.changes.outputs.third_site }}"
    assert env["THIRD_SITE_RESULT"] == f"${{{{ needs.{_JOB}.result }}}}"


# --- The watchdog -----------------------------------------------------------------


def _watchdog_sites(second: bool, third: bool) -> list[str] | None:
    job = _ci_jobs()["second-site-watchdog"]
    context = _state_context(False, second, third)
    context["github.repository"] = _REPO
    if not _expression("${{ " + job["if"] + " }}", context):
        return None
    text = str(job["strategy"]["matrix"]["site"])
    inner = re.fullmatch(r"\$\{\{ fromJSON\((?P<body>.*)\) \}\}", text)
    assert inner is not None, text
    return cast("list[str]", json.loads(_expression("${{ " + inner.group("body") + " }}", context)))


def test_watchdog_runs_once_per_picked_site() -> None:
    assert _watchdog_sites(False, False) is None
    assert _watchdog_sites(True, False) == ["site2"]
    assert _watchdog_sites(False, True) == ["site3"]
    assert _watchdog_sites(True, True) == ["site2", "site3"]
    assert _ci_jobs()["second-site-watchdog"]["strategy"]["fail-fast"] is False


@pytest.mark.parametrize("more", ["", "on"], ids=["first-shard", "with-extra-shard"])
def test_watchdog_watches_the_shards_of_the_third_site_job(more: str) -> None:
    context = _context(third_site="on", third_site_more=more)
    shards = _shard_matrix(_JOB, context)
    first = _shard_matrix(_JOB, _context(third_site="on"))
    assert _script_value("site3_shards") == f"({' '.join(str(shard) for shard in first)})"
    pattern = _watchdog_shard_names("site3", more)
    for shard in range(1, 7):
        assert bool(re.search(pattern, f"Python unit shard {shard}/6")) == (shard in shards)


def test_watchdog_knows_the_third_site_label_and_its_workflows() -> None:
    assert _script_value("site3_label") == f'"{_SITE3}"'
    users = sorted(path.name for path in _WORKFLOWS.glob("*.y*ml") if _SITE3 in path.read_text())
    assert _script_value("site3_workflows") == f"({' '.join(users)})"


def _shard_answer(**statuses: str) -> str:
    """This run's jobs: shard N has status ``statuses['sN']``."""
    jobs = [{"name": "Detect migration + docs-only changes", "status": "completed"}]
    jobs += [
        {"name": f"Python unit shard {key[1:]}/6", "status": status}
        for key, status in statuses.items()
    ]
    return json.dumps({"jobs": jobs})


def test_watchdog_with_site3_watches_only_shard_4(tmp_path: Path) -> None:
    answer = _shard_answer(s1="queued", s4="in_progress", s5="queued", s6="queued")
    result, calls = _watch(tmp_path, [answer], site="site3")
    assert result.returncode == 0, result.stdout
    assert "Every unit shard on the third site has a runner" in result.stdout
    assert _cancels(calls) == []


_POLLS = 30
_SHARD_4_WAITS = _shard_answer(s4="queued", s5="in_progress", s6="in_progress")


def test_watchdog_with_site3_stops_a_run_when_the_site_started_no_job(tmp_path: Path) -> None:
    # The second site started a job a minute ago: that does not count.
    runs = {
        "ci.yml": json.dumps(
            {"workflow_runs": [{"id": 7, "status": "in_progress", "updated_at": _iso(60)}]}
        )
    }
    result, calls = _watch(
        tmp_path,
        [_SHARD_4_WAITS],
        runs=runs,
        jobs={7: _site_jobs(1, label=_SITE2)},
        site="site3",
    )
    assert result.returncode == 0, result.stdout
    assert len(_cancels(calls)) == 1
    assert "waited 30 minutes for a runner of the third site" in result.stdout
    assert "the site started no job in that time" in result.stdout
    assert "::error title=Third runner site::" in result.stdout
    assert "MEHO_CI_THIRD_SITE to off" in result.stdout
    workflows = {
        call.split("/actions/workflows/")[1].split("/")[0]
        for call in _site_reads(calls)
        if "/actions/workflows/" in call
    }
    assert workflows == {"ci.yml", _SMOKE3}


def test_watchdog_with_site3_keeps_waiting_when_the_site_started_a_job(tmp_path: Path) -> None:
    runs = {
        "ci.yml": json.dumps(
            {"workflow_runs": [{"id": 7, "status": "in_progress", "updated_at": _iso(60)}]}
        )
    }
    started = _shard_answer(s4="in_progress")
    result, calls = _watch(
        tmp_path,
        [_SHARD_4_WAITS] * (_POLLS + 1) + [started],
        runs=runs,
        jobs={7: _site_jobs(1, label=_SITE3)},
        site="site3",
    )
    assert result.returncode == 0, result.stdout
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


@pytest.mark.parametrize("site", ["site4", "SITE3", "site"])
def test_watchdog_with_an_unknown_site_stops_the_run_after_the_limit(
    tmp_path: Path, site: str
) -> None:
    result, calls = _watch(tmp_path, [_SHARD_4_WAITS], site=site)
    assert result.returncode == 0, result.stdout
    assert "is not a runner site this watchdog knows" in result.stdout
    assert len(_cancels(calls)) == 1
    assert "Cancel request accepted." in result.stdout
    # It never reads a job list it cannot judge.
    assert not any("/actions/" in call for call in calls)


def test_watchdog_busy_wait_matches_the_time_limit_of_the_third_site_job() -> None:
    jobs = _ci_jobs()
    assert int(_script_value("busy_minutes")) == jobs[_SHARD_JOB]["timeout-minutes"]


# --- The smoke check of the third site --------------------------------------------


def test_smoke_workflow_is_a_copy_for_the_third_site() -> None:
    second = _workflow(_SMOKE2)
    third = _workflow(_SMOKE3)
    assert third["name"] == "Third runner site smoke"
    assert set(third[True]) == {"workflow_dispatch", "schedule"}
    assert third[True]["schedule"] == [{"cron": "22,52 * * * *"}]
    assert third[True]["schedule"] != second[True]["schedule"]
    assert third["concurrency"] == {"group": "third-site-smoke", "cancel-in-progress": True}
    assert third["permissions"] == {"contents": "read"}
    switch = third["jobs"]["switch"]
    assert switch["name"] == "Check the switch of the third runner site"
    assert switch["if"] == "github.event_name != 'schedule' || vars.MEHO_CI_THIRD_SITE == 'on'"
    assert switch["runs-on"] == "ubuntu-latest"
    smoke = third["jobs"]["smoke"]
    assert smoke["name"] == _SMOKE3_JOB
    assert smoke["needs"] == "switch"
    assert smoke["if"] == "needs.switch.outputs.run == 'true'"
    assert smoke["cache-mode"] == "none"
    assert "env" not in smoke
    assert all("env" not in step for step in smoke["steps"])
    # The same check as the second site, told to expect site3.
    args = smoke["steps"][-1]["run"].split()
    second_args = second["jobs"]["smoke"]["steps"][-1]["run"].split()
    assert args == [*second_args[:2], "--site", "site3", *second_args[2:]]
    assert f'site3_smoke_job="{_SMOKE3_JOB}"' in _PICK.read_text()
    _assert_no_secret_environment_or_id_token(_without_comments((_WORKFLOWS / _SMOKE3).read_text()))


@pytest.mark.parametrize(
    ("event", "value", "runs"),
    [
        ("schedule", "on", True),
        ("schedule", "ON", False),
        ("schedule", None, False),
        ("workflow_dispatch", None, True),
    ],
)
def test_smoke_schedule_needs_the_exact_value_on(
    tmp_path: Path, event: str, value: str | None, runs: bool
) -> None:
    switch = _workflow(_SMOKE3)["jobs"]["switch"]
    if event == "schedule" and (value or "").lower() != "on":
        assert not runs
        return
    (step,) = switch["steps"]
    output = tmp_path / "output.txt"
    output.touch()
    env = {"EVENT_NAME": event, "MEHO_CI_THIRD_SITE": value or "", "GITHUB_OUTPUT": str(output)}
    result = _bash_step(step["run"], tmp_path, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (output.read_text().strip() == "run=true") is runs


@pytest.mark.parametrize(
    ("flag", "site", "passes"),
    [
        ("site3", "site3", True),
        ("site3", "site2", False),
        ("site3", "", False),
        ("site2", "site2", True),
        (None, "site2", True),
        (None, "site3", False),
        ("site4", "site4", False),
        ("", "", False),
    ],
)
def test_smoke_script_checks_the_given_site(
    tmp_path: Path, flag: str | None, site: str, passes: bool
) -> None:
    result, _ = _smoke(
        tmp_path, "secret.example", "https://reach.example", site=site, site_flag=flag
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    if flag == "site3" and passes:
        assert "Third runner site smoke passed" in result.stdout
    if flag == "site3" and not passes:
        assert "did not reach the third site" in result.stdout


# --- A change of only a site script runs these tests -------------------------------


def test_a_change_of_only_the_pick_script_runs_these_tests(tmp_path: Path) -> None:
    outputs = _detect(tmp_path, "pull_request", ["scripts/ci/pick_second_site.sh"])
    assert outputs["backend_python"] == "false"
    this_file = "tests/test_ci_third_runner_site.py"
    assert this_file in outside.OUTSIDE_BACKEND_TESTS
    assert this_file in outside.scan()
