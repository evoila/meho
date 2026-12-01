# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the extra unit shards of each runner site in CI.

A picked runner site with a short queue takes more unit shards of a pull
request: the second site shard 3 (with shards 5-6), the third site shards 2
and 3 (with shard 4). When both sites have room for shard 3, the third site
gets it. With both sites picked and the extra shards of the third site, only
shard 1 stays on our heavy pool. The promises these tests check:

* the full table: for each state of the three switches and of the two extra
  shards, where each of the six shards runs, each shard once;
* a site takes its first shards only when it has free runners for them,
  and its extra shard only when it has free runners for that too: the jobs
  that run there and wait for it count against its number of runners;
* a re-run, a site that is off and a full site keep today's split;
* the hosted job gets no shard that a site took, and is skipped when no
  shard is left for it, and the required check expects that;
* shard 3 never runs on both sites, and the third site gets it first;
* the watchdog watches the extra shards of the site;
* the reads of one pick give each site a fair share.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_ci_pr_hosted_unit_shards import (
    _SHARD_JOB,
    _context,
    _placement,
    _runs,
    _shard_matrix,
)
from tests.test_ci_second_runner_site import (
    _bash_step,
    _cancels,
    _ci_jobs,
    _expression,
    _step,
    _watch,
)
from tests.test_ci_third_runner_site import (
    _SMOKE2,
    _SMOKE3,
    _job_reads,
    _open_runs,
    _pick,
    _waiting,
)

# backend/tests/<this> -> parents[2] == repo root
_DOCS = Path(__file__).resolve().parents[2] / "docs" / "codebase" / "devops.md"
_HEAVY = "meho-runners-ci-heavy"
_HOSTED = "ubuntu-latest"
_SITE2 = "meho-runners-ci-heavy-site2"
_SITE3 = "meho-runners-ci-heavy-site3"
_HOSTED_JOB = "python-unit-shard-hosted"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)


# --- The full table ----------------------------------------------------------------

# (hosted, second site, third site) -> (first, hosted, second site, third site).
# "more" means that the site was picked and also takes its extra shard.
_TABLE: dict[tuple[str, str, str], tuple[list[int], list[int], list[int], list[int]]] = {
    ("off", "off", "off"): ([1, 2, 3, 4, 5, 6], [], [], []),
    ("off", "off", "on"): ([1, 2, 3, 5, 6], [], [], [4]),
    ("off", "off", "more"): ([1, 5, 6], [], [], [2, 3, 4]),
    ("off", "on", "off"): ([1, 2, 3, 4], [], [5, 6], []),
    ("off", "on", "on"): ([1, 2, 3], [], [5, 6], [4]),
    ("off", "on", "more"): ([1], [], [5, 6], [2, 3, 4]),
    ("off", "more", "off"): ([1, 2, 4], [], [3, 5, 6], []),
    ("off", "more", "on"): ([1, 2], [], [3, 5, 6], [4]),
    ("off", "more", "more"): ([1], [], [5, 6], [2, 3, 4]),
    ("on", "off", "off"): ([4, 5, 6], [1, 2, 3], [], []),
    ("on", "off", "on"): ([5, 6], [1, 2, 3], [], [4]),
    ("on", "off", "more"): ([5, 6], [1], [], [2, 3, 4]),
    ("on", "on", "off"): ([1, 4], [2, 3], [5, 6], []),
    ("on", "on", "on"): ([1], [2, 3], [5, 6], [4]),
    ("on", "on", "more"): ([1], [], [5, 6], [2, 3, 4]),
    ("on", "more", "off"): ([1, 4], [2], [3, 5, 6], []),
    ("on", "more", "on"): ([1], [2], [3, 5, 6], [4]),
    ("on", "more", "more"): ([1], [], [5, 6], [2, 3, 4]),
}


