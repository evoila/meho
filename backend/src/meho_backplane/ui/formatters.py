# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Turn stored values into the text a console page shows.

``templating.py`` registers :data:`FILTERS`, so every template has these as
Jinja filters. The macros in ``templates/_ui_kit.html`` use them.

* A missing value is a dash. A value that should be a time and is not one is
  the word "unknown", never a guess and never an error page.
* Every function gives plain text. Autoescape makes it safe for the page.
* A name the template got wrong still raises: the console runs Jinja's
  ``StrictUndefined``, and a filter must not hide that.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Final

from jinja2 import Undefined

from meho_backplane.db.timestamps import as_utc

__all__ = [
    "EMPTY",
    "FILTERS",
    "UNKNOWN",
    "copyable",
    "display_value",
    "format_ago",
    "format_utc",
    "humanize_relative",
    "short_id",
    "utc_iso",
]

#: Shown for a value that is not there.
EMPTY: Final[str] = "—"
#: Shown for a value that should be a time and cannot be read as one.
UNKNOWN: Final[str] = "unknown"

#: The name of the hash in front of a digest: ``sha256:9f86d0...``.
_HASH_NAME = re.compile(r"^sha(?:1|224|256|384|512):")


def _is_missing(value: object) -> bool:
    if isinstance(value, Undefined):
        str(value)  # StrictUndefined raises here and names the variable
    return value is None or (isinstance(value, str) and not value.strip())


def _read_time(value: object) -> datetime | None:
    """*value* as a UTC time, or ``None`` when it is not a point in time.

    A time without a zone is UTC (see :func:`as_utc`). Text must be ISO 8601
    with a time of day: a date alone is not a point in time.
    """
    try:
        if isinstance(value, str) and ":" in value:
            value = datetime.fromisoformat(value.strip())
        if isinstance(value, datetime):
            return as_utc(value).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return None


def format_utc(value: object, *, seconds: bool = False) -> str:
    """``2026-12-22 14:45 UTC``, with ``:26`` after the minutes for *seconds*."""
    if _is_missing(value):
        return EMPTY
    at = _read_time(value)
    if at is None:
        return UNKNOWN
    text = at.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds" if seconds else "minutes")
    return f"{text} UTC"


def utc_iso(value: object) -> str:
    """The exact time for a ``datetime`` attribute; empty when there is none."""
    at = None if _is_missing(value) else _read_time(value)
    return at.isoformat() if at is not None else ""


def humanize_relative(then: datetime, *, now: datetime) -> str:
    """Return a coarse "X ago" label for *then* relative to *now*.

    One-minute resolution; the exact instant stays available in the absolute
    timestamp. A future timestamp (clock skew) collapses to ``"just now"``
    rather than rendering a negative delta.

    A value without a time zone (SQLite) is the UTC it was written as.
    """
    then_utc = as_utc(then).astimezone(UTC)
    delta = int((as_utc(now) - then_utc).total_seconds())
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60} min ago"
    if delta < 86400:
        return f"{delta // 3600} h ago"
    if delta < 604800:
        return f"{delta // 86400} d ago"
    return then_utc.strftime("%Y-%m-%d")


def format_ago(value: object, *, now: datetime | None = None) -> str:
    """Give "3 min ago" for a past time and the UTC time for one still to come."""
    at = None if _is_missing(value) else _read_time(value)
    if at is None:
        return format_utc(value)
    current = as_utc(now) if now is not None else datetime.now(UTC)
    if (at - current).total_seconds() >= 60:
        return format_utc(at)
    return humanize_relative(at, now=current)


def display_value(value: object) -> str:
    """Any stored value as text for a cell, never as Python writes it.

    ``None`` and blank text are a dash, a boolean is ``true`` or ``false``, a
    list or a mapping is JSON. ``0`` stays ``0``.
    """
    if _is_missing(value):
        return EMPTY
    if isinstance(value, Enum):
        return display_value(value.value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return format_utc(value)
    if isinstance(value, (Mapping, list, tuple, AbstractSet)):
        return _json(value)
    return str(value)


def _json(value: object) -> str:
    """*value* as JSON, also with keys and values that JSON does not have.

    Two different keys with the same text both stay. A set has no order of
    its own, so its parts are sorted: the page is the same each time.
    """
    if isinstance(value, Enum):
        return _json(value.value)
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{_json_key(k)}: {_json(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(map(_json, value)) + "]"
    if isinstance(value, AbstractSet):
        return "[" + ", ".join(sorted(map(_json, value))) + "]"
    if value is None or isinstance(value, (str, int, float)):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(display_value(value), ensure_ascii=False)


def _json_key(key: object) -> str:
    text = _json(key)
    return text if text.startswith('"') else json.dumps(text, ensure_ascii=False)


def copyable(value: object) -> str:
    """The exact text a copy button copies; empty when *value* is no identifier."""
    if isinstance(value, Enum):
        return copyable(value.value)
    if _is_missing(value) or isinstance(value, bool):
        return ""
    return str(value)


def short_id(value: object, keep: int = 12) -> str:
    """The first *keep* characters of an identifier and "…" when more follow.

    The name of a hash (``sha256:``) comes on top of *keep*. At least one
    character stays.
    """
    if _is_missing(value):
        return EMPTY
    text = display_value(value)
    name = _HASH_NAME.match(text)
    end = max(keep, 1) + (name.end() if name else 0)
    return text if len(text) <= end else f"{text[:end]}…"


#: Filter name in a template -> function.
FILTERS: Final[dict[str, Callable[..., Any]]] = {
    "copyable": copyable,
    "display_value": display_value,
    "format_ago": format_ago,
    "format_utc": format_utc,
    "short_id": short_id,
    "utc_iso": utc_iso,
}
