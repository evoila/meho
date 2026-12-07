# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Confirm the imported operations of one connector that are in no group.

The "not confirmed" table of the console review drawer has one more line
per connector: the imported operations that are in no group
(:func:`waiting_ungrouped`). The line is there while one of them has an
empty stored fact; such an operation waits for a person on every call. It
has the same counts as a group line and its own check value
(:attr:`WaitingUngrouped.check`). It reads the rows the list read selects
(:func:`~meho_backplane.operations.ingest.imported_groups.listed_imported_row_clauses`).

:func:`confirm_ungrouped_as_suggested` stores the suggestion of each of
these operations whose stored facts are empty, the same seven facts "as
suggested" stores for a group, in the same transaction as the ticked
groups. An operation that already has its stored facts keeps them. There is no group, so there
is no mark: the caller writes one audit row
(:data:`OP_CONFIRM_UNGROUPED_ATTRIBUTES`) that says who confirmed, for
which connector, and how many operations. The stored risk level is not
touched. A later import that changes the method, the path or the
parameters of such an operation empties its facts, as for an operation in
a group (:func:`~meho_backplane.operations.ingest._upsert.upsert_one_operation`).
So does a later import that turns such an operation into a delete while its
stored answer says it does not delete.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import OperationFacts, facts_of
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.attribute_suggestion import suggestion_for
from meho_backplane.operations.ingest.bulk_confirm import (
    SuggestedCounts,
    row_tenant_clause,
    suggested_counts,
    suggested_facts,
)
from meho_backplane.operations.ingest.group_attributes import (
    STORED_ANSWERS,
    AttributesNotConfirmableError,
    ConfirmNeedsPersonError,
    lock_connector_groups,
    unknown_delete_op_ids,
)
from meho_backplane.operations.ingest.imported_groups import listed_imported_row_clauses

__all__ = [
    "OP_CONFIRM_UNGROUPED_ATTRIBUTES",
    "BulkConfirmed",
    "UngroupedConfirmNeedsPersonError",
    "UngroupedOperation",
    "WaitingUngrouped",
    "confirm_ungrouped_as_suggested",
    "ungrouped_line_and_operations",
    "ungrouped_operations",
    "waiting_ungrouped",
]

#: The audit op id of a confirmation of the imported operations in no group.
OP_CONFIRM_UNGROUPED_ATTRIBUTES = "meho_connector_confirm_ungrouped_attributes"

#: The refusal of a click on a page that no longer shows the stored state.
_CHANGED = (
    "the operations in no group changed since this page was built; load it again. "
    "Nothing was stored."
)

#: How many op ids a refusal names.
_SHOWN_OP_IDS = 10


class UngroupedConfirmNeedsPersonError(ConfirmNeedsPersonError):
    """An agent, service or runner login tried to confirm the operations in no group."""

    def __init__(self) -> None:
        Exception.__init__(
            self,
            "a person confirms the operations in no group. Sign in to the console as yourself.",
        )


@dataclass(frozen=True)
class BulkConfirmed:
    """What one step stored: operations per ticked group, and operations in no group."""

    groups: dict[str, int]
    ungrouped: int = 0


def _unknown_ungrouped_reason(count: int) -> str:
    return (
        "Needs a new import of the API file: MEHO does not know whether "
        f"{count} operation{'' if count == 1 else 's'} delete."
    )


