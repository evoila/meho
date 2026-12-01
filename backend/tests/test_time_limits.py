# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The time-limit helpers for tests, and how CI sets them (#6270, #7220)."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import _time_limits
from tests._time_limits import (
    check_time_limit,
    coverage_time_limit,
    fastest_times,
    wallclock_limit,
)

_TESTS_DIR = Path(__file__).resolve().parent
_WORKFLOW = _TESTS_DIR.parents[1] / ".github" / "workflows" / "ci.yml"


def _clear_time_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    # The CI jobs that run this file set these, so the defaults need them unset.
    variables = ("MEHO_SKIP_TIME_LIMITS", "MEHO_TIME_LIMIT_FACTOR", "MEHO_COVERAGE_TIME_FACTOR")
    for variable in variables:
        monkeypatch.delenv(variable, raising=False)


def test_a_time_over_the_limit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_time_variables(monkeypatch)
    with pytest.raises(AssertionError, match="too slow"):
        check_time_limit(2.0, 1.0, "too slow")


def test_a_time_under_the_limit_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_time_variables(monkeypatch)
    check_time_limit(0.5, 1.0, "too slow")


def test_the_switch_turns_the_limit_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEHO_SKIP_TIME_LIMITS", "1")
    check_time_limit(2.0, 1.0, "too slow")


def test_the_limit_of_a_marked_test_takes_the_factor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEHO_SKIP_TIME_LIMITS", raising=False)
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", "3")
    check_time_limit(2.5, 1.0, "too slow")
    with pytest.raises(AssertionError, match="too slow"):
        check_time_limit(3.5, 1.0, "too slow")


def test_every_test_file_with_a_time_limit_is_marked() -> None:
    # The non-required CI timing job runs only files that carry the marker;
    # a time limit in an unmarked file would never be checked.
    users = [
        path
        for path in _TESTS_DIR.rglob("test_*.py")
        if path.name != Path(__file__).name and "check_time_limit(" in path.read_text()
    ]
    assert users, "no test uses check_time_limit"
    unmarked = [
        str(path.relative_to(_TESTS_DIR))
        for path in users
        if "mark.slow_runner_tolerant" not in path.read_text()
    ]
    assert unmarked == []


def test_the_factor_is_one_when_the_variable_is_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEHO_TIME_LIMIT_FACTOR", raising=False)
    assert wallclock_limit(2.0) == 2.0
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", "")
    assert wallclock_limit(2.0) == 2.0


def test_a_factor_below_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", "0.5")
    with pytest.raises(ValueError, match="MEHO_TIME_LIMIT_FACTOR"):
        wallclock_limit(2.0)