def _state_context(hosted: str, second: str, third: str, attempt: str = "1") -> dict[str, Any]:
    """The context of the shard jobs when the pick wrote these answers.

    The extra shard outputs go through the real outputs of the `changes`
    job, so a "more" for both sites gives the third site shard 3.
    """
    pick = {
        "second_site": "on" if second != "off" else "",
        "second_site_more": "on" if second == "more" else "",
        "third_site": "on" if third != "off" else "",
        "third_site_more": "on" if third == "more" else "",
    }
    return _context(
        attempt=attempt,
        pr_hosted="on" if hosted == "on" else "",
        second_site=pick["second_site"],
        second_site_more=_job_output("second_site_more", pick),
        third_site=pick["third_site"],
        third_site_more=_job_output("third_site_more", pick),
    )


@pytest.mark.parametrize("state", list(_TABLE), ids="-".join)
def test_each_shard_runs_once_where_the_table_says(state: tuple[str, str, str]) -> None:
    first, hosted, second, third = _TABLE[state]
    expected = {
        **dict.fromkeys(first, _HEAVY),
        **dict.fromkeys(hosted, _HOSTED),
        **dict.fromkeys(second, _SITE2),
        **dict.fromkeys(third, _SITE3),
    }
    assert sorted(expected) == [1, 2, 3, 4, 5, 6], "the table itself must place each shard once"
    context = _state_context(*state)
    assert _placement(context) == expected
    assert _shard_matrix(_SHARD_JOB, context) == first
    # The hosted job runs only when a shard is left for it.
    assert _runs(_HOSTED_JOB, context) is bool(hosted)


def _cell(text: str) -> list[int]:
    return [] if text == "-" else [int(part) for part in text.split(", ")]


def test_the_docs_show_the_same_table() -> None:
    text = _DOCS.read_text()
    start = text.index("**Which shard runs where** (first = `python-unit-shard`")
    words = {"off": "off", "on": "on", "on + extra": "more"}
    rows: dict[tuple[str, ...], tuple[list[int], ...]] = {}
    for line in text[start:].splitlines()[5:]:
        if not line.startswith("| "):
            break
        state, *cells = [cell.strip() for cell in line.strip("|").split("|")]
        key = tuple(words[word.strip()] for word in state.split(" / "))
        rows[key] = tuple(_cell(cell) for cell in cells)
    assert rows == _TABLE


@pytest.mark.parametrize("state", list(_TABLE), ids="-".join)
def test_a_re_run_puts_every_shard_on_today_s_pool(state: tuple[str, str, str]) -> None:
    # "Re-run failed jobs" keeps the old `changes` output.
    placement = _placement(_state_context(*state, attempt="2"))
    assert placement == dict.fromkeys(range(1, 7), _HEAVY)


@pytest.mark.parametrize("event", ["merge_group", "schedule", "push", "workflow_dispatch"])
def test_other_events_never_use_an_extra_shard(event: str) -> None:
    context = _context(
        event=event,
        pr_hosted="on",
        second_site="on",
        second_site_more="on",
        third_site="on",
        third_site_more="on",
    )
    for job in (_HOSTED_JOB, "python-unit-shard-second-site", "python-unit-shard-third-site"):
        assert not _runs(job, context)


def _job_output(name: str, step_outputs: dict[str, str]) -> Any:
    text = _ci_jobs()["changes"]["outputs"][name].replace("steps.second-site.outputs.", "pick.")
    keys = ("second_site", "second_site_more", "third_site", "third_site_more")
    values = {f"pick.{key}": step_outputs.get(key, "") for key in keys}
    return _expression(text, values)


@pytest.mark.parametrize("site", ["second_site", "third_site"])
@pytest.mark.parametrize(
    ("answer", "more", "expected"),
    [("on", "on", "on"), ("on", "", ""), ("", "on", ""), ("ON", "on", ""), ("on", "ON", "")],
)
def test_the_extra_shard_is_on_only_together_with_its_site(
    site: str, answer: str, more: str, expected: str
) -> None:
    value = _job_output(f"{site}_more", {site: answer, f"{site}_more": more})
    assert value == expected


# --- The pick: room for the extra shard --------------------------------------------


def _outputs(tmp_path: Path) -> dict[str, str]:
    lines = (tmp_path / "output.txt").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