@dataclass(frozen=True)
class WaitingUngrouped:
    """The imported operations of the connector in no group, while one of them waits.

    ``imported_op_count`` and ``enabled_op_count`` count every such
    operation that the list read shows, and the check value covers each of
    them. ``undeclared_op_count`` counts the ones with an empty stored fact:
    "as suggested" stores only for these, so ``stores`` and
    ``unknown_deletes`` count only these. ``kept_op_count`` counts the ones
    whose stored facts the step leaves as they are.
    """

    imported_op_count: int
    enabled_op_count: int
    undeclared_op_count: int
    stores: SuggestedCounts
    unknown_deletes: tuple[str, ...]
    check: str

    @property
    def kept_op_count(self) -> int:
        """The operations whose stored facts the step leaves as they are."""
        return self.imported_op_count - self.undeclared_op_count

    @property
    def needs_care(self) -> bool:
        """True when "as suggested" stores a delete, a credential or an address from the caller."""
        return bool(self.stores.deletes or self.stores.credential or self.stores.caller_address)

    @property
    def why_not_confirmable(self) -> str | None:
        """Why the line cannot be confirmed in this step, in one sentence; ``None`` when it can."""
        if self.unknown_deletes:
            return _unknown_ungrouped_reason(len(self.unknown_deletes))
        return None

    @property
    def confirmable(self) -> bool:
        """True when the line can be confirmed in this step."""
        return self.why_not_confirmable is None


@dataclass(frozen=True)
class UngroupedOperation:
    """One imported operation in no group, as the opened line shows it.

    *stored* holds the stored facts of an operation whose facts are all
    stored (the confirm keeps them); ``None`` while a fact is empty.
    """

    op_id: str
    summary: str | None
    is_enabled: bool
    undeclared: bool
    suggested: OperationFacts
    stored: OperationFacts | None = None


def _undeclared(row: EndpointDescriptor) -> bool:
    return any(getattr(row, name) is None for name in STORED_ANSWERS)


def _ungrouped_stmt(scope: ConnectorScope) -> Select[tuple[EndpointDescriptor]]:
    """The imported rows of *scope* in no group that the list read shows, by row id."""
    return (
        select(EndpointDescriptor)
        .where(
            EndpointDescriptor.group_id.is_(None),
            EndpointDescriptor.product == scope.product,
            EndpointDescriptor.version == scope.version,
            EndpointDescriptor.impl_id == scope.impl_id,
            row_tenant_clause(scope),
            *listed_imported_row_clauses(),
        )
        .order_by(EndpointDescriptor.id)
    )


