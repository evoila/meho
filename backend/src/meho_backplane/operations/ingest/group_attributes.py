# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Store the nine attributes of imported operations, one group at a time.

An imported operation has no attributes in code. A person confirms them per
group (:func:`confirm_group`), or a connector pack declares them in the
``attributes_overlay`` of its catalog row (:func:`apply_overlay`). The group
then records who confirmed it and when
(:attr:`~meho_backplane.db.models.OperationGroup.attributes_confirmed_by`,
:attr:`~meho_backplane.db.models.OperationGroup.attributes_confirmed_at`).

The credential class and the caller-address mark of an imported operation come
from the connector's code and its spec corrections (the floors). They are
stored in the op class and the parameter schema, which decisions read today.
So a confirmation never changes them: the answer for these two must be what
the floors set, and a different answer is refused with the op id.

No decision reads the two group columns.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest.declared_attributes import (
    AttributesOverlayEntry,
    DeclaredAttributes,
)

if TYPE_CHECKING:
    from meho_backplane.operations.attribute_rules import OperationFacts

# The rule table and the suggestion are imported inside the functions:
# ``attribute_rules`` imports the ingest package, whose import loads this
# module through the pipeline and the upsert.

__all__ = [
    "OP_CONFIRM_GROUP_ATTRIBUTES",
    "AttributesNotConfirmableError",
    "GroupConfirmation",
    "apply_overlay",
    "clear_attributes",
    "confirm_group",
    "facts_from_declared",
    "pack_confirmer",
    "refresh_group_marks",
    "unconfirm_group",
]


#: The audit op id of a confirmed group.
OP_CONFIRM_GROUP_ATTRIBUTES = "meho_connector_confirm_group_attributes"


@dataclass(frozen=True)
class GroupConfirmation:
    """What a confirmation stored: how many operations, by whom, when."""

    operations_confirmed: int
    confirmed_by: str
    confirmed_at: datetime


class AttributesNotConfirmableError(ValueError):
    """A confirmation or an overlay entry cannot be stored. Nothing is written."""

    def __init__(self, message: str, *, op_id: str | None = None) -> None:
        super().__init__(message)
        self.op_id = op_id


def pack_confirmer(product: str, version: str) -> str:
    """The ``attributes_confirmed_by`` value of a group a pack's catalog row confirmed."""
    return f"pack:{product}/{version}"


def facts_from_declared(declared: DeclaredAttributes) -> OperationFacts:
    """Turn a declared answer into :class:`OperationFacts`."""
    from meho_backplane.operations.attribute_rules import OperationFacts

    return OperationFacts(
        effect=declared.effect,
        credential=declared.credential,
        changes_rights=declared.changes_rights,
        caller_address=declared.caller_address,
        cannot_be_undone=declared.cannot_be_undone,
        runs_caller_code=declared.runs_caller_code,
        turns_off_safeguard=declared.turns_off_safeguard,
        interrupts_service=declared.interrupts_service,
        deletes=declared.deletes,
    )


def _check_floor_answer(row: EndpointDescriptor, facts: OperationFacts) -> None:
    from meho_backplane.operations.ingest.attribute_suggestion import floor_marks_of

    floors = floor_marks_of(row)
    if facts.credential != floors.credential or facts.caller_address != floors.caller_address:
        raise AttributesNotConfirmableError(
            f"operation {row.op_id!r}: the credential class and the caller-address mark come "
            "from the connector's code and its spec corrections, so the answer must be "
            f"credential={floors.credential!r}, caller_address={floors.caller_address!r}.",
            op_id=row.op_id,
        )


def _write_facts(row: EndpointDescriptor, facts: OperationFacts) -> None:
    row.effect = facts.effect
    row.changes_rights = facts.changes_rights
    row.cannot_be_undone = facts.cannot_be_undone
    row.runs_caller_code = facts.runs_caller_code
    row.turns_off_safeguard = facts.turns_off_safeguard
    row.interrupts_service = facts.interrupts_service
    row.deletes = facts.deletes


def clear_attributes(row: EndpointDescriptor) -> None:
    """Set the stored attributes of an imported row to "not declared"."""
    row.effect = None
    row.changes_rights = None
    row.cannot_be_undone = None
    row.runs_caller_code = None
    row.turns_off_safeguard = None
    row.interrupts_service = None
    row.deletes = None


def apply_overlay(
    row: EndpointDescriptor, overlay: Mapping[tuple[str, str], AttributesOverlayEntry]
) -> bool:
    """Store the attributes the overlay declares for *row*. True when it names the row.

    Raises :class:`AttributesNotConfirmableError` when the entry's credential
    class or caller-address mark is not what the floors of the row set.
    """
    entry = overlay.get(((row.method or "").upper(), row.path or ""))
    if entry is None:
        return False
    facts = facts_from_declared(entry)
    _check_floor_answer(row, facts)
    _write_facts(row, facts)
    return True


