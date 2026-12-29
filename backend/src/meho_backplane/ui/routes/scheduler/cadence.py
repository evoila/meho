# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Schedules without cron: from the choices of the form to cron, and from cron to words.

The create form asks "every week, on Monday and Thursday, at 09:00". The server
turns that into the cron expression that the scheduler stores, so the preview and
the saved trigger come from the same code. A person who knows cron can still type it.

:func:`describe_cron` goes the other way, for the lists. It answers only for the
shapes it knows for sure; for any other expression the page shows the cron text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from meho_backplane.scheduler.cron import (
    is_valid_cron_expr,
    next_fire_after,
    resolve_timezone,
)

__all__ = [
    "EVERY_HOURS",
    "EVERY_MINUTES",
    "REPEATS",
    "WEEKDAYS",
    "CadenceChoice",
    "CadenceError",
    "cron_of",
    "describe_cron",
    "describe_interval",
    "next_runs",
]

#: What the form offers -> its label.
REPEATS: Final[dict[str, str]] = {
    "minutes": "Minutes",
    "hours": "Hours",
    "days": "Daily",
    "weeks": "Weekly",
    "months": "Monthly",
    "custom": "Cron",
}
#: Steps that divide the hour or the day. Cron starts again at each full hour and
#: at midnight, so "every 7 minutes" would not be every 7 minutes.
EVERY_MINUTES: Final[tuple[int, ...]] = (5, 10, 15, 20, 30)
EVERY_HOURS: Final[tuple[int, ...]] = (1, 2, 3, 4, 6, 8, 12)
#: The cron number of a day -> its name, Monday first.
WEEKDAYS: Final[dict[int, str]] = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
    0: "Sunday",
}
_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])", re.ASCII)
_NUMBER = re.compile(r"[0-9]{1,2}", re.ASCII)
_STEP = re.compile(r"\*/([0-9]{1,2})", re.ASCII)


class CadenceError(ValueError):
    """The choices do not make a schedule. The text is for the person."""


@dataclass(frozen=True)
class CadenceChoice:
    """The schedule fields of the form, as sent. Only those of *repeat* count."""

    repeat: str = "custom"
    every_minutes: str = ""
    every_hours: str = ""
    minute: str = ""
    at: str = ""
    weekdays: Sequence[str] = ()
    month_day: str = ""
    cron_expr: str = ""


def _number(text: str, low: int, high: int, message: str) -> int:
    if not _NUMBER.fullmatch(text.strip()) or not low <= int(text) <= high:
        raise CadenceError(message)
    return int(text)


def _step(text: str, allowed: tuple[int, ...], unit: str) -> int:
    message = f"Pick how many {unit}: {', '.join(map(str, allowed))}."
    number = _number(text, allowed[0], allowed[-1], message)
    if number not in allowed:
        raise CadenceError(message)
    return number


def cron_of(choice: CadenceChoice) -> str:
    """The cron expression for *choice*. Raises :class:`CadenceError`."""
    if choice.repeat not in REPEATS:
        raise CadenceError("Pick how often it runs.")
    if choice.repeat == "custom":
        expr = " ".join(choice.cron_expr.split())
        if not expr:
            raise CadenceError("Enter a cron expression with 5 fields.")
        if not is_valid_cron_expr(expr):
            raise CadenceError("This is not a cron expression with 5 valid fields.")
        return expr
    if choice.repeat == "minutes":
        return f"*/{_step(choice.every_minutes, EVERY_MINUTES, 'minutes')} * * * *"
    if choice.repeat == "hours":
        every = _step(choice.every_hours, EVERY_HOURS, "hours")
        minute = _number(choice.minute, 0, 59, "Pick a minute from 0 to 59.")
        return f"{minute} {'*' if every == 1 else f'*/{every}'} * * *"
    at = _TIME.fullmatch(choice.at.strip())
    if at is None:
        raise CadenceError("Pick a time of day, for example 09:00.")
    time = f"{int(at[2])} {int(at[1])}"
    if choice.repeat == "days":
        return f"{time} * * *"
    if choice.repeat == "weeks":
        picked = {_number(day, 0, 6, "Pick the days from the list.") for day in choice.weekdays}
        if not picked:
            raise CadenceError("Pick at least one day of the week.")
        return f"{time} * * {','.join(map(str, sorted(picked)))}"
    day = _number(choice.month_day, 1, 31, "Pick a day of the month from 1 to 31.")
    return f"{time} {day} * *"