def _ungrouped_check(scope: ConnectorScope, rows: Sequence[EndpointDescriptor]) -> str:
    """A hash of the copy of the connector and of each operation as the page shows it.

    Per operation: its op id, whether it is switched on, its parameters,
    its stored facts and what "as suggested" stores. A new import that
    changes the parameters of an operation changes the hash, also when its
    facts stay empty.
    """
    by_op_id = {row.op_id: row for row in rows}
    operations = [
        [
            op_id,
            bool(by_op_id[op_id].is_enabled),
            by_op_id[op_id].parameter_schema,
            {name: getattr(by_op_id[op_id], name) for name in STORED_ANSWERS},
            asdict(facts),
        ]
        for op_id, facts in suggested_facts(rows)
    ]
    text = json.dumps(
        [
            None if scope.tenant_id is None else str(scope.tenant_id),
            [scope.product, scope.version, scope.impl_id],
            operations,
        ],
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _line(scope: ConnectorScope, rows: Sequence[EndpointDescriptor]) -> WaitingUngrouped | None:
    """The line of *rows*; ``None`` when none of them has an empty stored fact."""
    to_store = [row for row in rows if _undeclared(row)]
    if not to_store:
        return None
    suggested = suggested_facts(to_store)
    return WaitingUngrouped(
        imported_op_count=len(rows),
        enabled_op_count=sum(1 for row in rows if row.is_enabled),
        undeclared_op_count=len(to_store),
        stores=suggested_counts(suggested),
        unknown_deletes=tuple(unknown_delete_op_ids(suggested)),
        check=_ungrouped_check(scope, rows),
    )


def _operations(rows: Sequence[EndpointDescriptor]) -> list[UngroupedOperation]:
    """*rows* as the opened line shows them, by op id."""
    return [
        UngroupedOperation(
            op_id=row.op_id,
            summary=row.summary,
            is_enabled=bool(row.is_enabled),
            undeclared=_undeclared(row),
            suggested=suggestion_for(row),
            stored=None if _undeclared(row) else facts_of(row),
        )
        for row in sorted(rows, key=lambda r: r.op_id)
    ]


async def ungrouped_line_and_operations(
    session: AsyncSession, scope: ConnectorScope
) -> tuple[WaitingUngrouped | None, list[UngroupedOperation]]:
    """The line of the imported operations of *scope* in no group, and the operations.

    Both come from one read of the rows, so the check value of the line
    covers exactly the operations of the list. The line is ``None`` when
    none of them waits: one of these operations waits while one of its
    stored facts is empty. Only the rows stored under the scope's product
    count, the same as for :func:`waiting_groups`.
    """
    rows = list((await session.execute(_ungrouped_stmt(scope))).scalars())
    return _line(scope, rows), _operations(rows)


async def waiting_ungrouped(
    session: AsyncSession, scope: ConnectorScope
) -> WaitingUngrouped | None:
    """The line of the imported operations of *scope* in no group; ``None`` when none waits."""
    return (await ungrouped_line_and_operations(session, scope))[0]


async def ungrouped_operations(
    session: AsyncSession, scope: ConnectorScope
) -> list[UngroupedOperation]:
    """The imported operations of *scope* in no group, by op id, with their suggestion."""
    return (await ungrouped_line_and_operations(session, scope))[1]


def _refuse_unknown_ungrouped(suggested: Sequence[tuple[str, OperationFacts]]) -> None:
    """Refuse the line when MEHO does not know whether one of its operations deletes."""
    unknown = unknown_delete_op_ids(suggested)
    if not unknown:
        return
    shown = ", ".join(unknown[:_SHOWN_OP_IDS])
    if len(unknown) > _SHOWN_OP_IDS:
        shown += f" and {len(unknown) - _SHOWN_OP_IDS} more"
    count = len(unknown)
    raise AttributesNotConfirmableError(
        f"MEHO does not know whether {count} operation{'' if count == 1 else 's'} in no "
        "group delete, because they were imported before MEHO stored the import's delete "
        f"decision: {shown}. Import the API file again, then confirm them. Nothing was stored.",
        op_id=unknown[0],
    )


async def confirm_ungrouped_as_suggested(
    session: AsyncSession, scope: ConnectorScope, *, check: str
) -> int:
    """Store the suggestion of each imported operation of *scope* in no group with empty facts.

    *check* is the check value the page showed (:attr:`WaitingUngrouped.check`).
    An operation whose stored facts are all set keeps them.
    Every group of the connector is locked first, the order an import takes,
    then these rows, in the order of the row id. The locks hold until the
    caller commits. Every check runs before the first write, and each
    refusal raises :class:`AttributesNotConfirmableError`:

    * MEHO does not know whether one of the operations it stores deletes;
    * the check value differs: an operation joined or left the line, was
      switched on or off, or its parameters, its stored facts or its
      suggestion changed.

    Only the seven stored facts are written; the stored risk level is not
    touched. Returns the number of operations stored. The caller writes the
    audit row and commits.
    """
    await lock_connector_groups(
        session,
        product=scope.product,
        version=scope.version,
        impl_id=scope.impl_id,
        tenant_id=scope.tenant_id,
    )
    stmt = _ungrouped_stmt(scope).with_for_update().execution_options(populate_existing=True)
    rows = list((await session.execute(stmt)).scalars())
    to_store = [row for row in rows if _undeclared(row)]
    _refuse_unknown_ungrouped(suggested_facts(to_store))
    if not to_store or _ungrouped_check(scope, rows) != check:
        raise AttributesNotConfirmableError(_CHANGED)
    for row in to_store:
        facts = suggestion_for(row)
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.id == row.id)
            .values({name: getattr(facts, name) for name in STORED_ANSWERS})
        )
    return len(to_store)
