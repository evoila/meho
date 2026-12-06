# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Count the imported operations of each group, and the ones that still wait.

One read for every group that holds an imported operation
(``source_kind == "ingested"``): its confirmation mark and three counts.

* ``imported_op_count`` — the imported operations of the group.
* ``enabled_op_count`` — the ones of them that are switched on.
* ``undeclared_op_count`` — the ones of them with an empty stored fact
  (one of :data:`~meho_backplane.operations.ingest.group_attributes.STORED_ANSWERS`
  is ``NULL``). The level code reads the facts of the operation, not the mark
  of the group, and an empty fact gives ``destructive``: every call of such an
  operation waits for a person.

:func:`ungrouped_imported_counts` counts, per connector, the imported
operations that are in no group.

The caller sees the install's rows (``tenant_id IS NULL``) and the rows of
its own tenant. Rows of a connector package that is not installed are left
out (:func:`~meho_backplane.operations._lookup.installed_owner_clause`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations._lookup import installed_owner_clause
from meho_backplane.operations.ingest.group_attributes import STORED_ANSWERS

__all__ = [
    "ConnectorKey",
    "ImportedGroupCounts",
    "UngroupedImportedCount",
    "imported_group_counts",
    "undeclared_clause",
    "ungrouped_imported_counts",
]

#: ``(version, impl_id)``: the two parts a connector id names.
ConnectorKey = tuple[str, str]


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


def undeclared_clause() -> ColumnElement[bool]:
    """True for a row with at least one empty stored fact."""
    return or_(*(getattr(EndpointDescriptor, name).is_(None) for name in STORED_ANSWERS))


def _visible_imported_rows(
    tenant_id: UUID, connector: ConnectorKey | None
) -> list[ColumnElement[bool]]:
    clauses = [
        EndpointDescriptor.source_kind == "ingested",
        EndpointDescriptor.tenant_id.is_(None) | (EndpointDescriptor.tenant_id == tenant_id),
        installed_owner_clause(),
    ]
    if connector is not None:
        version, impl_id = connector
        clauses += [EndpointDescriptor.version == version, EndpointDescriptor.impl_id == impl_id]
    return clauses


def _sort_key(tenant_id: UUID | None, product: str, version: str, impl_id: str) -> tuple[str, ...]:
    return (impl_id, version, product, "" if tenant_id is None else str(tenant_id))


async def imported_group_counts(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    connector: ConnectorKey | None = None,
) -> list[ImportedGroupCounts]:
    """Every group visible to *tenant_id* that holds an imported operation.

    *connector* narrows the read to one connector. A group counts only the
    imported rows of its own scope. Sorted by connector, scope and group key.
    """
    stmt = (
        select(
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
        )
        .join(
            EndpointDescriptor,
            and_(
                EndpointDescriptor.group_id == OperationGroup.id,
                EndpointDescriptor.tenant_id.is_not_distinct_from(OperationGroup.tenant_id),
            ),
        )
        .where(*_visible_imported_rows(tenant_id, connector))
        .group_by(OperationGroup.id)
    )
    groups = [
        ImportedGroupCounts(
            group_id=row[0],
            tenant_id=row[1],
            product=row[2],
            version=row[3],
            impl_id=row[4],
            group_key=row[5],
            name=row[6],
            review_status=row[7],
            attributes_confirmed_by=row[8],
            attributes_confirmed_at=row[9],
            imported_op_count=int(row[10]),
            enabled_op_count=int(row[11] or 0),
            undeclared_op_count=int(row[12] or 0),
        )
        for row in (await session.execute(stmt)).all()
    ]
    return sorted(
        groups,
        key=lambda g: (*_sort_key(g.tenant_id, g.product, g.version, g.impl_id), g.group_key),
    )


async def ungrouped_imported_counts(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    connector: ConnectorKey | None = None,
) -> list[UngroupedImportedCount]:
    """Per connector visible to *tenant_id*, the imported operations in no group.

    Every connector with an imported operation is in the list, also with a
    count of ``0``.
    """
    stmt = (
        select(
            EndpointDescriptor.tenant_id,
            EndpointDescriptor.product,
            EndpointDescriptor.version,
            EndpointDescriptor.impl_id,
            func.sum(case((EndpointDescriptor.group_id.is_(None), 1), else_=0)),
        )
        .where(*_visible_imported_rows(tenant_id, connector))
        .group_by(
            EndpointDescriptor.tenant_id,
            EndpointDescriptor.product,
            EndpointDescriptor.version,
            EndpointDescriptor.impl_id,
        )
    )
    counts = [
        UngroupedImportedCount(
            tenant_id=row[0],
            product=row[1],
            version=row[2],
            impl_id=row[3],
            ungrouped_imported_op_count=int(row[4] or 0),
        )
        for row in (await session.execute(stmt)).all()
    ]
    return sorted(counts, key=lambda c: _sort_key(c.tenant_id, c.product, c.version, c.impl_id))
