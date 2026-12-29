# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""From the choices of the schedule form to cron, and from cron to words."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from meho_backplane.scheduler.cron import is_valid_cron_expr
from meho_backplane.ui.routes.scheduler.cadence import (
    EVERY_HOURS,
    EVERY_MINUTES,
    CadenceChoice,
    CadenceError,
    cron_of,
    describe_cron,
    describe_interval,
    next_runs,
)

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("fields", "cron", "words"),
    [
        ({"repeat": "minutes", "every_minutes": "15"}, "*/15 * * * *", "Every 15 minutes"),
        ({"repeat": "hours", "every_hours": "1", "minute": "5"}, "5 * * * *", "Every hour at :05"),
        (
            {"repeat": "hours", "every_hours": "6", "minute": "0"},
            "0 */6 * * *",
            "Every 6 hours at :00",
        ),
        ({"repeat": "days", "at": "00:00"}, "0 0 * * *", "Every day at 00:00"),
        ({"repeat": "days", "at": " 23:59 "}, "59 23 * * *", "Every day at 23:59"),
        (
            {"repeat": "weeks", "at": "09:05", "weekdays": ["0", "3", "3"]},
            "5 9 * * 0,3",
            "Every Wednesday and Sunday at 09:05",
        ),
        (
            {"repeat": "weeks", "at": "09:05", "weekdays": list("54321")},
            "5 9 * * 1,2,3,4,5",
            "Monday to Friday at 09:05",
        ),
        (
            {"repeat": "weeks", "at": "09:05", "weekdays": list("0123456")},
            "5 9 * * 0,1,2,3,4,5,6",
            "Every day at 09:05",
        ),
        (
            {"repeat": "months", "at": "06:30", "month_day": "31"},
            "30 6 31 * *",
            "On day 31 of the month at 06:30",
        ),
        ({"cron_expr": "  */7   8-18 * * 1-5 "}, "*/7 8-18 * * 1-5", None),
    ],
)
def test_choices_become_cron_and_cron_becomes_words(
    fields: dict[str, Any], cron: str, words: str | None
) -> None:
    assert cron_of(CadenceChoice(**fields)) == cron
    assert is_valid_cron_expr(cron)
    assert describe_cron(cron) == words


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"repeat": ""},
        {"repeat": "yearly"},
        {"cron_expr": "* * * * * *"},
        {"cron_expr": "61 * * * *"},
        {"repeat": "minutes"},
        {"repeat": "minutes", "every_minutes": "7"},
        {"repeat": "minutes", "every_minutes": "-5"},
        {"repeat": "minutes", "every_minutes": "\u0665"},
        {"repeat": "hours", "every_hours": "5", "minute": "0"},
        {"repeat": "hours", "every_hours": "2", "minute": "60"},
        {"repeat": "hours", "every_hours": "2", "minute": "* * * * *"},
        {"repeat": "days"},
        {"repeat": "days", "at": "24:00"},
        {"repeat": "days", "at": "9:00"},
        {"repeat": "days", "at": "09:00:00"},
        {"repeat": "weeks", "at": "09:00"},
        {"repeat": "weeks", "at": "09:00", "weekdays": ["1", "7"]},
        {"repeat": "weeks", "at": "09:00", "weekdays": ["1 * *"]},
        {"repeat": "months", "at": "09:00"},
        {"repeat": "months", "at": "09:00", "month_day": "0"},
        {"repeat": "months", "at": "09:00", "month_day": "1.5"},
    ],
)
def test_a_wrong_choice_is_an_error_and_never_another_schedule(fields: dict[str, Any]) -> None:
    with pytest.raises(CadenceError) as caught:
        cron_of(CadenceChoice(**fields))
    assert str(caught.value).endswith(".")


@pytest.mark.parametrize(
    "expr",
    ["", "x", "* * * *", "0 9 1 * 1", "0 9 * 6 *", "0-5 9 * * *", "*/7 * * * *", "0 9 * * 1-3"],
)
def test_an_expression_that_is_not_known_for_sure_gets_no_words(expr: str) -> None:
    assert describe_cron(expr) is None


@pytest.mark.parametrize(
    ("expr", "words"),
    [
        ("* * * * *", "Every minute"),
        ("0 9 * * 7", "Every Sunday at 09:00"),
        ("0 9 * * 1-5", "Monday to Friday at 09:00"),
    ],
)
def test_expressions_of_the_cli_get_words_too(expr: str, words: str) -> None:
    assert describe_cron(expr) == words


def test_the_steps_never_jump_at_the_end_of_an_hour_or_a_day() -> None:
    assert all(60 % step == 0 for step in EVERY_MINUTES)
    assert all(24 % step == 0 for step in EVERY_HOURS)


def test_the_next_runs_are_in_the_zone_and_skip_what_is_not_there() -> None:
    runs = next_runs("0 9 * * *", "Asia/Tokyo", _NOW)
    assert [run.isoformat() for run in runs] == [
        "2026-12-02T09:00:00+09:00",
        "2026-12-03T09:00:00+09:00",
        "2026-12-04T09:00:00+09:00",
    ]
    # A month without a day 31 has no run.
    assert [run.month for run in next_runs("0 0 31 * *", "UTC", _NOW)] == [12, 1, 3]


@pytest.mark.parametrize(
    ("expr", "zone"),
    [("0 0 31 2 *", "UTC"), ("0 9 * * *", "Mars/Base"), ("0 9 * * *", "../x")],
)
def test_no_next_run_is_an_error_with_a_sentence(expr: str, zone: str) -> None:
    with pytest.raises(CadenceError):
        next_runs(expr, zone, _NOW)


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (1, "Every second"),
        (45, "Every 45 seconds"),
        (60, "Every minute"),
        (90, "Every 90 seconds"),
        (7200, "Every 2 hours"),
        (86400, "Every day"),
    ],
)
def test_an_interval_in_words(seconds: int, words: str) -> None:
    assert describe_interval(seconds) == words
