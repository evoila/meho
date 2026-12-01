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
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import write_audit_row
from meho_backplane.operations.ingest.declared_attributes import (
    AttributesOverlayEntry,
    DeclaredAttributes,
)

if TYPE_CHECKING:
    from meho_backplane.operations.attribute_rules import OperationFacts

# The rule table and the suggestion are imported inside the functions:
# ``attribute_rules`` imports the ingest package, whose import loads this
# module through the pipeline and the upsert.

_log = structlog.get_logger(__name__)

__all__ = [
    "OP_CONFIRM_GROUP_ATTRIBUTES",
    "OP_IMPORT_CHANGED_CONFIRMED_ANSWERS",
    "AnswerChange",
    "AttributesNotConfirmableError",
    "ConfirmNeedsTenantAdminError",
    "GroupConfirmation",
    "apply_overlay",
    "clear_attributes",
    "clear_marks_of_changed_answers",
    "confirm_group",
    "facts_from_declared",
    "overlay_answer_changes",
    "pack_confirmer",
    "refresh_group_marks",
    "unconfirm_group",
]


#: The audit op id of a confirmed group.
OP_CONFIRM_GROUP_ATTRIBUTES = "meho_connector_confirm_group_attributes"

#: The audit op id of an import that changed a person's confirmed answers.
OP_IMPORT_CHANGED_CONFIRMED_ANSWERS = "meho_connector_import_changed_confirmed_answers"


@dataclass(frozen=True)
class GroupConfirmation:
    """What a confirmation stored: how many operations, by whom, when."""

    operations_confirmed: int
    confirmed_by: str
    confirmed_at: datetime


@dataclass(frozen=True)
class AnswerChange:
    """One stored answer of an imported row that the pack's overlay changed at import."""

    group_id: UUID
    op_id: str
    fact: str
    value_before: object
    value_after: object


class AttributesNotConfirmableError(ValueError):
    """A confirmation or an overlay entry cannot be stored. Nothing is written."""

    def __init__(self, message: str, *, op_id: str | None = None) -> None:
        super().__init__(message)
        self.op_id = op_id


class ConfirmNeedsTenantAdminError(Exception):
    """A person who is not an Admin of the tenant tried to confirm a group of a tenant import."""

    def __init__(self) -> None:
        super().__init__(
            "confirming a group of a tenant import needs the Admin role in that tenant."
        )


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


def _facts_values(facts: OperationFacts) -> dict[str, object]:
    return {
        "effect": facts.effect,
        "changes_rights": facts.changes_rights,
        "cannot_be_undone": facts.cannot_be_undone,
        "runs_caller_code": facts.runs_caller_code,
        "turns_off_safeguard": facts.turns_off_safeguard,
        "interrupts_service": facts.interrupts_service,
        "deletes": facts.deletes,
    }


def _write_facts(row: EndpointDescriptor, facts: OperationFacts) -> None:
    for name, value in _facts_values(facts).items():
        setattr(row, name, value)


def clear_attributes(row: EndpointDescriptor) -> None:
    """Set the stored attributes of an imported row to "not declared"."""
    row.effect = None
    row.changes_rights = None
    row.cannot_be_undone = None
    row.runs_caller_code = None
    row.turns_off_safeguard = None
    row.interrupts_service = None
    row.deletes = None


_STORED_ANSWERS = (
    "effect",
    "changes_rights",
    "cannot_be_undone",
    "runs_caller_code",
    "turns_off_safeguard",
    "interrupts_service",
    "deletes",
)


def overlay_answer_changes(
    row: EndpointDescriptor, overlay: Mapping[tuple[str, str], AttributesOverlayEntry]
) -> tuple[bool, list[AnswerChange]]:
    """Apply the overlay to *row* and list each stored answer it changed.

    Returns ``(named, changes)``: *named* is True when the overlay names the
    row. A row with no group gives no change to report.
    """
    before = {name: getattr(row, name) for name in _STORED_ANSWERS}
    named = apply_overlay(row, overlay)
    if not named or row.group_id is None:
        return named, []
    changes = [
        AnswerChange(
            group_id=row.group_id,
            op_id=row.op_id,
            fact=name,
            value_before=before[name],
            value_after=getattr(row, name),
        )
        for name in _STORED_ANSWERS
        if getattr(row, name) != before[name]
    ]
    return named, changes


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