def next_runs(expr: str, timezone: str, now: datetime, count: int = 3) -> list[datetime]:
    """The next *count* runs in *timezone*. Raises :class:`CadenceError`."""
    try:
        zone = resolve_timezone(timezone)
    except (ValueError, OSError) as exc:  # a path such as "../x" is a plain ValueError
        raise CadenceError("MEHO does not know this time zone.") from exc
    runs: list[datetime] = []
    after = now
    for _ in range(count):
        try:
            after = next_fire_after(expr, after, timezone)
        except ValueError as exc:  # for example 31 February
            raise CadenceError("This schedule has no next run: the date never comes.") from exc
        runs.append(after.astimezone(zone))
    return runs


def _on_days(days: list[int]) -> str:
    ordered = [day for day in WEEKDAYS if day in days]
    if len(ordered) == len(WEEKDAYS):
        return "Every day"
    if ordered == [1, 2, 3, 4, 5]:
        return "Monday to Friday"
    *first, last = (WEEKDAYS[day] for day in ordered)
    return f"Every {', '.join(first)} and {last}" if first else f"Every {last}"


def _weekdays(field: str) -> list[int] | None:
    if field == "1-5":
        return [1, 2, 3, 4, 5]
    parts = field.split(",")
    if not all(re.fullmatch(r"[0-7]", part, re.ASCII) for part in parts):
        return None
    return [int(part) % 7 for part in parts]


def describe_cron(expr: str) -> str | None:
    """*expr* in words, or ``None`` for a shape that is not one of the known ones."""
    fields = expr.split()
    if len(fields) != 5 or not is_valid_cron_expr(expr):
        return None
    minute, hour, day, month, weekday = fields
    if month != "*":
        return None
    if day == weekday == "*" and not (_NUMBER.fullmatch(minute) and _NUMBER.fullmatch(hour)):
        return _short_cycle(minute, hour)
    if not (_NUMBER.fullmatch(minute) and _NUMBER.fullmatch(hour)):
        return None
    at = f"at {int(hour):02}:{int(minute):02}"
    if day == weekday == "*":
        return f"Every day {at}"
    if day == "*":
        days = _weekdays(weekday)
        return None if days is None else f"{_on_days(days)} {at}"
    if weekday == "*" and _NUMBER.fullmatch(day):
        return f"On day {int(day)} of the month {at}"
    return None


def _short_cycle(minute: str, hour: str) -> str | None:
    """Words for a schedule that runs more than once a day."""
    if hour == "*":
        if minute == "*":
            return "Every minute"
        step = _STEP.fullmatch(minute)
        if step and 60 % int(step[1]) == 0:
            return "Every minute" if int(step[1]) == 1 else f"Every {int(step[1])} minutes"
        return f"Every hour at :{int(minute):02}" if _NUMBER.fullmatch(minute) else None
    step = _STEP.fullmatch(hour)
    if step and _NUMBER.fullmatch(minute) and 24 % int(step[1]) == 0:
        every = "Every hour" if int(step[1]) == 1 else f"Every {int(step[1])} hours"
        return f"{every} at :{int(minute):02}"
    return None


def describe_interval(seconds: int) -> str:
    """A number of seconds between two runs, in words."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"Every {unit}" if count == 1 else f"Every {count} {unit}s"
    return f"Every {seconds} seconds"
