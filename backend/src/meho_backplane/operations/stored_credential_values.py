# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Stored answers of two operations that make a credential keep no value.

``vault.auth.approle.generate_secret_id`` and ``harbor.robot.create`` store
the new credential in Vault and answer with its place. A run row
(``operation_run.result``) or an approval copy
(``approval_request.resume_result``) stored by an older release can
hold the value in the answer field ``secret_id`` or ``secret``. Only rows of
the connector each operation belongs to (:data:`CREDENTIAL_CONNECTORS`)
change.

:func:`clear_stored_credential_values` runs at start-up. In each such row it
replaces that one field with
:data:`~meho_backplane.operations._secret_values.SECRET_VALUE_PLACEHOLDER`.
Every other field stays as stored: the status, ``extras``, the SecretID
accessor, the robot id.

* It reads *batch_size* rows per transaction, in the order of their id, so
  the rows are never all in memory.
* It writes a row only when the stored answer is still the one it read. It
  compares an ``md5`` of the stored text, made by the database, so the
  statement carries no value. A row that changed in between keeps the
  newer answer.
* A row whose field is empty or already the placeholder is not written,
  so a second run changes nothing.
* It logs how many rows it changed for each operation, never a value.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import structlog
from sqlalchemy import ColumnElement, Text, and_, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, OperationRun
from meho_backplane.operations._secret_values import SECRET_VALUE_PLACEHOLDER

__all__ = [
    "CLEAR_BATCH_SIZE",
    "CREDENTIAL_CONNECTORS",
    "CREDENTIAL_FIELDS",
    "ClearedCount",
    "answer_without_credential",
    "clear_stored_credential_values",
]

_log = structlog.get_logger(__name__)

#: Rows read and written per transaction.
CLEAR_BATCH_SIZE: Final[int] = 500

#: The answer field (under ``result``) that held the new credential.
CREDENTIAL_FIELDS: Final[Mapping[str, str]] = {
    "vault.auth.approle.generate_secret_id": "secret_id",
    "harbor.robot.create": "secret",
}

#: The connector id each operation of :data:`CREDENTIAL_FIELDS` was always
#: registered under. A row of another connector with the same op id stays.
CREDENTIAL_CONNECTORS: Final[Mapping[str, str]] = {
    "vault.auth.approle.generate_secret_id": "vault-1.x",
    "harbor.robot.create": "harbor-rest-2.x",
}


@dataclass
class ClearedCount:
    """What one clean-up did: rows changed per op id, and batches read."""

    runs: dict[str, int] = field(default_factory=dict)
    approval_copies: dict[str, int] = field(default_factory=dict)
    batches: int = 0


def answer_without_credential(answer: Any, op_id: str) -> dict[str, Any] | None:
    """*answer* with its credential field replaced, or ``None`` when nothing changes.

    Only ``answer["result"][<field>]`` of the two operations in
    :data:`CREDENTIAL_FIELDS` changes. An empty field, or one that already
    holds the placeholder, is left as it is.
    """
    name = CREDENTIAL_FIELDS.get(op_id)
    if name is None or not isinstance(answer, dict):
        return None
    inner = answer.get("result")
    if not isinstance(inner, dict) or inner.get(name) in (None, SECRET_VALUE_PLACEHOLDER):
        return None
    return {**answer, "result": {**inner, name: SECRET_VALUE_PLACEHOLDER}}


_Model = type[OperationRun] | type[ApprovalRequest]
_Row = tuple[uuid.UUID, str, Any, str | None]


def _md5(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


def _stored_hash(column: InstrumentedAttribute[Any]) -> ColumnElement[str]:
    """The database's ``md5`` of the stored text of *column*."""
    return func.md5(cast(column, Text))


async def _read_batch(
    session: AsyncSession,
    model: _Model,
    column: InstrumentedAttribute[Any],
    after: uuid.UUID | None,
    batch_size: int,
) -> list[_Row]:
    """The next *batch_size* rows of the two operations after id *after*."""
    connection = await session.connection()
    if connection.dialect.name == "sqlite":
        # PostgreSQL has md5(); SQLite (dev and test) gets the same function.
        driver = (await connection.get_raw_connection()).driver_connection
        if driver is not None:
            await driver.create_function("md5", 1, _md5, deterministic=True)
    pairs = or_(
        *(
            and_(model.connector_id == connector_id, model.op_id == op_id)
            for op_id, connector_id in CREDENTIAL_CONNECTORS.items()
        )
    )
    stmt = select(model.id, model.op_id, column, _stored_hash(column)).where(pairs)
    if after is not None:
        stmt = stmt.where(model.id > after)
    stmt = stmt.order_by(model.id).limit(batch_size)
    return [(row[0], row[1], row[2], row[3]) for row in (await session.execute(stmt)).all()]


async def _write_batch(
    session: AsyncSession,
    model: _Model,
    column: InstrumentedAttribute[Any],
    rows: list[_Row],
    changed: dict[str, int],
) -> None:
    """Write the cleared answer of each row of *rows* that still holds what was read."""
    for row_id, op_id, stored, stored_hash in rows:
        cleared = answer_without_credential(stored, op_id)
        if cleared is None:
            continue
        result = await session.execute(
            update(model)
            .where(model.id == row_id, _stored_hash(column) == stored_hash)
            .values({column.key: cleared})
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) == 1:
            changed[op_id] = changed.get(op_id, 0) + 1


async def _clear_table(
    model: _Model,
    column: InstrumentedAttribute[Any],
    changed: dict[str, int],
    count: ClearedCount,
    batch_size: int,
) -> None:
    sessionmaker = get_sessionmaker()
    after: uuid.UUID | None = None
    while True:
        async with sessionmaker() as session:
            rows = await _read_batch(session, model, column, after, batch_size)
            if not rows:
                return
            count.batches += 1
            await _write_batch(session, model, column, rows, changed)
            await session.commit()
        after = rows[-1][0]
        if len(rows) < batch_size:
            return


async def clear_stored_credential_values(*, batch_size: int = CLEAR_BATCH_SIZE) -> ClearedCount:
    """Replace the stored credential of the two operations in run rows and approval copies.

    Safe to run twice. Logs the number of changed rows per op id.
    """
    count = ClearedCount()
    await _clear_table(OperationRun, OperationRun.result, count.runs, count, batch_size)
    await _clear_table(
        ApprovalRequest,
        ApprovalRequest.resume_result,
        count.approval_copies,
        count,
        batch_size,
    )
    _log.info(
        "stored_credential_values_cleared",
        runs_changed=count.runs,
        approval_copies_changed=count.approval_copies,
        batches=count.batches,
    )
    return count
