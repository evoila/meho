# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for :func:`meho_backplane.db.timestamps.as_utc`.

SQLite returns ``DateTime(timezone=True)`` columns naive, PostgreSQL returns
them aware. The helper attaches UTC to a naive value and returns everything
else unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from meho_backplane.db.timestamps import as_utc


def test_naive_value_gets_utc_and_keeps_its_wall_clock() -> None:
    """A naive datetime (the SQLite shape) gets UTC; date and time do not move."""
    naive = datetime(2026, 6, 18, 12, 30, 45, 123456)
    aware = as_utc(naive)
    assert aware.tzinfo is UTC
    assert aware.replace(tzinfo=None) == naive


def test_aware_value_is_returned_as_the_same_object() -> None:
    """An aware datetime comes back unchanged, not converted to UTC."""
    plus_two = datetime(2026, 6, 18, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    assert as_utc(plus_two) is plus_two
    utc = datetime(2026, 6, 18, 12, 0, tzinfo=UTC)
    assert as_utc(utc) is utc


def test_none_stays_none() -> None:
    """``None`` (a column with no value) stays ``None``."""
    assert as_utc(None) is None
