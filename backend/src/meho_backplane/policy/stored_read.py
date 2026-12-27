# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tell whether MEHO reads every part of a stored policy.

Most readers of a stored policy use a default for a part they cannot read.
A plan or a form must not do that: it would show the default as the rule of
now. :func:`reads_back` is the one check for both.

The import of a whole file replaces the stored policy, so it also repairs one
that MEHO cannot read, whatever its JSON shape. :func:`readable_parts` gives
the plan the parts that MEHO reads, and says where the others are without
their values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from pydantic import ValidationError

from meho_backplane.policy.agent_rules import rules_are_readable
from meho_backplane.policy.approvals_part import not_readable_in
from meho_backplane.policy.classification import Scope, entries_from_document
from meho_backplane.policy.document import (
    GROUP_KINDS,
    POLICY_PARTS,
    POLICY_VERSION,
    PolicyFile,
    canonical_sha256,
    document_of,
)

__all__ = [
    "StoredParts",
    "approvals_not_readable",
    "readable_parts",
    "reads_back",
    "same_meaning",
]

#: The parts that are lists of entries, each read on its own.
_LIST_PARTS: Final[frozenset[str]] = frozenset({"classifications", "routing", "bindings"})

#: The part that belongs only to the policy of the other scope, also when it is empty.
_FOREIGN_PART: Final[dict[Scope, str]] = {"install": "agents", "tenant": "limits"}

#: Group kinds that an older version stored. A file cannot name them now, but
#: MEHO knows them, so a stored entry with one is shown as written.
_RETIRED_KINDS: Final[tuple[str, ...]] = ("SA-Operators", "Approvers")

#: How many places a warning names.
_MAX_PLACES: Final[int] = 10


@dataclass(frozen=True)
class StoredParts:
    """What MEHO reads of a stored policy, and where it cannot read it."""

    #: The stored policy with only the parts and entries that MEHO reads.
    document: dict[str, Any]
    #: What MEHO cannot read, in words. Never a stored value or a stored key.
    not_read: str = ""
    #: What MEHO cannot read may have held a rule or a limit that decides calls.
    #: An unreadable ``approvals`` part is not counted: the gate knows it.
    hides_rules: bool = False


def reads_back(scope: Scope, stored: Any) -> bool:
    """True when MEHO reads every part of the *stored* policy of *scope*.

    The model of the file keeps a wrong agent rule as written, so the rules
    are checked on their own. The install's policy never holds ``agents``,
    and the policy of a tenant never holds ``limits``.
    """
    if not isinstance(stored, dict):
        return False
    if _FOREIGN_PART[scope] in stored or (scope == "install" and not stored):
        return False
    try:
        model = PolicyFile.model_validate({"policy": POLICY_VERSION, **stored})
    except ValidationError:
        return False
    return (
        rules_are_readable(stored)
        and not approvals_not_readable(scope, stored)
        and same_meaning(document_of(model), stored)
    )


def readable_parts(scope: Scope, stored: Any) -> StoredParts:
    """The parts of the *stored* policy of *scope* that MEHO reads, whatever its shape."""
    if not isinstance(stored, dict) or (scope == "install" and not stored):
        return StoredParts({}, "it", hides_rules=True)
    document: dict[str, Any] = {}
    places: list[str] = []
    for key in sorted(POLICY_PARTS & stored.keys()):
        value = stored[key]
        if key in _LIST_PARTS and isinstance(value, list):
            read = [_part_is_readable(scope, key, [_kinds_of_today(entry)]) for entry in value]
            document[key] = [entry for entry, ok in zip(value, read, strict=True) if ok]
            places.extend(f"`{key}[{index}]`" for index, ok in enumerate(read) if not ok)
        elif _part_is_readable(scope, key, value):
            document[key] = value
        else:
            places.append(f"`{key}`")
    unknown = bool(stored.keys() - POLICY_PARTS)
    if unknown:
        places.insert(0, "a part with a name that MEHO does not know")
    hides_rules = unknown or "`limits`" in places or "`agents`" in places
    if len(places) > _MAX_PLACES:
        places = [*places[:_MAX_PLACES], f"{len(places) - _MAX_PLACES} more"]
    return StoredParts(document, ", ".join(places), hides_rules=hides_rules)


def _kinds_of_today(entry: Any) -> Any:
    """*entry* with a kind of today for each retired group kind, for the check only."""
    if not isinstance(entry, dict):
        return entry
    today = dict(entry)
    if today.get("kind") in _RETIRED_KINDS:
        today["kind"] = GROUP_KINDS[0]
    approvers = today.get("approvers")
    if isinstance(approvers, list) and any(kind in _RETIRED_KINDS for kind in approvers):
        kept = [kind for kind in approvers if kind not in _RETIRED_KINDS]
        today["approvers"] = kept or [GROUP_KINDS[0]]
    return today


def _part_is_readable(scope: Scope, key: str, value: Any) -> bool:
    """True when MEHO reads the part *key* with *value* in a stored policy of *scope*."""
    part = {key: value}
    if key == _FOREIGN_PART[scope] or (key == "agents" and not rules_are_readable(part)):
        return False
    try:
        PolicyFile.model_validate({"policy": POLICY_VERSION, **part})
        if key == "classifications":
            entries_from_document(part, scope=scope)
    except ValueError:
        return False
    return key != "approvals" or not approvals_not_readable(scope, part)


def approvals_not_readable(scope: Scope, stored: Any) -> bool:
    """True when the stored approvals part of *scope* cannot be read."""
    pair = (stored, None) if scope == "install" else (None, stored)
    return bool(not_readable_in(*pair))


def same_meaning(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """True when both policies have the same canonical form."""
    return canonical_sha256(left) == canonical_sha256(right)
