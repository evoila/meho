# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of one operation in one tenant.

:func:`level_in_force` is pure: it reads only what it gets. No database, no
setting. No decision of MEHO calls it in this version.

The order:

1. The code level of the row. For an operation imported from an API file
   (``source_kind == "ingested"``) it is the higher of two levels: the level
   of the rule table on the stored facts
   (:func:`~meho_backplane.operations.attribute_rules.lowest_level`), and the
   stored level of the row. So the stored facts can raise the level, never
   lower it. An empty ``changes_rights`` of such a row counts as not
   declared. A stored level that is not one of the four counts as
   ``destructive``, for every row.

   A typed or multi-step row (every other ``source_kind``) that is stored
   below ``destructive`` and declares ``cannot_be_undone=True`` is
   ``destructive`` (``cannot_be_undone``).

   The stored level is a floor. Such a row, or an imported operation whose
   stored level is below ``destructive`` and whose facts raise it to
   ``destructive``, is ``dangerous`` instead when it has no preview that
   gives the "what else is affected" block (*has_preview* false), and every
   call of it waits for a person (:attr:`LevelInForce.always_waits`). The
   reason is ``imported_no_preview`` for an imported row and
   ``no_blast_radius_preview`` for the others. MEHO refuses a
   ``destructive`` call with no such block, so the call would never run.
   With the block it stays ``destructive``. A row stored as ``destructive``
   stays ``destructive``, with or without the block. The fact comes from the
   code that registers the preview
   (:func:`~meho_backplane.operations._preview.has_blast_radius_preview`),
   never from the input of a call.
2. Each raise of the install and of the tenant. A raise never lowers. An
   override that turns approval off changes nothing.
3. For a multi-step operation, the level in force of each declared step,
   worked out with the high-risk mark of the target the step runs on
   (:attr:`Step.high_risk`) and the step's own preview fact
   (:attr:`Step.has_preview`). A step that runs on the parent's target takes
   the parent's *high_risk*. When every call of a step waits for a
   person, every call of the operation waits too (``step_always_waits``).
4. The highest level wins. A level that is not one of the four counts as
   ``destructive``, and so does a declared step with no stored row.
5. The high-risk raise. On a high-risk target (*high_risk*), and for every
   operation of MEHO itself (its connector is in
   :data:`~meho_backplane.policy.meho_itself.MEHO_OWN_CONNECTORS`), an
   operation that changes rights, or that stores or makes a credential
   (``credential`` is ``write`` or ``mint``), is ``destructive``. A
   ``changes_rights`` that is not declared counts as yes. A ``credential``
   that is not declared comes from the op class of the row, as for an
   imported operation: a typed or multi-step row that declares nothing gets
   the raise its op class gives. Every other operation
   keeps its level, and the raise never lowers.

Two other parts of the policy read ``changes_rights`` too: the fixed rules
(``fixed_rules.py``, with the switch ``CUSTOM_POLICY`` on) and the rules for
personal agents (``agent_rules.py``). This function reads it as well, with
``credential``, to give the level.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from meho_backplane.operations.attribute_rules import (
    LEVELS,
    class_credential,
    facts_of,
    lowest_level,
)
from meho_backplane.operations.ingest.schemas import SafetyLevel
from meho_backplane.policy.meho_itself import MEHO_OWN_CONNECTORS

if TYPE_CHECKING:
    from uuid import UUID

    from meho_backplane.db.models import EndpointDescriptor

__all__ = ["LevelInForce", "Override", "Step", "level_in_force"]


class Override(Protocol):
    """What the level reads of a stored override: its scope and its level."""

    @property
    def tenant_id(self) -> UUID | None: ...

    @property
    def safety_level(self) -> str | None: ...


@dataclass(frozen=True)
class Step:
    """One declared step of a multi-step operation.

    Its row, its overrides, and its own declared steps, in the same form as
    the *steps* argument of :func:`level_in_force`. *has_preview* is the
    *has_preview* argument for the step's own row. *high_risk* is the
    high-risk mark of the target the step runs on; ``None`` when the step
    runs on the parent's target, and then it takes the parent's mark.
    """

    row: EndpointDescriptor
    overrides: Sequence[Override] = ()
    steps: Mapping[str, Step | None] | None = None
    has_preview: bool = True
    high_risk: bool | None = None


@dataclass(frozen=True)
class LevelInForce:
    """The level in force, and the short ids of the rules that set it.

    *always_waits* is true when every call waits for a person, also when a
    cell or a cover would let it run (``imported_no_preview``,
    ``no_blast_radius_preview``, ``step_always_waits``).
    """

    level: SafetyLevel
    reasons: tuple[str, ...]
    always_waits: bool = False