# The second site has 9 runners: shards 5-6 need 2 free runners, shard 3 one more.
@pytest.mark.parametrize(
    ("running", "waiting", "site", "more"),
    [
        (0, 0, "on", "on"),
        (6, 0, "on", "on"),
        (7, 0, "on", ""),
        (8, 0, "", ""),
        (0, 6, "on", "on"),
        (0, 7, "on", ""),
        (3, 4, "on", ""),
        (4, 4, "", ""),
    ],
)
def test_second_site_takes_shard_3_only_with_a_free_runner_for_it(
    tmp_path: Path, running: int, waiting: int, site: str, more: str
) -> None:
    second, _, notices, calls = _pick(
        tmp_path,
        MEHO_CI_THIRD_SITE=None,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(site2=waiting, started2=running)},
    )
    outputs = _outputs(tmp_path)
    assert (second, outputs["second_site_more"]) == (site, more)
    assert outputs["third_site_more"] == ""
    assert (
        f"{waiting} jobs wait there, {running} jobs run there, and the site has 9 runners"
    ) in notices[0]
    if more:
        assert "Shard 3 goes there too" in notices[0]
    elif site:
        assert "Shard 3 stays where it runs today" in notices[0]
    else:
        assert "has no free runner for this run" in notices[0]
    # The rule needs no read of its own: 2 smoke reads, 1 page of ci.yml
    # runs, 1 page of smoke runs and 1 job list.
    assert len(calls) == 5


# The third site has 6 runners: shard 4 needs 1 free runner, shards 2 and 3 two more.
@pytest.mark.parametrize(
    ("running", "waiting", "site", "more"),
    [
        (0, 0, "on", "on"),
        (3, 0, "on", "on"),
        (4, 0, "on", ""),
        (5, 0, "on", ""),
        (6, 0, "", ""),
        (0, 3, "on", "on"),
        (0, 5, "on", ""),
        (2, 3, "on", ""),
        (3, 3, "", ""),
    ],
)
def test_third_site_takes_shards_2_and_3_only_with_free_runners_for_them(
    tmp_path: Path, running: int, waiting: int, site: str, more: str
) -> None:
    _, third, notices, _ = _pick(
        tmp_path,
        MEHO_CI_SECOND_SITE=None,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(site3=waiting, started=running)},
    )
    outputs = _outputs(tmp_path)
    assert (third, outputs["third_site_more"]) == (site, more)
    assert outputs["second_site_more"] == ""
    assert (
        f"{waiting} jobs wait there, {running} jobs run there, and the site has 6 runners"
    ) in notices[1]
    if more:
        assert "Shards 2 and 3 go there too" in notices[1]
    elif site:
        assert "Shards 2 and 3 stay where they run today" in notices[1]
    else:
        assert "has no free runner for this run" in notices[1]


@pytest.mark.parametrize(
    ("site", "variable", "runners", "running", "answer", "more"),
    [
        ("second", "MEHO_CI_SECOND_SITE_RUNNERS", "6", 6, "", ""),
        ("second", "MEHO_CI_SECOND_SITE_RUNNERS", "6", 3, "on", "on"),
        ("second", "MEHO_CI_SECOND_SITE_RUNNERS", "6", 4, "on", ""),
        ("second", "MEHO_CI_SECOND_SITE_RUNNERS", "", 7, "on", ""),
        ("second", "MEHO_CI_SECOND_SITE_RUNNERS", "0", 0, "", ""),
        ("third", "MEHO_CI_THIRD_SITE_RUNNERS", "9", 6, "on", "on"),
        ("third", "MEHO_CI_THIRD_SITE_RUNNERS", "09", 6, "on", "on"),
        ("third", "MEHO_CI_THIRD_SITE_RUNNERS", "3", 3, "", ""),
        ("third", "MEHO_CI_THIRD_SITE_RUNNERS", "", 3, "on", "on"),
    ],
)
def test_the_repository_variable_replaces_the_runners_of_a_site(
    tmp_path: Path,
    site: str,
    variable: str,
    runners: str,
    running: int,
    answer: str,
    more: str,
) -> None:
    jobs = _waiting(started2=running) if site == "second" else _waiting(started=running)
    off = {"MEHO_CI_THIRD_SITE": None} if site == "second" else {"MEHO_CI_SECOND_SITE": None}
    second, third, notices, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": jobs},
        **{variable: runners},
        **off,
    )
    index = 0 if site == "second" else 1
    output = f"{site}_site"
    assert ([second, third][index], _outputs(tmp_path)[f"{output}_more"]) == (answer, more)
    expected = runners.lstrip("0") or "0" if runners else ("9" if site == "second" else "6")
    assert f"the site has {expected} runners" in notices[index]


