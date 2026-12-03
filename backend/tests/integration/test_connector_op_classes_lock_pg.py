# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check of the row lock in the start step for marked classes.

At start, MEHO stores the class that a package marked for its own
connector (:mod:`meho_backplane.operations.ingest.connector_op_classes`).
The step locks the rows it may change and decides, writes and warns only
from the locked values. A row that has another secret class keeps it, and
one warning line names both classes, in both orders: an ingest that saves
its class between the first read and the lock, and an ingest that saved it
before the start. SQLite has no row locks, so this check needs a real
PostgreSQL.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import structlog
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import declare_op_classes
from meho_backplane.operations.ingest.connector_op_classes import apply_connector_op_classes
from tests._op_class_state import kept_op_class_state

_OP_ID = "POST:/v1/users"


async def _seed(product: str) -> uuid.UUID:
    """Store one row an earlier ingest wrote, with no class."""
    row_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                id=row_id,
                tenant_id=None,
                product=product,
                version="1.0",
                impl_id=f"{product}-rest",
                op_id=_OP_ID,
                source_kind="ingested",
                method="POST",
                path="/v1/users",
                handler_ref=None,
                summary="ingested row",
                description="ingested row",
                tags=[],
                parameter_schema={"type": "object"},
                safety_level="caution",
                requires_approval=False,
                is_enabled=True,
                created_at=now,
                updated_at=now,
            )
        )
    return row_id


async def _save_class(row_id: uuid.UUID, op_class: str, *, wait_ms: int | None = None) -> None:
    """Save *op_class* on the row in its own transaction, like an ingest does."""
    async with get_sessionmaker()() as session, session.begin():
        if wait_ms is not None:
            await session.execute(text(f"SET LOCAL lock_timeout = '{wait_ms}ms'"))
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.id == row_id)
            .values(op_class=op_class)
        )


async def _stored_class(row_id: uuid.UUID) -> str | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(
            select(EndpointDescriptor.op_class).where(EndpointDescriptor.id == row_id)
        )


async def _remove(row_id: uuid.UUID) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(delete(EndpointDescriptor).where(EndpointDescriptor.id == row_id))


def _kept_warnings(logs: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [
        (entry["op_id"], entry["stored_class"], entry["declared_class"])
        for entry in logs
        if entry["event"] == "connector_op_class_not_stored"
    ]


class _IngestSavesBeforeTheLock:
    """A start session in which an ingest saves ``credential_read`` after the first read."""

    def __init__(self, session: AsyncSession, row_id: uuid.UUID) -> None:
        self._session = session
        self._row_id = row_id
        self._calls = 0

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._calls += 1
        if self._calls == 2:
            await _save_class(self._row_id, "credential_read")
        return await self._session.execute(statement, *args, **kwargs)


@pytest.mark.asyncio
async def test_an_ingest_between_the_read_and_the_lock_gives_one_warning(pg_engine: None) -> None:
    row_id = await _seed("lockgap")
    try:
        with kept_op_class_state():
            declare_op_classes(
                credential_write=(_OP_ID,), product="lockgap", impl_id="lockgap-rest"
            )
            with structlog.testing.capture_logs() as logs:
                async with get_sessionmaker()() as session, session.begin():
                    changed = await apply_connector_op_classes(
                        cast(AsyncSession, _IngestSavesBeforeTheLock(session, row_id))
                    )
                    # The start holds the row lock until it commits.
                    with pytest.raises(DBAPIError, match="lock timeout"):
                        await _save_class(row_id, "credential_mint", wait_ms=200)

        assert changed == 0
        assert await _stored_class(row_id) == "credential_read"
        assert _kept_warnings(logs) == [(_OP_ID, "credential_read", "credential_write")]
    finally:
        await _remove(row_id)


@pytest.mark.asyncio
async def test_an_ingest_that_saved_first_gives_one_warning_at_start(pg_engine: None) -> None:
    row_id = await _seed("lockafter")
    try:
        await _save_class(row_id, "credential_read")
        with kept_op_class_state():
            declare_op_classes(
                credential_write=(_OP_ID,), product="lockafter", impl_id="lockafter-rest"
            )
            with structlog.testing.capture_logs() as logs:
                async with get_sessionmaker()() as session, session.begin():
                    changed = await apply_connector_op_classes(session)

        assert changed == 0
        assert await _stored_class(row_id) == "credential_read"
        assert _kept_warnings(logs) == [(_OP_ID, "credential_read", "credential_write")]
    finally:
        await _remove(row_id)
