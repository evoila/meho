# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The time of each entry in a log read, so the key rules read entries oldest first.

A private key printed to a log is one entry per line: a ``BEGIN`` line,
the body lines and an ``END`` line, in time order. Some log reads return
the newest entry first (Loki's default ``direction=backward``). In that
order the ``END`` line comes before the ``BEGIN`` line, and the key
rules cannot see the block.

So an operation whose answer holds log entries says where the time of
each entry is: a field name for an entry that is an object, a position
for an entry that is a list (Loki's ``[time, line]`` pairs). The
redaction engine then joins the entries for the two key rules in time
order, oldest first, and writes each entry back at its place in the
answer (:func:`meho_backplane.redaction.engine.redact`).

A connector declares this at import, so the server knows it before the
first call::

    from meho_backplane.redaction.entry_time import declare_entry_time

    declare_entry_time(0, ("example.logs.query",))
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from itertools import pairwise
from typing import Final

__all__ = [
    "declare_entry_time",
    "entry_time_key",
    "tie_order",
    "time_order",
]

#: The field name or position of the entry time, per op id.
_TIME_KEYS: Final[dict[str, str | int]] = {}


def declare_entry_time(key: str | int, op_ids: Iterable[str]) -> None:
    """Say that each entry in a list of the answers of *op_ids* holds its time at *key*."""
    for op_id in op_ids:
        _TIME_KEYS[op_id] = key


def entry_time_key(op: str | None) -> str | int | None:
    """Return the declared time key of *op*, or ``None`` when it declares none."""
    if op is None:
        return None
    return _TIME_KEYS.get(op)


def time_order(items: Sequence[object], key: object) -> list[int] | None:
    """Return the indexes of *items* oldest first, or ``None`` to keep the list order.

    A time is a whole number, a decimal number, or a text of digits (Loki
    gives nanoseconds as text). When an entry has no such time (an entry
    that is not an object has none), or a text of digits too long to read
    as a number, the list order is kept. A
    list that goes from newest to oldest is reversed, so entries with the
    same time keep their order relative to the others; any other order is
    sorted by time, and entries with the same time keep the list order.
    """
    times = _times(items, key)
    if times is None:
        return None
    pairs = list(pairwise(times))
    if all(earlier <= later for earlier, later in pairs):
        return None
    if all(earlier >= later for earlier, later in pairs):
        return list(range(len(items) - 1, -1, -1))
    return sorted(range(len(items)), key=times.__getitem__)


def tie_order(
    items: Sequence[object], key: object, order: list[int] | None
) -> tuple[list[int], frozenset[int]] | None:
    """Return *order* with each run of entries of one time turned round, and those entries.

    Entries with the same time can come in either order: the time does not
    say which one is older. *order* (:func:`time_order`, ``None`` for the
    list order) reads them one way; the key rules also read them the other
    way, and hide what either way finds in these entries. Returns ``None``
    when no two neighbours in *order* have the same time, or an entry has
    no time.
    """
    times = _times(items, key)
    if times is None:
        return None
    first = list(range(len(items))) if order is None else order
    turned: list[int] = []
    tied: set[int] = set()
    run: list[int] = []
    for index in [*first, None]:
        if run and (index is None or times[run[-1]] != times[index]):
            turned.extend(reversed(run))
            if len(run) > 1:
                tied.update(run)
            run = []
        if index is not None:
            run.append(index)
    return (turned, frozenset(tied)) if tied else None


def _times(items: Sequence[object], key: object) -> list[int | float] | None:
    """The time of each entry of *items*, or ``None`` when one has no time."""
    times: list[int | float] = []
    for item in items:
        value = item.get(key) if isinstance(item, Mapping) else None
        if isinstance(value, str) and value.isascii() and value.isdigit():
            try:
                times.append(int(value))
            except ValueError:  # more digits than Python reads as a whole number
                return None
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            times.append(value)
        else:
            return None
    return times