@pytest.mark.parametrize("runners", ["x", "1.5", "-1", "6 ", " 6", "10000", "0x6", "six"])
def test_a_runner_number_that_is_no_whole_number_keeps_the_site_off(
    tmp_path: Path, runners: str
) -> None:
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        MEHO_CI_THIRD_SITE_RUNNERS=runners,
    )
    assert (second, third) == ("on", "")
    assert _outputs(tmp_path)["third_site_more"] == ""
    assert (
        "today's pool: the repository variable MEHO_CI_THIRD_SITE_RUNNERS is not a whole"
        " number from 0 to 9999"
    ) in notices[1]
    # The third site makes no read at all.
    assert not [call for call in calls if "third-site-smoke" in call]


def test_with_four_busy_runners_at_the_third_site_the_second_site_takes_shard_3(
    tmp_path: Path,
) -> None:
    second, third, notices, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(site2=0, site3=2, started=2)},
    )
    pick = _outputs(tmp_path)
    assert (second, pick["second_site_more"]) == ("on", "on")
    assert (third, pick["third_site_more"]) == ("on", "")
    assert "Shards 2 and 3 stay where they run today" in notices[1]
    context = _context(
        pr_hosted="",
        second_site=pick["second_site"],
        second_site_more=_job_output("second_site_more", pick),
        third_site=pick["third_site"],
        third_site_more=_job_output("third_site_more", pick),
    )
    assert _placement(context) == {
        1: _HEAVY,
        2: _HEAVY,
        3: _SITE2,
        4: _SITE3,
        5: _SITE2,
        6: _SITE2,
    }


def _state(busy: int, runners: int, first: int, extra: int) -> str:
    if busy + first > runners:
        return "off"
    return "more" if busy + first + extra <= runners else "on"


# Runners busy at each site: room for all shards, for the first shards only, for none.
@pytest.mark.parametrize("hosted", ["on", "off"])
@pytest.mark.parametrize("busy2", [0, 7, 8])
@pytest.mark.parametrize("busy3", [0, 4, 6])
def test_each_shard_runs_once_for_every_number_of_busy_runners(
    tmp_path: Path, hosted: str, busy2: int, busy3: int
) -> None:
    _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(started=busy3, started2=busy2)},
    )
    pick = _outputs(tmp_path)
    state = (hosted, _state(busy2, 9, 2, 1), _state(busy3, 6, 1, 2))
    first, hosted_shards, second, third = _TABLE[state]
    context = _context(
        pr_hosted="on" if hosted == "on" else "",
        second_site=pick["second_site"],
        second_site_more=_job_output("second_site_more", pick),
        third_site=pick["third_site"],
        third_site_more=_job_output("third_site_more", pick),
    )
    expected = {
        **dict.fromkeys(first, _HEAVY),
        **dict.fromkeys(hosted_shards, _HOSTED),
        **dict.fromkeys(second, _SITE2),
        **dict.fromkeys(third, _SITE3),
    }
    assert _placement(context) == expected
    # The summing job passes when every job that runs passes and the others are skipped.
    hosted_runs = _runs(_HOSTED_JOB, context)
    assert hosted_runs is bool(hosted_shards)
    changes = {
        "CHANGES_PR_HOSTED": "on" if hosted == "on" else "",
        "HOSTED_RESULT": "success" if hosted_runs else "skipped",
        "CHANGES_SECOND_SITE": pick["second_site"],
        "SECOND_SITE_RESULT": "success" if pick["second_site"] else "skipped",
        "CHANGES_SECOND_SITE_MORE": _job_output("second_site_more", pick),
        "CHANGES_THIRD_SITE": pick["third_site"],
        "THIRD_SITE_RESULT": "success" if pick["third_site"] else "skipped",
        "CHANGES_THIRD_SITE_MORE": _job_output("third_site_more", pick),
    }
    (tmp_path / "fan-in").mkdir()
    assert _fan_in(tmp_path / "fan-in", **changes)