def _known(level: str | None) -> SafetyLevel | None:
    return level if level in LEVELS else None


def _code_level(row: EndpointDescriptor) -> tuple[SafetyLevel, str]:
    stored = _known(row.safety_level)
    if stored is None:
        return "destructive", "unknown_is_destructive"
    if row.source_kind != "ingested":
        if stored != "destructive" and row.cannot_be_undone is True:
            return "destructive", "cannot_be_undone"
        return stored, "code_level"
    facts = replace(facts_of(row), changes_rights=row.changes_rights)
    by_table = lowest_level(facts).level
    if LEVELS.index(stored) > LEVELS.index(by_table):
        return stored, "imported_stored_level"
    return by_table, "imported_by_table"


def _high_risk_reason(row: EndpointDescriptor, *, high_risk: bool) -> str | None:
    """``inside_meho`` or ``high_risk_target`` when the high-risk raise reaches *row*."""
    if f"{row.impl_id}-{row.version}" in MEHO_OWN_CONNECTORS:
        reason = "inside_meho"
    elif high_risk:
        reason = "high_risk_target"
    else:
        return None
    if row.changes_rights is not False or _credential(row) in ("write", "mint"):
        return reason
    return None


def _raised_by_overrides(
    level: SafetyLevel, reasons: list[str], overrides: Sequence[Override]
) -> SafetyLevel:
    """*level* after each raise of *overrides*; adds the reason of each raise to *reasons*."""
    for override in overrides:
        raised = override.safety_level
        if raised is None:
            continue
        known = _known(raised)
        if known is None:
            raised_to: SafetyLevel = "destructive"
            name = "unknown_is_destructive"
        else:
            raised_to = known
            name = "raised_by_install" if override.tenant_id is None else "raised_by_tenant"
        if LEVELS.index(raised_to) > LEVELS.index(level):
            level = raised_to
            reasons.append(name)
    return level


def _credential(row: EndpointDescriptor) -> str:
    """The declared credential kind of *row*; its op class gives it when not declared."""
    declared = facts_of(row).credential
    return class_credential(row) if declared is None else declared


def level_in_force(
    row: EndpointDescriptor,
    *,
    high_risk: bool,
    overrides: Sequence[Override] = (),
    steps: Mapping[str, Step | None] | None = None,
    has_preview: bool = True,
) -> LevelInForce:
    """The level in force of *row*, with its overrides and its declared steps.

    *high_risk* is true when the call runs on a high-risk target. It has no
    default: every caller must say it. *overrides* are the stored overrides
    that reach the row (``tenant_id`` ``None`` is the install's). *steps*
    maps each declared step's op id to its row in the tenant, or to ``None``
    when the tenant has no row for it. *has_preview* is false when *row* has
    no preview that gives the "what else is affected" block; it counts only
    for a row whose stored level is below ``destructive`` and that the code
    level raised to ``destructive``. A step uses its own
    :attr:`Step.has_preview`, and the mark of its own target
    (:attr:`Step.high_risk`) when it runs on another target.
    """
    return _answer(row, high_risk, overrides, steps, has_preview)


def _answer(
    row: EndpointDescriptor,
    high_risk: bool,
    overrides: Sequence[Override],
    steps: Mapping[str, Step | None] | None,
    has_preview: bool,
) -> LevelInForce:
    level, reason = _code_level(row)
    reasons = [reason]
    always_waits = False
    raised_by_code = reason == "cannot_be_undone" or (
        reason == "imported_by_table" and row.safety_level != "destructive"
    )
    if level == "destructive" and raised_by_code and not has_preview:
        level, always_waits = "dangerous", True
        reasons.append(
            "imported_no_preview" if row.source_kind == "ingested" else "no_blast_radius_preview"
        )
    level = _raised_by_overrides(level, reasons, overrides)
    for op_id, step in sorted((steps or {}).items()):
        step_answer = (
            LevelInForce("destructive", ("unknown_is_destructive",))
            if step is None
            else _answer(
                step.row,
                high_risk if step.high_risk is None else step.high_risk,
                step.overrides,
                step.steps,
                step.has_preview,
            )
        )
        if LEVELS.index(step_answer.level) > LEVELS.index(level):
            level = step_answer.level
            reasons.append(f"highest_step:{op_id}")
            if step is None:
                reasons.append("unknown_is_destructive")
        if step_answer.always_waits and not always_waits:
            always_waits = True
            reasons.append(f"step_always_waits:{op_id}")
    raised_by = _high_risk_reason(row, high_risk=high_risk)
    if raised_by is not None and level != "destructive":
        level = "destructive"
        reasons.append(raised_by)
    return LevelInForce(level, tuple(reasons), always_waits)
