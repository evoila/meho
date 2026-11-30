# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for unit shards of a merge-queue run on the other runner sites.

A merge-queue run can send unit shards to the second and the third runner
site, each behind its own switch for the merge queue (off by default). The
same pick script decides, by the same rules as for a pull request. A site
gets at most ``QUEUE_SITE_SHARDS`` shards (1 today: shard 6 on the second
site, shard 4 on the third site). The promises these tests check:

* with both switches off, a merge-queue run is as before: all six shards on
  the merge-queue pool;
* for every state of the switches and of the pick, each shard runs once,
  and shard 1 always stays on the merge-queue pool;
* a doubt in the pick keeps every shard on the merge-queue pool;
* the required check is red for every wrong result of a site job;
* the watchdog watches the one shard of the site, and its stop line names
  the site and the switch for the merge queue.
"""

from __future__ import annotations

import itertools
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.test_ci_pr_hosted_unit_shards import _context, _placement, _runs
from tests.test_ci_second_runner_site import (
    _bash_step,
    _cancels,
    _ci_jobs,
    _expression,
    _smoke_run,
    _step,
    _watch,
)
from tests.test_ci_second_runner_site import _shards as _shard_answer
from tests.test_ci_third_runner_site import _SMOKE2, _SMOKE3, _open_runs, _pick, _waiting

# backend/tests/<this> -> parents[2] == repo root
_DOCS = Path(__file__).resolve().parents[2] / "docs" / "codebase" / "devops.md"
_QUEUE = "meho-runners-ci-heavy-queue"
_SITE2 = "meho-runners-ci-heavy-site2"
_SITE3 = "meho-runners-ci-heavy-site3"
_SITE_JOBS = ("python-unit-shard-second-site", "python-unit-shard-third-site")
_QUEUE_ON = {"MEHO_CI_QUEUE_SECOND_SITE": "on", "MEHO_CI_QUEUE_THIRD_SITE": "on"}

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)


# --- Where each shard runs -----------------------------------------------------------

# (second site, third site) -> (merge-queue pool, second site, third site).
# "one" means: the second site runs one shard only. "more" means: the site
# also runs its extra shard.
_TABLE: dict[tuple[str, str], tuple[list[int], list[int], list[int]]] = {
    ("off", "off"): ([1, 2, 3, 4, 5, 6], [], []),
    ("off", "on"): ([1, 2, 3, 5, 6], [], [4]),
    ("off", "more"): ([1, 3, 5, 6], [], [2, 4]),
    ("one", "off"): ([1, 2, 3, 4, 5], [6], []),
    ("one", "on"): ([1, 2, 3, 5], [6], [4]),
    ("one", "more"): ([1, 3, 5], [6], [2, 4]),
    ("on", "off"): ([1, 2, 3, 4], [5, 6], []),
    ("on", "on"): ([1, 2, 3], [5, 6], [4]),
    ("on", "more"): ([1, 3], [5, 6], [2, 4]),
    ("more", "off"): ([1, 2, 4], [3, 5, 6], []),
    ("more", "on"): ([1, 2], [3, 5, 6], [4]),
    ("more", "more"): ([1], [3, 5, 6], [2, 4]),
}


def _queue_context(second: str, third: str, attempt: str = "1") -> dict[str, Any]:
    return _context(
        event="merge_group",
        head="",
        attempt=attempt,
        second_site="on" if second != "off" else "",
        second_site_more="on" if second == "more" else "",
        second_site_one="on" if second == "one" else "",
        third_site="on" if third != "off" else "",
        third_site_more="on" if third == "more" else "",
    )


@pytest.mark.parametrize("state", list(_TABLE), ids="-".join)
def test_each_shard_of_a_merge_queue_run_runs_once_where_the_table_says(
    state: tuple[str, str],
) -> None:
    queue, second, third = _TABLE[state]
    expected = {
        **dict.fromkeys(queue, _QUEUE),
        **dict.fromkeys(second, _SITE2),
        **dict.fromkeys(third, _SITE3),
    }
    assert sorted(expected) == [1, 2, 3, 4, 5, 6], "the table itself must place each shard once"
    assert expected[1] == _QUEUE
    assert _placement(_queue_context(*state)) == expected


@pytest.mark.parametrize("state", list(_TABLE), ids="-".join)
def test_a_re_run_of_a_merge_queue_run_uses_the_merge_queue_pool(state: tuple[str, str]) -> None:
    placement = _placement(_queue_context(*state, attempt="2"))
    assert placement == dict.fromkeys(range(1, 7), _QUEUE)


def _cell(text: str) -> list[int]:
    return [] if text == "-" else [int(part) for part in text.split(", ")]


def test_the_docs_show_the_same_merge_queue_table() -> None:
    text = _DOCS.read_text()
    start = text.index("**Which shard of a merge-queue run runs where**")
    words = {"off": "off", "on": "on", "one shard": "one", "on + extra": "more"}
    rows: dict[tuple[str, ...], tuple[list[int], ...]] = {}
    for line in text[start:].splitlines()[5:]:
        if not line.startswith("| "):
            break
        state, *cells = [cell.strip() for cell in line.strip("|").split("|")]
        key = tuple(words[word.strip()] for word in state.split(" / "))
        rows[key] = tuple(_cell(cell) for cell in cells)
    assert rows == _TABLE


# --- The outputs of the `changes` job ---------------------------------------------


def _job_outputs(event: str, step: dict[str, str]) -> dict[str, str]:
    outputs = _ci_jobs()["changes"]["outputs"]
    context = {"github.event_name": event}
    context.update({f"pick.{key}": value for key, value in step.items()})
    result: dict[str, str] = {}
    for name in ("second_site", "third_site", "second_site_more", "third_site_more"):
        result[name] = _expression(
            outputs[name].replace("steps.second-site.outputs.", "pick."), context
        )
    result["second_site_one"] = _expression(
        outputs["second_site_one"].replace("steps.second-site.outputs.", "pick."), context
    )
    return {key: value or "" for key, value in result.items()}


@pytest.mark.parametrize(
    ("event", "site", "more", "one", "expected"),
    [
        ("merge_group", "on", "", "on", "on"),
        ("merge_group", "", "", "on", ""),
        ("merge_group", "on", "on", "on", ""),
        ("merge_group", "ON", "", "on", ""),
        ("merge_group", "on", "", "ON", ""),
        ("pull_request", "on", "", "on", ""),
    ],
)
def test_one_shard_is_on_only_in_the_merge_queue_together_with_its_site(
    event: str, site: str, more: str, one: str, expected: str
) -> None:
    step = {"second_site": site, "second_site_more": more, "second_site_one": one}
    step |= {"third_site": "", "third_site_more": ""}
    assert _job_outputs(event, step)["second_site_one"] == expected


# --- The pick on a merge-queue run ------------------------------------------------


def _pick_outputs(tmp_path: Path) -> dict[str, str]:
    lines = (tmp_path / "output.txt").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


def _pick_placement(tmp_path: Path) -> dict[int, str]:
    """Where each shard runs after the pick wrote its outputs."""
    outputs = _job_outputs("merge_group", _pick_outputs(tmp_path))
    return _placement(_context(event="merge_group", head="", **outputs))


def test_both_switches_off_keep_a_merge_queue_run_as_before(tmp_path: Path) -> None:
    # The site's own switch alone does not send shards of a merge-queue run.
    second, third, notices, calls = _pick(tmp_path, EVENT_NAME="merge_group", HEAD_REPO="")
    assert (second, third) == ("", "")
    assert set(_pick_outputs(tmp_path).values()) == {""}
    assert "not switched on for merge-queue runs" in notices[0]
    assert "not switched on for merge-queue runs" in notices[1]
    assert calls == []
    assert _pick_placement(tmp_path) == dict.fromkeys(range(1, 7), _QUEUE)


def test_with_both_switches_on_each_site_gets_one_shard(tmp_path: Path) -> None:
    second, third, notices, _ = _pick(
        tmp_path,
        EVENT_NAME="merge_group",
        HEAD_REPO="",
        site_runs={"ci.yml": _open_runs(7, event="merge_group")},
        **_QUEUE_ON,
    )
    assert (second, third) == ("on", "on")
    assert _pick_outputs(tmp_path) == {
        "second_site": "on",
        "second_site_more": "",
        "second_site_one": "on",
        "third_site": "on",
        "third_site_more": "",
    }
    assert "merge queue: shard(s) 6 of this run use the second runner site" in notices[0]
    assert "merge queue: shard(s) 4 of this run use the third runner site" in notices[1]
    placement = _pick_placement(tmp_path)
    assert placement == {1: _QUEUE, 2: _QUEUE, 3: _QUEUE, 4: _SITE3, 5: _QUEUE, 6: _SITE2}


@pytest.mark.parametrize(
    ("own_off", "expected"),
    [
        (
            "MEHO_CI_SECOND_SITE",
            {"second_site": "", "second_site_more": "", "second_site_one": "", "third_site": "on"},
        ),
        (
            "MEHO_CI_THIRD_SITE",
            {
                "second_site": "on",
                "second_site_more": "",
                "second_site_one": "on",
                "third_site": "",
            },
        ),
    ],
    ids=["second-site-off", "third-site-off"],
)
def test_a_site_with_its_own_switch_off_gets_no_merge_queue_shard(
    tmp_path: Path, own_off: str, expected: dict[str, str]
) -> None:
    # The site's own switch is the main switch, also for a merge-queue run.
    fresh = {
        _SMOKE2: json.dumps({"workflow_runs": [_smoke_run(300, run_id=4242)]}),
        _SMOKE3: json.dumps({"workflow_runs": [_smoke_run(300, run_id=4343)]}),
    }
    overrides: dict[str, Any] = {own_off: ""}
    _, _, notices, _ = _pick(
        tmp_path,
        EVENT_NAME="merge_group",
        HEAD_REPO="",
        smoke=fresh,
        site_runs={"ci.yml": _open_runs(7, event="merge_group")},
        **_QUEUE_ON,
        **overrides,
    )
    outputs = _pick_outputs(tmp_path)
    assert {key: outputs[key] for key in expected} == expected
    off_notice = notices[0] if own_off == "MEHO_CI_SECOND_SITE" else notices[1]
    assert "runner site is not switched on" in off_notice
    assert "merge-queue" not in off_notice


@pytest.mark.parametrize("count", ["1", "2", "3"])
@pytest.mark.parametrize(("site2", "site3"), [("on", None), (None, "on"), ("on", "on")])
@pytest.mark.parametrize("waiting", [0, 1, 2, 3, 4])
def test_every_state_of_the_pick_places_each_shard_once(
    tmp_path: Path, count: str, site2: str | None, site3: str | None, waiting: int
) -> None:
    _pick(
        tmp_path,
        EVENT_NAME="merge_group",
        HEAD_REPO="",
        QUEUE_SITE_SHARDS=count,
        MEHO_CI_QUEUE_SECOND_SITE=site2,
        MEHO_CI_QUEUE_THIRD_SITE=site3,
        site_runs={"ci.yml": _open_runs(7, event="merge_group")},
        site_jobs={"7": _waiting(site2=waiting, site3=waiting)},
    )
    placement = _pick_placement(tmp_path)
    assert sorted(placement) == [1, 2, 3, 4, 5, 6]
    assert placement[1] == _QUEUE
    for label in (_SITE2, _SITE3):
        on_site = [shard for shard, runner in placement.items() if runner == label]
        assert len(on_site) <= int(count), placement
    if waiting > 3:
        assert placement == dict.fromkeys(range(1, 7), _QUEUE)


@pytest.mark.parametrize(
    "overrides",
    [
        {"site_runs": {"ci.yml": "FAIL"}},
        {"site_runs": {"ci.yml": json.dumps({"workflow_runs": [{"id": 7, "status": "queued"}]})}},
        {"smoke": {_SMOKE2: json.dumps({"workflow_runs": [_smoke_run(46 * 60, run_id=4242)]})}},
        {"QUEUE_SITE_SHARDS": "0"},
        {"QUEUE_SITE_SHARDS": ""},
        {"QUEUE_SITE_SHARDS": "one"},
        {"QUEUE_SITE_SHARDS": None},
        {"RUN_ATTEMPT": "2"},
    ],
    ids=[
        "failed-read",
        "odd-run",
        "old-smoke",
        "zero",
        "empty",
        "not-a-number",
        "missing",
        "re-run",
    ],
)
def test_a_doubt_keeps_every_shard_on_the_merge_queue_pool(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    args: dict[str, Any] = {
        "EVENT_NAME": "merge_group",
        "HEAD_REPO": "",
        "MEHO_CI_THIRD_SITE": None,
        "MEHO_CI_QUEUE_SECOND_SITE": "on",
        "site_runs": {"ci.yml": _open_runs(7, event="merge_group")},
        **overrides,
    }
    second, _, _, _ = _pick(tmp_path, **args)
    assert second == ""
    assert set(_pick_outputs(tmp_path).values()) == {""}
    assert _pick_placement(tmp_path) == dict.fromkeys(range(1, 7), _QUEUE)


def _ci_run_list_reads(calls: list[str]) -> list[str]:
    return [call for call in calls if "/workflows/ci.yml/runs" in call]


def test_a_switch_for_the_merge_queue_adds_one_read_of_its_runs(tmp_path: Path) -> None:
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    runs = {"ci.yml": _open_runs(7)}
    *_, off = _pick(tmp_path / "off", site_runs=runs)
    *_, on = _pick(tmp_path / "on", site_runs=runs, MEHO_CI_QUEUE_SECOND_SITE="on")
    assert not any("event=merge_group" in call for call in _ci_run_list_reads(off))
    assert len(on) == len(off) + 1
    (extra,) = [call for call in on if "event=merge_group" in call]
    assert "per_page=100&event=merge_group&created=" in extra


def test_a_pull_request_pick_counts_the_waiting_jobs_of_merge_queue_runs(tmp_path: Path) -> None:
    # Run 8 is a merge-queue run whose four shards wait for the second site.
    runs = json.dumps(
        {
            "workflow_runs": [
                {"id": 7, "status": "queued", "event": "pull_request"},
                {"id": 8, "status": "queued", "event": "merge_group"},
            ]
        }
    )
    jobs = {"7": _waiting(), "8": _waiting(site2=4)}
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    second, *_ = _pick(tmp_path / "off", site_runs={"ci.yml": runs}, site_jobs=jobs)
    assert second == "on"
    second, *_ = _pick(
        tmp_path / "on", site_runs={"ci.yml": runs}, site_jobs=jobs, MEHO_CI_QUEUE_SECOND_SITE="on"
    )
    assert second == ""


# --- The required check -------------------------------------------------------------


def _fan_in(tmp_path: Path, *, second: str, third: str, site2: str, site3: str) -> bool:
    script = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["run"]
    values = {
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CHANGES_DOCS_ONLY": "false",
        "CHANGES_BACKEND_PYTHON": "true",
        "CHANGES_SINGLE_CONNECTOR": "",
        "LINT_RESULT": "success",
        "SHARDS_RESULT": "success",
        "CHANGES_SECOND_SITE": second,
        "SECOND_SITE_RESULT": site2,
        "CHANGES_THIRD_SITE": third,
        "THIRD_SITE_RESULT": site3,
        "CHANGES_SECOND_SITE_MORE": "",
        "CHANGES_THIRD_SITE_MORE": "",
        "CHANGES_SECOND_SITE_ONE": "on" if second == "on" else "",
        "CHANGES_PR_HOSTED": "",
        "HOSTED_RESULT": "skipped",
        "OUTSIDE_RESULT": "skipped",
    }
    return _bash_step(script, tmp_path, values).returncode == 0


_RESULTS = ["success", "failure", "cancelled", "skipped"]


@pytest.mark.parametrize(
    ("second", "third", "site2", "site3"),
    list(itertools.product(["on", ""], ["on", ""], _RESULTS, _RESULTS)),
)
def test_the_required_check_is_red_for_every_wrong_site_result(
    tmp_path: Path, second: str, third: str, site2: str, site3: str
) -> None:
    right2 = "success" if second == "on" else "skipped"
    right3 = "success" if third == "on" else "skipped"
    passes = _fan_in(tmp_path, second=second, third=third, site2=site2, site3=site3)
    assert passes is (site2 == right2 and site3 == right3)


def test_the_required_check_gets_the_one_shard_output() -> None:
    env = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["env"]
    assert env["CHANGES_SECOND_SITE_ONE"] == "${{ needs.changes.outputs.second_site_one }}"


# --- The jobs and the watchdog ------------------------------------------------------


@pytest.mark.parametrize("job", [*_SITE_JOBS, "second-site-watchdog"])
def test_site_jobs_and_the_watchdog_run_in_the_merge_queue_only_when_picked(job: str) -> None:
    assert _runs(job, _queue_context("one", "on"))
    assert not _runs(job, _queue_context("off", "off"))


def test_the_watchdog_watches_the_one_shard_of_the_second_site(tmp_path: Path) -> None:
    # Shard 5 waits on the merge-queue pool: the watchdog leaves it out.
    answer = _shard_answer(s5="queued", s6="in_progress")
    result, calls = _watch(tmp_path, [answer], site="site2", more="one", event="merge_group")
    assert result.returncode == 0, result.stdout
    assert "shards found" not in result.stdout
    assert "Nothing left to watch." in result.stdout
    assert _cancels(calls) == []


def test_a_merge_queue_stop_names_the_site_and_its_switch(tmp_path: Path) -> None:
    waiting = _shard_answer(s5="queued", s6="queued")
    result, calls = _watch(tmp_path, [waiting], site="site2", more="one", event="merge_group")
    assert result.returncode == 0, result.stdout
    assert len(_cancels(calls)) == 1
    errors = [line for line in result.stdout.splitlines() if line.startswith("::error")]
    assert len(errors) == 1, result.stdout
    assert errors[0].startswith("::error title=Second runner site::")
    assert "runner of the second site" in errors[0]
    assert "merge queue" in errors[0]
    assert "MEHO_CI_QUEUE_SECOND_SITE" in errors[0]
    assert "shards found: 1/1" in result.stdout


def test_the_watchdog_gets_the_one_shard_value() -> None:
    step = _ci_jobs()["second-site-watchdog"]["steps"][-1]
    context = {
        "matrix.site": "site2",
        "needs.changes.outputs.second_site_more": "",
        "needs.changes.outputs.third_site_more": "",
        "needs.changes.outputs.second_site_one": "on",
    }
    assert _expression(step["env"]["MORE"], context) == "one"


def test_the_number_of_shards_per_site_is_in_one_place() -> None:
    text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml").read_text()
    assert text.count("QUEUE_SITE_SHARDS:") == 1
    (step,) = [s for s in _ci_jobs()["changes"]["steps"] if s.get("id") == "second-site"]
    assert step["env"]["QUEUE_SITE_SHARDS"] == "1"
    assert step["env"]["MEHO_CI_QUEUE_SECOND_SITE"] == "${{ vars.MEHO_CI_QUEUE_SECOND_SITE }}"
    assert step["env"]["MEHO_CI_QUEUE_THIRD_SITE"] == "${{ vars.MEHO_CI_QUEUE_THIRD_SITE }}"
