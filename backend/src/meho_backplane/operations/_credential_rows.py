# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read and write stored rows in batches, for the start-up credential clean-up.

The parts of :mod:`meho_backplane.operations.stored_credential_values` that
every store shares:

* the operations whose old answer held a new credential, and the answer
  field of each (:data:`CREDENTIAL_FIELDS`);
* :func:`field_without_credential`, which replaces that one field with
  :data:`~meho_backplane.operations._secret_values.SECRET_VALUE_PLACEHOLDER`;
* :func:`clear_rows`, which reads the rows of one store in batches and
  writes the new value of a row only when the row is still what it read.

:func:`clear_rows` reads *batch_size* rows per transaction, in the order of
the table's key. It compares an ``md5`` of each stored column, made by the
database, so the update statement carries no value. A row that changed in
between keeps the newer value. A row whose field is empty or already the
placeholder is not written, so a second run changes nothing. The counts of
a batch are added only after its commit.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import ColumnElement, Row, Select, Text, and_, cast, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations._secret_values import SECRET_VALUE_PLACEHOLDER

__all__ = [
    "CLEAR_BATCH_SIZE",
    "CREDENTIAL_CONNECTORS",
    "CREDENTIAL_CONNECTOR_PARTS",
    "CREDENTIAL_FIELDS",
    "RowStore",
    "add_md5_to_sqlite",
    "clear_rows",
    "field_without_credential",
    "read_batch",
    "write_batch",
]

#: Rows read and written per transaction.
CLEAR_BATCH_SIZE: Final[int] = 500

#: The answer field that held the new credential, per operation.
CREDENTIAL_FIELDS: Final[Mapping[str, str]] = {
    "vault.auth.approle.generate_secret_id": "secret_id",
    "harbor.robot.create": "secret",
    "vault.token.create": "client_token",
}

#: The implementation id and the version each operation of
#: :data:`CREDENTIAL_FIELDS` was always registered under.
CREDENTIAL_CONNECTOR_PARTS: Final[Mapping[str, tuple[str, str]]] = {
    "vault.auth.approle.generate_secret_id": ("vault", "1.x"),
    "harbor.robot.create": ("harbor-rest", "2.x"),
    "vault.token.create": ("vault", "1.x"),
}

#: The connector id of each operation: its two parts joined as the registry joins them.
CREDENTIAL_CONNECTORS: Final[Mapping[str, str]] = {
    op_id: f"{impl_id}-{version}"
    for op_id, (impl_id, version) in CREDENTIAL_CONNECTOR_PARTS.items()
}

#: What a store's clear function gives back for one row: the op id the row
#: belongs to, and the new value of each column that changes.
Cleared = tuple[str, dict[str, Any]]


def field_without_credential(value: Any, op_id: str) -> dict[str, Any] | None:
    """*value* with the credential field of *op_id* replaced, or ``None`` when nothing changes.

    *value* is the operation's own answer (the object that holds the field).
    An empty field, or one that already holds the placeholder, is left as
    it is.
    """
    name = CREDENTIAL_FIELDS.get(op_id)
    if name is None or not isinstance(value, dict):
        return None
    if value.get(name) in (None, SECRET_VALUE_PLACEHOLDER):
        return None
    return {**value, name: SECRET_VALUE_PLACEHOLDER}


def _md5(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


async def add_md5_to_sqlite(session: AsyncSession) -> None:
    """Give SQLite (dev and test) the ``md5`` function that PostgreSQL has."""
    connection = await session.connection()
    if connection.dialect.name == "sqlite":
        driver = (await connection.get_raw_connection()).driver_connection
        if driver is not None:
            await driver.create_function("md5", 1, _md5, deterministic=True)


def _stored_hash(column: InstrumentedAttribute[Any]) -> ColumnElement[str]:
    """The database's ``md5`` of the stored text of *column*."""
    return func.md5(cast(column, Text))


@dataclass(frozen=True)
class RowStore:
    """One table to clean.

    * ``keys`` -- the primary key columns. Batches follow their order.
    * ``columns`` -- the columns that are read, compared and written.
    * ``where`` -- which rows to read.
    * ``extra`` -- more columns to read, passed to ``clear`` after the
      stored values (for example the op id of the row).
    * ``clear`` -- gets the stored values and the extra values of one row,
      and returns :data:`Cleared`, or ``None`` when the row stays.
    """

    keys: tuple[InstrumentedAttribute[Any], ...]
    columns: tuple[InstrumentedAttribute[Any], ...]
    where: ColumnElement[bool]
    clear: Callable[[Sequence[Any]], Cleared | None]
    extra: tuple[ColumnElement[Any] | InstrumentedAttribute[Any], ...] = ()


def _after(keys: tuple[InstrumentedAttribute[Any], ...], last: Sequence[Any]) -> Any:
    if len(keys) == 1:
        return keys[0] > last[0]
    return tuple_(*keys) > tuple_(*last)


def _read_statement(store: RowStore, after: Sequence[Any] | None, batch_size: int) -> Select[Any]:
    stmt = select(
        *store.keys,
        *store.columns,
        *(_stored_hash(column) for column in store.columns),
        *store.extra,
    ).where(store.where)
    if after is not None:
        stmt = stmt.where(_after(store.keys, after))
    return stmt.order_by(*store.keys).limit(batch_size)


async def read_batch(
    session: AsyncSession, store: RowStore, after: Sequence[Any] | None, batch_size: int
) -> list[Row[Any]]:
    """The next *batch_size* rows of *store* after the key *after*."""
    await add_md5_to_sqlite(session)
    return list((await session.execute(_read_statement(store, after, batch_size))).all())


async def write_batch(
    session: AsyncSession, store: RowStore, rows: list[Row[Any]], changed: dict[str, int]
) -> None:
    """Write the new values of each row of *rows* that still holds what was read."""
    n_keys = len(store.keys)
    n_columns = len(store.columns)
    model = store.keys[0].class_
    for row in rows:
        values = row[n_keys : n_keys + n_columns]
        hashes = row[n_keys + n_columns : n_keys + 2 * n_columns]
        cleared = store.clear([*values, *row[n_keys + 2 * n_columns :]])
        if cleared is None:
            continue
        op_id, new_values = cleared
        same_row = and_(
            *(key == value for key, value in zip(store.keys, row[:n_keys], strict=True)),
            *(
                _stored_hash(column).is_not_distinct_from(stored_hash)
                for column, stored_hash in zip(store.columns, hashes, strict=True)
            ),
        )
        result = await session.execute(
            update(model)
            .where(same_row)
            .values(new_values)
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) == 1:
            changed[op_id] = changed.get(op_id, 0) + 1


async def clear_rows(store: RowStore, changed: dict[str, int], batch_size: int) -> int:
    """Clean every row of *store*, one batch per transaction; return the batch count."""
    sessionmaker = get_sessionmaker()
    after: Sequence[Any] | None = None
    batches = 0
    n_keys = len(store.keys)
    while True:
        async with sessionmaker() as session:
            rows = await read_batch(session, store, after, batch_size)
            if not rows:
                return batches
            batches += 1
            batch: dict[str, int] = {}
            await write_batch(session, store, rows, batch)
            await session.commit()
        for op_id, n in batch.items():
            changed[op_id] = changed.get(op_id, 0) + n
        after = tuple(rows[-1][:n_keys])
        if len(rows) < batch_size:
            return batches
