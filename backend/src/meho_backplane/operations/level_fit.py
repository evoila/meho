# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The risk level of a registered operation and the level the rule table gives.

At registration, MEHO reads the facts that an operation declares in its code
through :func:`~meho_backplane.operations.attribute_rules.facts_of` (the same
function that reads a stored row), and the rule table gives the lowest level
(:func:`~meho_backplane.operations.attribute_rules.lowest_level`).

* A **built-in** operation (its handler is in MEHO's own code and in no
  connector package) is left out when a fact is missing, when a read says yes
  to a change fact, when ``hard_to_undo`` does not agree with the facts, or
  when its level is below the table. The checks are in
  :data:`~meho_backplane.operations.typed_register._MARK_FIT_CHECKS`.
* Any **other** operation (a connector package, or code outside MEHO) is never
  left out by these checks. Its level moves up to the table's level, a fact it
  leaves out counts as the strictest case, and one warning names each fault.
* A level **above** the table registers as it is, with a warning. The
  optional ``level_reason`` says why.
* A built-in operation named in
  :mod:`~meho_backplane.operations.level_exceptions` may stay below the
  table for now (:func:`below_table_allowed`).

See ``docs/codebase/policy-classification.md``, "Registration checks the
level".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, NamedTuple

import structlog

from meho_backplane.connector_packages import connector_package_of
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import (
    LEVELS,
    Decision,
    OperationFacts,
    facts_of,
    lowest_level,
)
from meho_backplane.operations.level_exceptions import (
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DECLARED_FACTS",
    "Fit",
    "below_table_allowed",
    "fit_to_table",
    "hard_to_undo_disagreement",
    "is_built_in",
    "missing_facts",
    "read_says_yes",
    "registration_facts",
    "validate_level_reason",
]

_CORE_PREFIX: Final[str] = "meho_backplane."

#: The six facts every built-in operation declares in its code.
DECLARED_FACTS: Final[tuple[str, ...]] = (
    "effect",
    "deletes",
    "cannot_be_undone",
    "runs_caller_code",
    "turns_off_safeguard",
    "interrupts_service",
)

#: The facts a read (``effect="read"``) never says yes to.
_NOT_ON_A_READ: Final[tuple[str, ...]] = (
    "deletes",
    "cannot_be_undone",
    "interrupts_service",
    "turns_off_safeguard",
    "changes_rights",
)


class Fit(NamedTuple):
    """The level and approval mark an operation registers with, and the table's answer."""

    op_id: str
    level: str
    requires_approval: bool
    table: Decision
    built_in: bool


def is_built_in(handler_ref: str) -> bool:
    """Whether *handler_ref* is MEHO's own code: in the core package and in no connector package."""
    return handler_ref.startswith(_CORE_PREFIX) and connector_package_of(handler_ref) is None


def below_table_allowed(fit: Fit) -> bool:
    """Whether a built-in *fit* may stay below the table, by the lists of :mod:`level_exceptions`.

    An operation of ``NO_BLAST_RADIUS_PREVIEW_YET`` may only be ``dangerous``
    with ``requires_approval=True`` where the table gives ``destructive``.
    An operation of ``MOVES_WITH_SWITCH`` keeps its level.
    """
    if fit.op_id in MOVES_WITH_SWITCH:
        return True
    return (
        fit.op_id in NO_BLAST_RADIUS_PREVIEW_YET
        and fit.table.level == "destructive"
        and fit.level == "dangerous"
        and fit.requires_approval
    )


def validate_level_reason(op_id: str, level_reason: str | None) -> None:
    """Refuse a ``level_reason`` that is not one non-empty line of text."""
    if level_reason is None:
        return
    if not isinstance(level_reason, str) or not level_reason.strip() or "\n" in level_reason:
        raise ValueError(f"op {op_id!r}: level_reason must be one non-empty line of text")


def registration_facts(
    op_id: str,
    *,
    parameter_schema: Mapping[str, Any],
    changes_rights: bool,
    declared: Mapping[str, bool | str | None],
) -> OperationFacts:
    """The nine facts of an operation at registration, read like a stored row.

    *declared* holds the six facts of :data:`DECLARED_FACTS`. The row is
    never added to a session: it only feeds
    :func:`~meho_backplane.operations.attribute_rules.facts_of`, so a
    registration and a stored row give the same facts.
    """
    row = EndpointDescriptor(
        op_id=op_id,
        op_class=None,
        parameter_schema=dict(parameter_schema),
        changes_rights=changes_rights,
        **declared,
    )
    return facts_of(row)


def missing_facts(declared: Mapping[str, object]) -> list[str]:
    """The names of the six facts that *declared* leaves out."""
    return [name for name in DECLARED_FACTS if declared.get(name) is None]


def read_says_yes(facts: OperationFacts) -> list[str]:
    """The facts a read says yes to, though a read changes nothing."""
    if facts.effect != "read":
        return []
    return [name for name in _NOT_ON_A_READ if getattr(facts, name) is True]


def hard_to_undo_disagreement(hard_to_undo: str | None, facts: OperationFacts) -> str | None:
    """Why the ``hard_to_undo`` mark does not agree with the facts, or ``None``."""
    if hard_to_undo == "deletes" and not (facts.deletes and facts.cannot_be_undone):
        return "hard_to_undo='deletes' needs deletes=True and cannot_be_undone=True"
    if hard_to_undo == "overwrites" and not facts.cannot_be_undone:
        return "hard_to_undo='overwrites' needs cannot_be_undone=True"
    if hard_to_undo == "stops" and not (facts.interrupts_service or facts.changes_rights):
        return "hard_to_undo='stops' needs interrupts_service=True or changes_rights=True"
    return None


def fit_to_table(
    *,
    op_id: str,
    handler_ref: str,
    level: str,
    requires_approval: bool,
    facts: OperationFacts,
    declared: Mapping[str, object],
    hard_to_undo: str | None,
    level_reason: str | None,
) -> Fit:
    """Compare *level* with the table; move a non-built-in level up to it.

    A built-in operation keeps its level here: a level below the table
    leaves it out (:data:`~meho_backplane.operations.typed_register._MARK_FIT_CHECKS`).
    """
    table = lowest_level(facts)
    built_in = is_built_in(handler_ref)
    log = structlog.get_logger(__name__)
    rank, table_rank = LEVELS.index(level), LEVELS.index(table.level)
    if rank > table_rank:
        log.warning(
            "operation_level_above_table",
            op_id=op_id,
            level=level,
            table_level=table.level,
            rule=table.rule,
            level_reason=level_reason,
        )
    if built_in:
        return Fit(op_id, level, requires_approval, table, built_in=True)
    faults = [f"leaves out {name}" for name in missing_facts(declared)]
    faults += [f"a read says yes to {name}" for name in read_says_yes(facts)]
    if (disagreement := hard_to_undo_disagreement(hard_to_undo, facts)) is not None:
        faults.append(disagreement)
    if rank < table_rank:
        faults.append(f"level {level!r} is below the table")
        level = table.level
        requires_approval = requires_approval or level == "destructive"
    if faults:
        log.warning(
            "operation_level_set_by_table",
            op_id=op_id,
            level=level,
            table_level=table.level,
            rule=table.rule,
            reason="; ".join(faults),
        )
    return Fit(op_id, level, requires_approval, table, built_in=False)