async def _imported_rows(
    session: AsyncSession, group: OperationGroup, *, fresh: bool = False
) -> list[EndpointDescriptor]:
    """The imported rows of *group*. *fresh* reads their stored values again."""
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
    if fresh:
        stmt = stmt.execution_options(populate_existing=True)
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

    Two confirmations of one group never mix: the group row is locked
    first, and each row gets all of its attributes written, also the ones
    that did not change. So the group holds one person's answers.
    """
    await session.execute(
        select(OperationGroup.id).where(OperationGroup.id == group.id).with_for_update()
    )
    rows = await _imported_rows(session, group, fresh=True)
    if not rows:
        raise AttributesNotConfirmableError("the group has no imported operation to confirm.")
    for row, facts in _resolve_answers(rows, answers):
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.id == row.id)
            .values(**_facts_values(facts))
        )
    await session.execute(
        update(OperationGroup)
        .where(OperationGroup.id == group.id)
        .values(attributes_confirmed_by=confirmed_by, attributes_confirmed_at=now)
    )
    return len(rows)


async def unconfirm_group(session: AsyncSession, group_id: UUID) -> None:
    """Clear the confirmation of the group *group_id*."""
    await session.execute(
        update(OperationGroup)
        .where(OperationGroup.id == group_id)
        .values(attributes_confirmed_by=None, attributes_confirmed_at=None)
    )


async def clear_marks_of_changed_answers(
    session: AsyncSession,
    changes: Sequence[AnswerChange],
    *,
    connector_id: str,
    pack_confirmer_id: str,
    operator_sub: str | None,
    operator_tenant_id: UUID | None,
) -> None:
    """Clear the mark of each group whose confirmed answers the import changed.

    A group names a person only for answers that this person gave. So when
    the pack's overlay changed a stored answer of a group that a person
    confirmed, the group loses its mark and waits for a new confirmation.
    A group the same pack confirmed keeps its mark: the answers are still
    the pack's. One audit row per cleared group names each changed row and
    fact, with the value before and after, in the import's transaction.
    The audit row needs the importing operator; without one, the mark is
    still cleared and the change is logged. The caller commits.
    """
    by_group: dict[UUID, list[AnswerChange]] = {}
    for change in changes:
        by_group.setdefault(change.group_id, []).append(change)
    if not by_group:
        return
    marks = await session.execute(
        select(
            OperationGroup.id, OperationGroup.group_key, OperationGroup.attributes_confirmed_by
        ).where(OperationGroup.id.in_(by_group))
    )
    for group_id, group_key, confirmed_by in marks.all():
        if confirmed_by is None or confirmed_by == pack_confirmer_id:
            continue
        await unconfirm_group(session, group_id)
        changed = [
            {
                "op_id": c.op_id,
                "fact": c.fact,
                "value_before": c.value_before,
                "value_after": c.value_after,
            }
            for c in by_group[group_id]
        ]
        _log.warning(
            "ingest_cleared_confirmed_group_mark",
            connector_id=connector_id,
            group_key=group_key,
            changed_count=len(changed),
        )
        if operator_sub is None or operator_tenant_id is None:
            continue
        await write_audit_row(
            session,
            operator_sub=operator_sub,
            operator_tenant_id=operator_tenant_id,
            op_id=OP_IMPORT_CHANGED_CONFIRMED_ANSWERS,
            payload={
                "connector_id": connector_id,
                "group_id": str(group_id),
                "group_key": group_key,
                "cleared_confirmed_by": confirmed_by,
                "mark_cleared": True,
                "changes": changed,
            },
        )


def _added_after(rows: Sequence[EndpointDescriptor], confirmed_at: datetime | None) -> bool:
    """True when one of *rows* was added after *confirmed_at*."""
    if confirmed_at is None:
        return False
    return any(_utc(row.created_at) > _utc(confirmed_at) for row in rows)


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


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

    A group whose imported operations the pack's overlay names, every one
    of them, counts as confirmed by the pack. Otherwise a group is not
    confirmed when one of its imported operations has no stored attributes,
    or was added after the group was confirmed (nobody reviewed it). Every
    other group keeps its mark. The caller commits.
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
        declared = all(row.effect is not None for row in rows)
        if (
            declared
            and named
            and all(((row.method or "").upper(), row.path or "") in named for row in rows)
        ):
            confirmer = pack_confirmer(product, version)
            if group.attributes_confirmed_by != confirmer:
                group.attributes_confirmed_by = confirmer
                group.attributes_confirmed_at = now
        elif not declared or _added_after(rows, group.attributes_confirmed_at):
            group.attributes_confirmed_by = None
            group.attributes_confirmed_at = None
    await session.flush()
