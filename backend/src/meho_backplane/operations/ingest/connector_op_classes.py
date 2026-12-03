# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The start step for the classes a package declared for one connector.

A package can declare the class of its own generic operations for its own
connector (:func:`~meho_backplane.op_classes.declare_op_classes` with
``product=`` and ``impl_id=``). An ingest stores the class on the new rows
(:mod:`~meho_backplane.operations.ingest.safety_floors`). This step stores
it at start on the rows an earlier ingest wrote, so no new ingest is
needed. It changes only the rows of the connector the package named, and it
never replaces a stored secret class. No package code runs here.

The step also writes one warning line for each generic op id that a
package marked without naming its connector: such a mark holds for every
connector that has an operation with that id.
"""

from __future__ import annotations

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import (
    CREDENTIAL_OP_CLASSES,
    connector_op_class_marks,
    generic_op_key,
    unscoped_generic_marks,
)

__all__ = ["apply_connector_op_classes"]

_log = structlog.get_logger(__name__)


def _warn_unscoped_marks() -> None:
    for op_id in unscoped_generic_marks():
        _log.warning(
            "generic_op_marked_without_connector",
            op_id=op_id,
            reason=(
                "a package marked this generic operation without naming its connector, "
                "so the mark holds for every connector with this op id. Pass product= "
                "and impl_id= to declare_op_classes or declare_per_call_approval"
            ),
        )


async def apply_connector_op_classes(
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
) -> int:
    """Store each class declared for one connector on that connector's stored rows.

    Returns how many rows changed. A failure stops the start: a row without
    its declared class would keep less of a call secret.
    """
    _warn_unscoped_marks()
    marks = connector_op_class_marks()
    if not marks:
        return 0
    changed = 0
    maker = sessionmaker if sessionmaker is not None else get_sessionmaker()
    async with maker() as session, session.begin():
        for (product, impl_id), classes in sorted(marks.items()):
            rows = (
                await session.scalars(
                    select(EndpointDescriptor).where(
                        EndpointDescriptor.product == product,
                        EndpointDescriptor.impl_id == impl_id,
                        EndpointDescriptor.source_kind == "ingested",
                    )
                )
            ).all()
            for row in rows:
                declared = classes.get(generic_op_key(row.op_id))
                if (
                    declared is None
                    or row.op_class == declared
                    or row.op_class in CREDENTIAL_OP_CLASSES
                ):
                    continue
                row.op_class = declared
                changed += 1
    if changed:
        _log.info("connector_op_classes_stored", rows=changed)
    return changed