def _resolve_answers(
    rows: Sequence[EndpointDescriptor],
    answers: Mapping[str, DeclaredAttributes] | None,
) -> list[tuple[EndpointDescriptor, OperationFacts]]:
    """Pair each row with its answer. Refuse the whole request on any gap."""
    from meho_backplane.operations.ingest.attribute_suggestion import (
        floor_marks_of,
        suggest_attributes,
    )

    if answers is None:
        return [(row, suggest_attributes(row.method or "", floor_marks_of(row))) for row in rows]
    by_op_id = {row.op_id: row for row in rows}
    unknown = sorted(set(answers) - set(by_op_id))
    if unknown:
        raise AttributesNotConfirmableError(
            f"operation {unknown[0]!r} is not an imported operation of this group.",
            op_id=unknown[0],
        )
    missing = sorted(set(by_op_id) - set(answers))
    if missing:
        raise AttributesNotConfirmableError(
            f"operation {missing[0]!r} of this group has no answer. Send all nine attributes "
            "for every imported operation of the group.",
            op_id=missing[0],
        )
    paired = [(row, facts_from_declared(answers[row.op_id])) for row in rows]
    for row, facts in paired:
        _check_floor_answer(row, facts)
    return paired


async def _imported_rows(session: AsyncSession, group: OperationGroup) -> list[EndpointDescriptor]:
    stmt = (
        select(EndpointDescriptor)
        .where(
            EndpointDescriptor.group_id == group.id,
            EndpointDescriptor.source_kind == "ingested",
        )
        .order_by(EndpointDescriptor.op_id)
    )
    if group.tenant_id is None:
        stmt = stmt.where(EndpointDescriptor.tenant_id.is_(None))
    else:
        stmt = stmt.where(EndpointDescriptor.tenant_id == group.tenant_id)
    return list((await session.execute(stmt)).scalars())


async def confirm_group(
    session: AsyncSession,
    group: OperationGroup,
    *,
    confirmed_by: str,
    now: datetime,
    answers: Mapping[str, DeclaredAttributes] | None,
) -> int:
    """Store the nine attributes of every imported operation of *group*.

    *answers* ``None`` stores the suggestion of each operation. Otherwise it
    must hold one answer per imported operation of the group, by op id. Every
    check runs before the first write, so a refusal writes nothing. Returns
    the number of operations confirmed. The caller commits.
    """
    rows = await _imported_rows(session, group)
    if not rows:
        raise AttributesNotConfirmableError("the group has no imported operation to confirm.")
    for row, facts in _resolve_answers(rows, answers):
        _write_facts(row, facts)
    group.attributes_confirmed_by = confirmed_by
    group.attributes_confirmed_at = now
    await session.flush()
    return len(rows)


async def unconfirm_group(session: AsyncSession, group_id: UUID) -> None:
    """Clear the confirmation of the group *group_id*."""
    await session.execute(
        update(OperationGroup)
        .where(OperationGroup.id == group_id)
        .values(attributes_confirmed_by=None, attributes_confirmed_at=None)
    )


async def refresh_group_marks(
    session: AsyncSession,
    *,
    product: str,
    version: str,
    impl_id: str,
    tenant_id: UUID | None,
    overlay_keys: Iterable[tuple[str, str]],
    now: datetime,
) -> None:
    """Set the confirmation of each group of the connector after an import.

    A group with an imported operation that has no stored attributes is not
    confirmed. A group whose imported operations the pack's overlay names,
    every one of them, counts as confirmed by the pack. Every other group
    keeps its mark. The caller commits.
    """
    named = set(overlay_keys)
    groups_stmt = select(OperationGroup).where(
        OperationGroup.product == product,
        OperationGroup.version == version,
        OperationGroup.impl_id == impl_id,
    )
    groups_stmt = groups_stmt.where(
        OperationGroup.tenant_id.is_(None)
        if tenant_id is None
        else OperationGroup.tenant_id == tenant_id
    )
    for group in (await session.execute(groups_stmt)).scalars():
        rows = await _imported_rows(session, group)
        if not rows:
            continue
        if any(row.effect is None for row in rows):
            group.attributes_confirmed_by = None
            group.attributes_confirmed_at = None
        elif named and all(((row.method or "").upper(), row.path or "") in named for row in rows):
            confirmer = pack_confirmer(product, version)
            if group.attributes_confirmed_by != confirmer:
                group.attributes_confirmed_by = confirmer
                group.attributes_confirmed_at = now
    await session.flush()