def test_the_coverage_limit_ignores_the_runner_factor(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pull request and the merge queue set MEHO_TIME_LIMIT_FACTOR to 3;
    # a coverage_time_limit check keeps the real limit there.
    _clear_time_variables(monkeypatch)
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", "3")
    assert coverage_time_limit(2.0) == 2.0
    monkeypatch.setenv("MEHO_COVERAGE_TIME_FACTOR", "")
    assert coverage_time_limit(2.0) == 2.0


def test_the_coverage_limit_takes_the_coverage_factor(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_time_variables(monkeypatch)
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", "3")
    monkeypatch.setenv("MEHO_COVERAGE_TIME_FACTOR", "3")
    assert coverage_time_limit(2.0) == 6.0


def test_a_coverage_factor_below_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEHO_COVERAGE_TIME_FACTOR", "0.5")
    with pytest.raises(ValueError, match="MEHO_COVERAGE_TIME_FACTOR"):
        coverage_time_limit(2.0)


@pytest.mark.parametrize(("factor", "passes"), [("3", True), ("1", False)])
def test_a_run_of_two_and_a_half_times_the_limit_passes_only_with_factor_three(
    monkeypatch: pytest.MonkeyPatch, factor: str, passes: bool
) -> None:
    monkeypatch.setenv("MEHO_TIME_LIMIT_FACTOR", factor)
    limit = 2.0
    measured = 2.5 * limit  # a stand-in for a run on a busy runner
    assert (measured < wallclock_limit(limit)) is passes


def _fake_clock(monkeypatch: pytest.MonkeyPatch, durations: list[float]) -> None:
    """Make each timed run take the next of ``durations`` seconds."""
    readings: list[float] = []
    now = 0.0
    for duration in durations:
        readings += [now, now + duration]
        now += duration
    clock = iter(readings)
    monkeypatch.setattr(_time_limits.time, "perf_counter", lambda: next(clock))


def test_fastest_times_times_quick_code_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_clock(monkeypatch, [0.1, 0.2])
    calls: list[str] = []
    times = fastest_times(
        [lambda: calls.append("a"), lambda: calls.append("b")], lambda t: t[1] <= 3 * t[0]
    )
    assert times == pytest.approx([0.1, 0.2])
    assert calls == ["a", "b"]


def test_fastest_times_keeps_the_fastest_time_after_a_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first round of the short text is paused, so the times look out of step.
    _fake_clock(monkeypatch, [0.1, 0.5, 0.1, 0.2])
    times = fastest_times([lambda: None, lambda: None], lambda t: t[1] <= 3 * t[0])
    assert times == pytest.approx([0.1, 0.2])


def test_fastest_times_stops_after_the_last_try(monkeypatch: pytest.MonkeyPatch) -> None:
    # Code that is really slow is timed three times, and the caller's check fails.
    _fake_clock(monkeypatch, [2.0, 3.0, 2.5])
    calls: list[int] = []
    [seconds] = fastest_times([lambda: calls.append(1)], lambda t: t[0] < 1.0)
    assert seconds == pytest.approx(2.0)
    assert len(calls) == 3


# The forms of "a measured time compared with a number" the guard finds, on
# one line that starts with ``assert``: on the left ``elapsed...``, ``took``,
# ``...duration...``, a name ending in ``_ms``, ``monotonic()``,
# ``perf_counter()`` or ``loop.time()``; then ``<`` or ``<=``; then a number,
# an UPPER_CASE name or ``module.UPPER_CASE``. A line that calls
# ``wallclock_limit(`` is fine. A wait with a timeout is not searched.
# The left side may also be a name that contains ``elapsed`` or the name
# ``seconds``, and the limit may be a lowercase name that ends in ``_secs``,
# ``_seconds``, ``_s`` or ``_ms``. Such a name is fine when the same file
# sets it from ``wallclock_limit(`` or ``coverage_time_limit(``.
_MEASURED = (
    r"(?:\w*elapsed\w*|\bseconds\b|\btook\b|\w*duration\w*|\b[a-z]\w*_ms(?=\s*<)"
    r"|\bmonotonic\(\)|\bperf_counter\(\)|\bloop\.time\(\))"
)
_LOWER_LIMIT = r"[a-z]\w*_(?:secs|seconds|s|ms)\b"
_LIMIT = rf"(?:\d[\d_.]*|[A-Z_][A-Z0-9_]*\b|\w+\.[A-Z_][A-Z0-9_]*\b|(?P<name>{_LOWER_LIMIT}))"
_RAW_TIME_COMPARE = re.compile(rf"^\s*assert\b[^#]*{_MEASURED}[^#,]*?<=?\s*{_LIMIT}")
_HELPERS = ("wallclock_limit(", "coverage_time_limit(")

# Files that still compare a measured time with a number without the helper,
# and how many such lines each has. The numbers may only go down: a new raw
# comparison fails, and a file that drops one must lower its number here.
_RAW_TIME_COMPARES_LEFT: dict[str, int] = {
    "integration/test_topology_g91_acceptance.py": 4,
    "integration/test_topology_query.py": 3,
}


def _is_raw_time_compare(line: str, file_text: str = "") -> bool:
    match = _RAW_TIME_COMPARE.search(line)
    if match is None or any(helper in line for helper in _HELPERS):
        return False
    name = match.group("name")
    if name is None:
        return True
    set_from_helper = re.compile(
        rf"^\s*{name}\s*=.*(?:wallclock_limit|coverage_time_limit)\(", re.MULTILINE
    )
    return set_from_helper.search(file_text) is None


@pytest.mark.parametrize(
    "line",
    [
        "    assert elapsed < _TIME_LIMIT_SECONDS",
        '    assert elapsed < 5.0, f"render should not block, took {elapsed:.2f}s"',
        "    assert time.monotonic() - started < 2.0",
        "    assert time.perf_counter() - started < _TIME_LIMIT_SECONDS",
        "    assert time.monotonic() - started < read_to_end.STOP_WAIT_SECONDS",
        "    assert deep_ms < _PERF_ABS_CEILING_MS, (",
        "    assert loop.time() - started < 5",
        "    assert 0.9 <= took <= 5.0",
        "    assert seconds < 1.0",
        "    assert seconds < 5",
        "    assert probe_elapsed < dispatch_secs / 2, (",
    ],
)
def test_the_guard_finds_a_raw_time_compare(line: str) -> None:
    assert _is_raw_time_compare(line)


@pytest.mark.parametrize(
    "line",
    [
        "    assert elapsed < wallclock_limit(_TIME_LIMIT_SECONDS)",
        "    assert time.monotonic() - started < wallclock_limit(read_to_end.STOP_WAIT_SECONDS)",
        '    check_time_limit(elapsed, 2.0, "too slow")',
        '    assert 0.0 <= body["round_trip_ms"] < 1_000',
        '    assert claims["exp"] - time.time() <= 24 * 60 * 60',
        "    assert ratio < _PERF_RATIO_CEILING, (",
        "    assert seconds < coverage_time_limit(1.0)",
        "    assert time.monotonic() < deadline",
        "    assert before - timedelta(seconds=1) <= result.discovered_at <= after",
    ],
)
def test_the_guard_leaves_other_lines_alone(line: str) -> None:
    assert not _is_raw_time_compare(line)


def test_the_guard_accepts_a_limit_name_set_from_a_helper() -> None:
    line = "    assert probe_elapsed < dispatch_secs / 2, ("
    assert not _is_raw_time_compare(line, "    dispatch_secs = coverage_time_limit(0.5)\n")
    assert _is_raw_time_compare(line, "    dispatch_secs = 0.5\n")


def test_no_new_raw_time_compare_in_a_test_file() -> None:
    # A time limit compared without wallclock_limit fails a required check
    # on a busy runner. Use wallclock_limit, or check_time_limit with the
    # slow_runner_tolerant marker.
    found: Counter[str] = Counter()
    for path in sorted(_TESTS_DIR.rglob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text()
        for line in text.splitlines():
            if _is_raw_time_compare(line, text):
                found[str(path.relative_to(_TESTS_DIR))] += 1
    assert dict(found) == _RAW_TIME_COMPARES_LEFT


def _pytest_env(job_name: str) -> dict[str, Any]:
    doc = yaml.safe_load(_WORKFLOW.read_text())
    steps = cast(list[dict[str, Any]], doc["jobs"][job_name]["steps"])
    pytest_steps = [s for s in steps if str(s.get("name", "")).startswith("Pytest (")]
    assert len(pytest_steps) == 1, f"{job_name} must have exactly one Pytest step"
    return cast(dict[str, Any], pytest_steps[0].get("env", {}))


_FACTOR_FOR_EVENT = (
    "${{ (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')"
    " && '1' || '3' }}"
)


@pytest.mark.parametrize(
    "job_name",
    [
        "python-unit-shard",
        "python-unit-shard-second-site",
        "python-unit-shard-third-site",
        "python-unit-shard-hosted",
        "python-integration-shard",
    ],
)
def test_required_test_jobs_scale_the_limits_except_at_night(job_name: str) -> None:
    assert _pytest_env(job_name).get("MEHO_TIME_LIMIT_FACTOR") == _FACTOR_FOR_EVENT


def test_the_coverage_job_scales_the_limits_at_every_run() -> None:
    # Coverage makes the code slower. The unit shards of the same nightly
    # run check the real limits (factor 1) without coverage.
    env = _pytest_env("python-coverage")
    assert env.get("MEHO_TIME_LIMIT_FACTOR") == "3"
    assert "MEHO_SKIP_TIME_LIMITS" not in env


def test_only_the_coverage_job_sets_the_coverage_factor() -> None:
    doc = yaml.safe_load(_WORKFLOW.read_text())
    setters = sorted(
        name
        for name, job in doc["jobs"].items()
        if "MEHO_COVERAGE_TIME_FACTOR" in yaml.safe_dump(job)
    )
    assert setters == ["python-coverage"]
    assert _pytest_env("python-coverage").get("MEHO_COVERAGE_TIME_FACTOR") == "3"
    assert "MEHO_COVERAGE_TIME_FACTOR" not in (doc.get("env") or {})


def test_the_timing_job_checks_the_real_limits() -> None:
    env = _pytest_env("python-timing-tests")
    assert "MEHO_TIME_LIMIT_FACTOR" not in env
    assert "MEHO_SKIP_TIME_LIMITS" not in env


def test_the_workflow_runs_on_pull_request_merge_queue_night_and_by_hand() -> None:
    # The factor expression above gives 1 to the nightly schedule and to a
    # run started by hand (workflow_dispatch), and 3 to pull_request and
    # merge_group; a new trigger must decide its factor first.
    doc = yaml.safe_load(_WORKFLOW.read_text())
    triggers = doc.get(True) or doc["on"]
    assert sorted(triggers) == [
        "merge_group",
        "pull_request",
        "schedule",
        "workflow_dispatch",
    ]
