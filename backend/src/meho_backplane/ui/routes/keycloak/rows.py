# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The rows of a Keycloak list read, and whether they are all of them.

A list page must not say "none" when it does not know. Two answers look like an
empty list and are not one: a read that failed, and a long list, of which MEHO
stores the whole and answers with a sample and a handle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["ListRead", "read_rows"]


@dataclass(frozen=True, slots=True)
class ListRead:
    """What one list read gave."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    #: How many there are in all. ``None``: not known.
    total: int | None = None
    #: False when the read failed or gave no list.
    known: bool = False

    @property
    def is_part(self) -> bool:
        """There are more rows than :attr:`rows`, or there may be."""
        return self.known and (self.total is None or self.total > len(self.rows))


def _whole_number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def read_rows(envelope: Mapping[str, Any]) -> ListRead:
    """The rows of an answer of ``call_operation`` with a list in ``rows``."""
    if envelope.get("status") != "ok":
        return ListRead()
    handle = envelope.get("handle")
    if isinstance(handle, Mapping):
        sample = [dict(row) for row in handle.get("sample_rows") or [] if isinstance(row, Mapping)]
        return ListRead(sample, _whole_number(handle.get("total_rows")), known=True)
    result = envelope.get("result")
    if not isinstance(result, Mapping) or not isinstance(rows := result.get("rows"), list):
        return ListRead()
    kept = [dict(row) for row in rows if isinstance(row, Mapping)]
    # ``complete`` is false when the connector stopped before the last page.
    whole = result.get("complete") is not False and len(kept) == len(rows)
    return ListRead(kept, len(kept) if whole else None, known=True)