def test_the_third_site_gets_shard_3_when_both_sites_have_room(tmp_path: Path) -> None:
    second, third, notices, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(site2=0, site3=0)},
    )
    outputs = _outputs(tmp_path)
    assert (second, outputs["second_site_more"]) == ("on", "")
    assert (third, outputs["third_site_more"]) == ("on", "on")
    assert "But shard 3 runs on the third site, which takes it first" in notices[0]
    assert "Shards 2 and 3 go there too" in notices[1]


@pytest.mark.parametrize(
    ("second_more", "third", "third_more", "expected"),
    [
        ("on", "on", "on", ""),
        ("on", "on", "", "on"),
        ("on", "", "on", "on"),
        ("on", "", "", "on"),
        ("", "on", "on", ""),
    ],
)
def test_shard_3_never_runs_on_both_sites(
    second_more: str, third: str, third_more: str, expected: str
) -> None:
    pick = {
        "second_site": "on",
        "second_site_more": second_more,
        "third_site": third,
        "third_site_more": third_more,
    }
    assert _job_output("second_site_more", pick) == expected


def test_each_site_decides_its_extra_shard_on_its_own(tmp_path: Path) -> None:
    second, third, _, _ = _pick(
        tmp_path,
        site_runs={"ci.yml": _open_runs(7)},
        site_jobs={"7": _waiting(site2=3, site3=0)},
    )
    outputs = _outputs(tmp_path)
    assert (second, outputs["second_site_more"]) == ("on", "")
    assert (third, outputs["third_site_more"]) == ("on", "on")


@pytest.mark.parametrize(
    "overrides",
    [
        {"MEHO_CI_SECOND_SITE": None, "MEHO_CI_THIRD_SITE": None},
        {"RUN_ATTEMPT": "2"},
        {"EVENT_NAME": "merge_group"},
        {"COVERAGE_LABEL": "true"},
    ],
    ids=["switches-off", "re-run", "merge-queue", "coverage-label"],
)
def test_no_extra_shard_when_the_site_is_not_picked(
    tmp_path: Path, overrides: dict[str, str | None]
) -> None:
    second, third, _, _ = _pick(tmp_path, site_runs={"ci.yml": _open_runs(7)}, **overrides)
    assert (second, third) == ("", "")
    outputs = _outputs(tmp_path)
    assert (outputs["second_site_more"], outputs["third_site_more"]) == ("", "")


# --- The pick: a fair share of the reads -------------------------------------------


def test_the_fuller_site_gets_the_last_read(tmp_path: Path) -> None:
    """7 runs both sites need and one smoke run of each site: 9 job lists, 8 reads.

    Two jobs already wait for the third site, so it reads its own smoke run
    first and can finish its count. The second site runs out of reads.
    """
    shared = list(range(11, 18))
    jobs = {str(run): _waiting() for run in shared}
    jobs["11"] = _waiting(site3=2)
    second, third, notices, calls = _pick(
        tmp_path,
        site_runs={
            "ci.yml": _open_runs(*shared),
            _SMOKE2: _open_runs(20),
            _SMOKE3: _open_runs(30),
        },
        site_jobs=jobs,
    )
    assert _job_reads(calls) == [*shared, 30]
    assert third == "on"
    assert "and 2 jobs wait there" in notices[1]
    assert second == ""
    assert "the reads of one pick ran out before every list was read" in notices[0]


