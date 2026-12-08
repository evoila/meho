# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The line of the approval card that says why a risk level was raised.

The card stores two levels (``stamp_card_levels`` in
``operations/dispatcher.py``): ``safety_level`` is the level in force of the
call, and ``registered_level`` is the level of the operation's own row. The
level was raised when the first is above the second. A card with only one
of the two levels (made before the two keys) shows no line.

Why the level was raised is what the policy decision recorded when the call
was made. The decision writes the ids of the rules that set the level into
the wait reason, and the audit row of the request keeps that text
(:func:`~meho_backplane.operations.decide_call.recorded_level_reasons`).
The card shows the line of the recorded reason. It never works the reason
out a second time, so the card and the audit row always name the same one.

:func:`read_recorded_reasons` reads the record for the raised rows of one
render, in one statement, and keeps it next to each row.
:func:`raised_line` then gives the line. Every approvals page calls the
first through ``operations_for`` in ``render.py``, before it builds the
card. A row whose record was not read shows no line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from weakref import WeakKeyDictionary

from sqlalchemy import select

from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.operations.decide_call import recorded_level_reasons

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["RAISED_LINES", "raised_line", "read_recorded_reasons"]

#: The line of the card for each recorded reason that can raise a level. The
#: ids are the reasons of the level in force (``policy/level.py``).
RAISED_LINES: Final[dict[str, str]] = {
    "high_risk_target": "Raised: the target is high risk",
    "inside_meho": "Raised: inside MEHO",
    "cannot_be_undone": "Raised: the call cannot be undone",
    "imported_by_table": "Raised: by what the operation does",
    "highest_step": "Raised: a step of the operation has a higher level",
    "unknown_is_destructive": "Raised: MEHO does not know the level",
}

#: The recorded reasons of each row a render read, for as long as the row lives.
_RECORDED: WeakKeyDictionary[ApprovalRequest, tuple[str, ...]] = WeakKeyDictionary()


def _raised(proposed_effect: Mapping[str, Any] | None) -> bool:
    """True when the level in force on the card is above the level of the operation's row."""
    effect = proposed_effect or {}
    in_force, registered = effect.get("safety_level"), effect.get("registered_level")
    if in_force not in LEVELS or registered not in LEVELS:
        return False
    return LEVELS.index(in_force) > LEVELS.index(registered)


async def read_recorded_reasons(
    session: AsyncSession, *, tenant_id: uuid.UUID, rows: Sequence[ApprovalRequest]
) -> None:
    """Read why the level of each raised row of *rows* was raised, for :func:`raised_line`.

    One statement for all raised rows; none when no row was raised.
    """
    raised = [
        row
        for row in rows
        if row.request_audit_id is not None
        and row not in _RECORDED
        and _raised(row.proposed_effect)
    ]
    if not raised:
        return
    found = await session.execute(
        select(AuditLog.id, AuditLog.payload).where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.id.in_([row.request_audit_id for row in raised]),
        )
    )
    payloads: dict[Any, Any] = {record[0]: record[1] for record in found.all()}
    for row in raised:
        payload = payloads.get(row.request_audit_id)
        wait_reason = payload.get("wait_reason") if isinstance(payload, dict) else None
        _RECORDED[row] = recorded_level_reasons(wait_reason if isinstance(wait_reason, str) else "")


def raised_line(row: ApprovalRequest) -> str | None:
    """The card line for the recorded reason of *row*, or ``None``.

    ``None`` when the level was not raised, when the record was not read, and
    when it names no reason with a line. The last recorded reason with a
    line is the one that set the level.
    """
    if not _raised(row.proposed_effect):
        return None
    for reason in reversed(_RECORDED.get(row, ())):
        line = RAISED_LINES.get(reason.partition(":")[0])
        if line is not None:
            return line
    return None
