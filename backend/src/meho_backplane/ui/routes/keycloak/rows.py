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

__all__ = ["ListRead", "read_rows", "realm_role_names"]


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
    """*value* when it can be a count of rows, else ``None``."""
    return value if type(value) is int and value >= 0 else None


def _of_mappings(rows: list[Any], total: int | None) -> ListRead:
    """*rows* without the ones of an unknown shape. *total*: how many there are, if known."""
    kept = [dict(row) for row in rows if isinstance(row, Mapping)]
    # A left-out row, or a total below what is here: the total is not known.
    if len(kept) != len(rows) or (total is not None and total < len(rows)):
        total = None
    return ListRead(kept, total, known=True)


def read_rows(envelope: Mapping[str, Any]) -> ListRead:
    """The rows of an answer of ``call_operation`` with a list in ``rows``."""
    if envelope.get("status") != "ok":
        return ListRead()
    result = envelope.get("result")
    # ``complete`` is false when the connector stopped before the last page. Then
    # a total counts only what was read. Anything but a bool is not an answer.
    complete = result.get("complete", True) if isinstance(result, Mapping) else True
    if type(complete) is not bool:
        return ListRead()
    handle = envelope.get("handle")
    if isinstance(handle, Mapping):
        sample = handle.get("sample_rows")
        if sample is None:
            sample = []
        if not isinstance(sample, list):
            return ListRead()
        return _of_mappings(sample, _whole_number(handle.get("total_rows")) if complete else None)
    if not isinstance(result, Mapping) or not isinstance(rows := result.get("rows"), list):
        return ListRead()
    return _of_mappings(rows, len(rows) if complete else None)


def realm_role_names(mappings: Mapping[str, Any] | None) -> tuple[list[str], str | None]:
    """The names of a user's realm roles, and why they are not known (else ``None``).

    One bad row makes the whole list unknown: a person who grants a role must
    not see a part of the roles as if it were all of them.
    """
    if mappings is None:
        return [], "the answer has no list of roles"
    if "realmMappings" not in mappings:
        # Keycloak leaves the key out for a user without a realm role.
        return [], None
    rows = mappings["realmMappings"]
    if not isinstance(rows, list):
        return [], "the answer has no list of roles"
    names: list[str] = []
    for row in rows:
        name = row.get("name") if isinstance(row, Mapping) else None
        if not isinstance(name, str) or not name.strip():
            return [], "the answer has a malformed role entry"
        names.append(name)
    return names, None