def test_on_the_same_count_the_site_with_fewer_runs_left_goes_first(tmp_path: Path) -> None:
    """6 shared runs, two smoke runs of the second site and one of the third."""
    shared = list(range(11, 17))
    second, third, _, calls = _pick(
        tmp_path,
        site_runs={
            "ci.yml": _open_runs(*shared),
            _SMOKE2: _open_runs(20, 21),
            _SMOKE3: _open_runs(30),
        },
        site_jobs={str(run): _waiting() for run in shared},
    )
    assert _job_reads(calls) == [*shared, 30, 20]
    assert (second, third) == ("", "on")


def test_on_a_full_tie_both_sites_get_a_turn_across_picks(tmp_path: Path) -> None:
    """7 shared runs and one smoke run of each site: the last read is a full tie.

    Each shared run has a job that waits for a runner of our own heavy pool,
    so both sites count 0 waiting jobs and have one run left. The run number
    decides which site gets the last read.
    """
    shared = list(range(11, 18))
    heavy_job = json.dumps({"jobs": [{"name": "x", "status": "queued", "labels": [_HEAVY]}]})
    winners: list[str] = []
    for number in ("100", "101"):
        folder = tmp_path / number
        folder.mkdir()
        second, third, _, calls = _pick(
            folder,
            site_runs={
                "ci.yml": _open_runs(*shared),
                _SMOKE2: _open_runs(20),
                _SMOKE3: _open_runs(30),
            },
            site_jobs={str(run): heavy_job for run in shared},
            GITHUB_RUN_NUMBER=number,
        )
        assert len(_job_reads(calls)) == 8
        assert [second, third].count("on") == 1
        winners.append("second" if second == "on" else "third")
    assert sorted(winners) == ["second", "third"]


def test_runs_that_both_sites_need_are_read_first(tmp_path: Path) -> None:
    second, third, _, calls = _pick(
        tmp_path,
        site_runs={
            "ci.yml": _open_runs(11, 12),
            _SMOKE2: _open_runs(20),
            _SMOKE3: _open_runs(30),
        },
    )
    assert _job_reads(calls)[:2] == [11, 12]
    assert sorted(_job_reads(calls)) == [11, 12, 20, 30]
    assert (second, third) == ("on", "on")


# --- The required check ------------------------------------------------------------


def _fan_in(tmp_path: Path, **changes: str) -> bool:
    script = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["run"]
    values = {
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CHANGES_DOCS_ONLY": "false",
        "CHANGES_BACKEND_PYTHON": "true",
        "CHANGES_SINGLE_CONNECTOR": "",
        "LINT_RESULT": "success",
        "SHARDS_RESULT": "success",
        "CHANGES_SECOND_SITE": "on",
        "SECOND_SITE_RESULT": "success",
        "CHANGES_THIRD_SITE": "on",
        "THIRD_SITE_RESULT": "success",
        "CHANGES_SECOND_SITE_MORE": "",
        "CHANGES_THIRD_SITE_MORE": "",
        "CHANGES_PR_HOSTED": "on",
        "HOSTED_RESULT": "success",
        "OUTSIDE_RESULT": "skipped",
        "LIGHT_RESULT": "success",
        "CHANGES_INTEGRATION_PR_LEGS": "",
        "INTEGRATION_PR_RESULT": "skipped",
        **changes,
    }
    result: subprocess.CompletedProcess[str] = _bash_step(script, tmp_path, values)
    return result.returncode == 0


