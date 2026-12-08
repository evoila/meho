# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read a ``DateTime(timezone=True)`` value the same way on every database.

PostgreSQL returns these columns timezone-aware. SQLite (the dev and test
driver, ``aiosqlite``) stores no offset and returns them naive. Every write
uses ``datetime.now(UTC)``, so a naive value is UTC. :func:`as_utc` attaches
UTC to such a value, so date arithmetic against an aware "now" and a printed
"UTC" work on both databases.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import overload

__all__ = ["as_utc"]


@overload
def as_utc(value: datetime) -> datetime:
    """A datetime in gives a datetime out."""


@overload
def as_utc(value: None) -> None:
    """``None`` in gives ``None`` out."""


def as_utc(value: datetime | None) -> datetime | None:
    """Attach UTC to a naive value (SQLite); return an aware one unchanged.

    An aware value is returned as it is, not converted with
    :meth:`~datetime.datetime.astimezone`. ``None`` stays ``None``.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)
