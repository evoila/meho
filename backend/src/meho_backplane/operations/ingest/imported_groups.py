# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Count the imported operations of each group, and the ones that still wait.

One read for every group that holds an imported operation
(``source_kind == "ingested"``): its confirmation mark and three counts.

* ``imported_op_count`` — the imported operations of the group.
* ``enabled_op_count`` — the ones of them that are switched on: the
  ``is_enabled`` value of the row, the same value the connector review read
  shows as ``is_enabled``. A tenant's own setting for a built-in operation
  is not part of it.
* ``undeclared_op_count`` — the ones of them with an empty stored fact
  (one of :data:`~meho_backplane.operations.ingest.group_attributes.STORED_ANSWERS`
  is ``NULL``). The level code reads the facts of the operation, not the mark
  of the group, and an empty fact gives ``destructive``: every call of such an
  operation waits for a person.

The same statement counts, per connector, the imported operations that are
in no group (``ungrouped_imported_op_count``), and the ones of them with an
empty stored fact (``ungrouped_undeclared_op_count``).

The caller sees the install's rows (``tenant_id IS NULL``) and the rows of
its own tenant. Rows of a connector package that is not installed are left
out (:func:`~meho_backplane.operations._lookup.installed_owner_clause`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations._lookup import installed_owner_clause
from meho_backplane.operations.ingest.group_attributes import STORED_ANSWERS

__all__ = [
    "ImportedCounts",
    "ImportedGroupCounts",
    "UngroupedImportedCount",
    "imported_counts",
    "listed_imported_row_clauses",
    "undeclared_clause",
]


@dataclass(frozen=True)
class ImportedGroupCounts:
    """One group that holds an imported operation, with its mark and its counts."""

    group_id: UUID
    tenant_id: UUID | None
    product: str
    version: str
    impl_id: str
    group_key: str
    name: str
    review_status: str
    attributes_confirmed_by: str | None
    attributes_confirmed_at: datetime | None
    imported_op_count: int
    enabled_op_count: int
    undeclared_op_count: int


@dataclass(frozen=True)
class UngroupedImportedCount:
    """The imported operations of one connector that are in no group."""

    tenant_id: UUID | None
    product: str
    version: str
    impl_id: str
    ungrouped_imported_op_count: int
    ungrouped_undeclared_op_count: int


def undeclared_clause() -> ColumnElement[bool]:
    """True for a row with at least one empty stored fact."""
    return or_(*(getattr(EndpointDescriptor, name).is_(None) for name in STORED_ANSWERS))


def _shown_connector_id() -> ColumnElement[str]:
    """The connector id this read shows: ``<impl_id>-<version>``."""
    return EndpointDescriptor.impl_id + "-" + EndpointDescriptor.version


def listed_imported_row_clauses() -> list[ColumnElement[bool]]:
    """The rows this read lists: imported, of a connector package that is installed.

    The review drawer's table of the groups that still wait
    (:func:`~meho_backplane.operations.ingest.bulk_confirm.waiting_groups`)
    selects its rows with the same clauses.
    """
    return [EndpointDescriptor.source_kind == "ingested", installed_owner_clause()]


def _visible_imported_rows(tenant_id: UUID, connector_id: str | None) -> list[ColumnElement[bool]]:
    clauses = [
        *listed_imported_row_clauses(),
        EndpointDescriptor.tenant_id.is_(None) | (EndpointDescriptor.tenant_id == tenant_id),
    ]
    if connector_id is not None:
        clauses.append(_shown_connector_id() == connector_id)
    return clauses


def _sort_key(tenant_id: UUID | None, product: str, version: str, impl_id: str) -> tuple[str, ...]:
    return (impl_id, version, product, "" if tenant_id is None else str(tenant_id))


@dataclass(frozen=True)
class ImportedCounts:
    """The groups and the per-connector ungrouped counts of one read."""

    groups: list[ImportedGroupCounts]
    connectors: list[UngroupedImportedCount]


def _as_utc(value: datetime | None) -> datetime | None:
    """Give a database time its UTC offset; SQLite returns it without one."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _counts_stmt(tenant_id: UUID, connector_id: str | None) -> Select[Any]:
    """One row per connector scope and group (``NULL`` for no group), with the counts."""
    return (
        select(
            EndpointDescriptor.tenant_id,
            EndpointDescriptor.product,
            EndpointDescriptor.version,
            EndpointDescriptor.impl_id,
            OperationGroup.id,
            OperationGroup.tenant_id,
            OperationGroup.product,
            OperationGroup.version,
            OperationGroup.impl_id,
            OperationGroup.group_key,
            OperationGroup.name,
            OperationGroup.review_status,
            OperationGroup.attributes_confirmed_by,
            OperationGroup.attributes_confirmed_at,
            func.count(EndpointDescriptor.id),
            func.sum(case((EndpointDescriptor.is_enabled.is_(True), 1), else_=0)),
            func.sum(case((undeclared_clause(), 1), else_=0)),
            func.sum(case((EndpointDescriptor.group_id.is_(None), 1), else_=0)),
            func.sum(
                case(
                    (and_(EndpointDescriptor.group_id.is_(None), undeclared_clause()), 1),
                    else_=0,
                )
            ),
        )
        .outerjoin(
            OperationGroup,
            and_(
                EndpointDescriptor.group_id == OperationGroup.id,
                EndpointDescriptor.tenant_id.is_not_distinct_from(OperationGroup.tenant_id),
            ),
        )
        .where(*_visible_imported_rows(tenant_id, connector_id))
        .group_by(
            EndpointDescriptor.tenant_id,
            EndpointDescriptor.product,
            EndpointDescriptor.version,
            EndpointDescriptor.impl_id,
            OperationGroup.id,
        )
    )


async def imported_counts(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    connector_id: str | None = None,
) -> ImportedCounts:
    """Every group and connector visible to *tenant_id* with an imported operation.

    One SQL statement reads both, so the group counts and the ungrouped
    counts describe the same moment: an operation that an import moves
    into a group is counted once, in the group or in no group.

    *connector_id* keeps the connector whose shown id
    (``<impl_id>-<version>``) is this string, character for character. A group counts only the
    imported rows of its own scope. Every connector with an imported
    operation is in ``connectors``, also with a count of ``0``. Both lists
    are sorted by connector and scope; the groups also by group key.
    """
    stmt = _counts_stmt(tenant_id, connector_id)
    groups: list[ImportedGroupCounts] = []
    ungrouped: dict[tuple[UUID | None, str, str, str], tuple[int, int]] = {}
    for row in (await session.execute(stmt)).all():
        key = (row[0], row[1], row[2], row[3])
        count, undeclared = ungrouped.get(key, (0, 0))
        ungrouped[key] = (count + int(row[17] or 0), undeclared + int(row[18] or 0))
        if row[4] is None:
            continue
        groups.append(
            ImportedGroupCounts(
                group_id=row[4],
                tenant_id=row[5],
                product=row[6],
                version=row[7],
                impl_id=row[8],
                group_key=row[9],
                name=row[10],
                review_status=row[11],
                attributes_confirmed_by=row[12],
                attributes_confirmed_at=_as_utc(row[13]),
                imported_op_count=int(row[14]),
                enabled_op_count=int(row[15] or 0),
                undeclared_op_count=int(row[16] or 0),
            )
        )
    connectors = [
        UngroupedImportedCount(
            tenant_id=key[0],
            product=key[1],
            version=key[2],
            impl_id=key[3],
            ungrouped_imported_op_count=count,
            ungrouped_undeclared_op_count=undeclared,
        )
        for key, (count, undeclared) in ungrouped.items()
    ]
    return ImportedCounts(
        groups=sorted(
            groups,
            key=lambda g: (*_sort_key(g.tenant_id, g.product, g.version, g.impl_id), g.group_key),
        ),
        connectors=sorted(
            connectors, key=lambda c: _sort_key(c.tenant_id, c.product, c.version, c.impl_id)
        ),
    )