@pytest.mark.parametrize(
    ("second", "second_more", "third_more", "hosted", "passes"),
    [
        # The second site is on and the third site took shards 2-3: no shard
        # is left for the hosted job.
        ("on", "", "on", "skipped", True),
        ("on", "", "on", "success", False),
        ("on", "", "on", "failure", False),
        ("on", "", "on", "cancelled", False),
        # Only the second site took its extra shard: shard 2 is hosted.
        ("on", "on", "", "success", True),
        ("on", "on", "", "skipped", False),
        # The second site is off: shard 1 is hosted.
        ("", "", "on", "success", True),
        ("", "", "on", "failure", False),
        ("", "", "on", "skipped", False),
    ],
)
def test_the_required_check_expects_the_hosted_job_only_with_a_shard_left(
    tmp_path: Path, second: str, second_more: str, third_more: str, hosted: str, passes: bool
) -> None:
    changes = {
        "CHANGES_SECOND_SITE": second,
        "SECOND_SITE_RESULT": "success" if second else "skipped",
        "CHANGES_SECOND_SITE_MORE": second_more,
        "CHANGES_THIRD_SITE_MORE": third_more,
        "HOSTED_RESULT": hosted,
    }
    assert _fan_in(tmp_path, **changes) is passes


@pytest.mark.parametrize("hosted", ["on", ""])
@pytest.mark.parametrize("second", ["on", ""])
@pytest.mark.parametrize(
    ("third", "third_more", "third_result", "passes"),
    [
        # Shards 2-4 green on the third site.
        ("on", "on", "success", True),
        # Red there: a shard failed, or was cancelled.
        ("on", "on", "failure", False),
        ("on", "on", "cancelled", False),
        ("on", "on", "skipped", False),
        # The site is switched off: its job must be skipped.
        ("", "", "skipped", True),
        ("", "", "success", False),
    ],
)
def test_the_required_check_counts_the_shards_of_the_third_site(
    tmp_path: Path,
    hosted: str,
    second: str,
    third: str,
    third_more: str,
    third_result: str,
    passes: bool,
) -> None:
    hosted_runs = hosted == "on" and not (second == "on" and third_more == "on")
    changes = {
        "CHANGES_PR_HOSTED": hosted,
        "HOSTED_RESULT": "success" if hosted_runs else "skipped",
        "CHANGES_SECOND_SITE": second,
        "SECOND_SITE_RESULT": "success" if second else "skipped",
        "CHANGES_THIRD_SITE": third,
        "CHANGES_THIRD_SITE_MORE": third_more,
        "THIRD_SITE_RESULT": third_result,
    }
    assert _fan_in(tmp_path, **changes) is passes


def test_the_required_check_gets_the_extra_shard_outputs() -> None:
    env = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["env"]
    assert env["CHANGES_SECOND_SITE_MORE"] == "${{ needs.changes.outputs.second_site_more }}"
    assert env["CHANGES_THIRD_SITE_MORE"] == "${{ needs.changes.outputs.third_site_more }}"


# --- The watchdog ------------------------------------------------------------------


def _shard_jobs(**statuses: str) -> str:
    return json.dumps(
        {
            "jobs": [
                {"name": f"Python unit shard {key[1:]}/6", "status": status}
                for key, status in statuses.items()
            ]
        }
    )


@pytest.mark.parametrize(
    ("site", "waits", "started"),
    [("site2", ("s3",), ("s5", "s6")), ("site3", ("s2", "s3"), ("s4",))],
)
def test_watchdog_waits_for_the_extra_shards(
    tmp_path: Path, site: str, waits: tuple[str, ...], started: tuple[str, ...]
) -> None:
    waiting = _shard_jobs(**dict.fromkeys(waits, "queued"), **dict.fromkeys(started, "in_progress"))
    done = _shard_jobs(**dict.fromkeys(waits + started, "in_progress"))
    result, calls = _watch(tmp_path, [waiting, done], site=site, more="on")
    assert result.returncode == 0, result.stdout
    count = len(waits) + len(started)
    assert f"shards found: {count}/{count}" in result.stdout
    assert "has a runner" in result.stdout
    assert _cancels(calls) == []


def test_watchdog_without_the_extra_shard_leaves_it_out(tmp_path: Path) -> None:
    answer = _shard_jobs(s3="queued", s5="in_progress", s6="in_progress")
    result, calls = _watch(tmp_path, [answer], site="site2")
    assert result.returncode == 0, result.stdout
    assert "Nothing left to watch." in result.stdout
    assert len(calls) == 1
