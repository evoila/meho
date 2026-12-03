# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The start step for the classes a package declared for one connector.

A package can declare the class of its own generic operations for its own
connector (:func:`~meho_backplane.op_classes.declare_op_classes` with
``product=`` and ``impl_id=``). An ingest stores the class on the new rows
(:mod:`~meho_backplane.operations.ingest.safety_floors`). This step stores
it at start on the rows an earlier ingest wrote, so no new ingest is
needed. It runs in the start-up transaction of the operation rows, so a
start that fails changes no row. It changes only the rows of the connector
the package named, and it never replaces a stored secret class. When the
package marks such a row with another secret class, the step writes one
warning line for it. It looks at each row once, under a row lock, and
decides, writes and warns from that look. It writes the class only, and
only on the rows that need it, in batches, so a second start writes
nothing. No package code runs here.

The step also writes one warning line for each generic op id that a
package marked without naming its connector: such a mark holds for every
connector that has an operation with that id.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import structlog
from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import (
    CREDENTIAL_OP_CLASSES,
    connector_op_class_marks,
    generic_op_key,
    unscoped_generic_marks,
)

__all__ = ["apply_connector_op_classes"]

_log = structlog.get_logger(__name__)

#: The most row ids in one write. The PostgreSQL driver takes at most
#: 32,767 values in one query, so this stays far under it.
_BATCH_SIZE = 1000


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


def _warn_secret_class_kept(
    product: str, impl_id: str, op_id: str, stored: str, declared: str
) -> None:
    _log.warning(
        "connector_op_class_not_stored",
        product=product,
        impl_id=impl_id,
        op_id=op_id,
        stored_class=stored,
        declared_class=declared,
        reason=(
            "the row has a secret class and the package marks the operation with another "
            "secret class. MEHO keeps the stored class. One operation can have only one "
            "secret class: change the mark or the connector's floor so that they agree"
        ),
    )


async def apply_connector_op_classes(session: AsyncSession) -> int:
    """Store each class declared for one connector on that connector's stored rows.

    Runs in *session*, the start-up transaction of the operation rows, so a
    start that fails changes no row. The rows whose class may change are
    locked (``SELECT ... FOR UPDATE``, in batches of at most
    :data:`_BATCH_SIZE`, by id), and the step decides, writes and warns
    only from those locked values. A row that has a secret class, also one
    an ingest saved after the first read, keeps it. Only rows that need the
    class are written, at most :data:`_BATCH_SIZE` in one write. Returns
    how many rows changed.
    """
    _warn_unscoped_marks()
    changed = 0
    for (product, impl_id), classes in sorted(connector_op_class_marks().items()):
        rows = (
            await session.execute(
                select(EndpointDescriptor.id, EndpointDescriptor.op_id, EndpointDescriptor.op_class)
                .where(
                    EndpointDescriptor.product == product,
                    EndpointDescriptor.impl_id == impl_id,
                    EndpointDescriptor.source_kind == "ingested",
                )
                .order_by(EndpointDescriptor.id)
            )
        ).all()
        # Lock the rows that may change, in batches by id, and decide only
        # from the locked values: a row an ingest changed after the read
        # above is seen as it is now.
        ids = [
            row_id
            for row_id, op_id, stored in rows
            if classes.get(generic_op_key(op_id)) not in (None, stored)
        ]
        locked: list[Any] = []
        for start in range(0, len(ids), _BATCH_SIZE):
            locked += (
                await session.execute(
                    select(
                        EndpointDescriptor.id, EndpointDescriptor.op_id, EndpointDescriptor.op_class
                    )
                    .where(EndpointDescriptor.id.in_(ids[start : start + _BATCH_SIZE]))
                    .order_by(EndpointDescriptor.id)
                    .with_for_update()
                )
            ).all()
        ids_by_class: dict[str, list[uuid.UUID]] = {}
        kept: set[tuple[str, str, str]] = set()
        for row_id, op_id, stored in locked:
            declared = classes.get(generic_op_key(op_id))
            if declared is None or declared == stored:
                continue
            if stored in CREDENTIAL_OP_CLASSES:
                if declared in CREDENTIAL_OP_CLASSES:
                    kept.add((op_id, stored, declared))
                continue
            ids_by_class.setdefault(declared, []).append(row_id)
        for declared, ids in sorted(ids_by_class.items()):
            for start in range(0, len(ids), _BATCH_SIZE):
                result = await session.execute(
                    update(EndpointDescriptor)
                    .where(
                        EndpointDescriptor.id.in_(ids[start : start + _BATCH_SIZE]),
                        or_(
                            EndpointDescriptor.op_class.is_(None),
                            EndpointDescriptor.op_class.not_in((*CREDENTIAL_OP_CLASSES, declared)),
                        ),
                    )
                    .values(op_class=declared)
                    .execution_options(synchronize_session=False)
                )
                changed += cast(CursorResult[Any], result).rowcount
        for op_id, stored, declared in sorted(kept):
            _warn_secret_class_kept(product, impl_id, op_id, stored, declared)
    if changed:
        _log.info("connector_op_classes_stored", rows=changed)
    return changed
