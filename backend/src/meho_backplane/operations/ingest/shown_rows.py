# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check, inside a console write, that a row is as the page showed it.

A switch of the console review drawer acts on one operation of one row.
Between the load of the page and the click, an import can move the
operation into a group or out of it, or remove it.
:func:`require_row_as_shown` runs in the transaction of the write, after
the write took the lock of an import of the connector. It refuses the
click when the stored row is not the row of the page, so nothing is stored
for an operation the person did not look at.
"""

from __future__ import annotations

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.bulk_confirm import row_tenant_clause
from meho_backplane.operations.ingest.imported_groups import listed_imported_row_clauses

__all__ = ["RowNotAsShownError", "require_row_as_shown"]


class RowNotAsShownError(ValueError):
    """The stored row of an operation is not the row the page showed."""

    @property
    def message(self) -> str:
        """The refusal as a console panel shows it."""
        return f"{self}. Nothing was stored."


async def require_row_as_shown(
    session: AsyncSession, scope: ConnectorScope, op_id: str, group_key: str | None
) -> None:
    """Refuse unless *op_id* of *scope* is in the place the page showed it.

    *group_key* is the group of the row on the page. ``None`` is a row of
    the list "Operations in no group": the operation must be in no group
    and one that list shows (imported, of a connector package that is
    installed). Raises :class:`RowNotAsShownError`.
    """
    row = (
        await session.execute(
            select(OperationGroup.group_key, and_(*listed_imported_row_clauses()))
            .select_from(EndpointDescriptor)
            .outerjoin(OperationGroup, EndpointDescriptor.group_id == OperationGroup.id)
            .where(
                EndpointDescriptor.product == scope.product,
                EndpointDescriptor.version == scope.version,
                EndpointDescriptor.impl_id == scope.impl_id,
                row_tenant_clause(scope),
                EndpointDescriptor.op_id == op_id,
            )
        )
    ).first()
    if row is None:
        raise RowNotAsShownError(
            f"operation {op_id!r} is not on this connector now; open the drawer again"
        )
    stored_group, listed = row
    if group_key is not None:
        if stored_group != group_key:
            raise RowNotAsShownError(
                f"operation {op_id!r} is not in the group {group_key!r} now; "
                "open the drawer again to see it"
            )
        return
    if stored_group is not None:
        raise RowNotAsShownError(
            f"operation {op_id!r} is in a group now; open the drawer again to see it"
        )
    if not listed:
        raise RowNotAsShownError(
            f"operation {op_id!r} is not in the list of operations in no group; "
            "open the drawer again"
        )
