# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check of the connector lock of the start step for marked classes.

At start, MEHO stores the class that a package marked for its own
connector (:mod:`meho_backplane.operations.ingest.connector_op_classes`).
The start step and an ingest of the same connector take one lock per
connector, so they never run at the same time. A row that has another
secret class keeps it, and one warning line names both classes, in both
orders: an ingest that holds the lock when the start begins, and an ingest
that saved before the start. Two rows written in either order end with no
error on either side. SQLite has no advisory locks, so this check needs a
real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import declare_op_classes
from meho_backplane.operations import typed_register
from meho_backplane.operations.ingest import (
    connector_op_classes,
    parse_openapi,
    register_ingested_operations,
)
from meho_backplane.operations.ingest.connector_op_classes import (
    apply_connector_op_classes,
    lock_connector_op_classes,
)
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


async def _save_class(row_id: uuid.UUID, op_class: str) -> None:
    """Save *op_class* on the row in its own transaction."""
    async with get_sessionmaker()() as session, session.begin():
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


async def _start_step_in(session: AsyncSession) -> int:
    return await apply_connector_op_classes(session)


async def _seed_op(product: str, op_id: str) -> uuid.UUID:
    row_id = await _seed(product)
    method, path = op_id.split(":", 1)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.id == row_id)
            .values(op_id=op_id, method=method, path=path)
        )
    return row_id


async def _ingest_writes(product: str, writes: list[tuple[uuid.UUID, str]]) -> None:
    """Write classes like an ingest: take the connector's lock, then write in file order."""
    async with get_sessionmaker()() as session, session.begin():
        await lock_connector_op_classes(session, product=product, impl_id=f"{product}-rest")
        for row_id, op_class in writes:
            await session.execute(
                update(EndpointDescriptor)
                .where(EndpointDescriptor.id == row_id)
                .values(op_class=op_class)
            )


async def _still_waiting(task: asyncio.Task[Any]) -> bool:
    await asyncio.sleep(0.5)
    return not task.done()


@pytest.mark.asyncio
async def test_an_ingest_that_holds_the_lock_gives_one_warning_at_start(pg_engine: None) -> None:
    row_id = await _seed("lockheld")
    try:
        with kept_op_class_state():
            declare_op_classes(
                credential_write=(_OP_ID,), product="lockheld", impl_id="lockheld-rest"
            )
            with structlog.testing.capture_logs() as logs:
                async with get_sessionmaker()() as ingest, ingest.begin():
                    await lock_connector_op_classes(
                        ingest, product="lockheld", impl_id="lockheld-rest"
                    )
                    await ingest.execute(
                        update(EndpointDescriptor)
                        .where(EndpointDescriptor.id == row_id)
                        .values(op_class="credential_read")
                    )
                    start = asyncio.create_task(_run_start())
                    assert await _still_waiting(start)
                changed = await start

        assert changed == 0
        assert await _stored_class(row_id) == "credential_read"
        assert _kept_warnings(logs) == [(_OP_ID, "credential_read", "credential_write")]
    finally:
        await _remove(row_id)


async def _run_start() -> int:
    async with get_sessionmaker()() as session, session.begin():
        return await _start_step_in(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True], ids=["id-order", "reverse-id-order"])
async def test_start_and_an_ingest_with_two_rows_end_without_error(
    pg_engine: None, reverse: bool
) -> None:
    first = await _seed_op("locktwo", "POST:/v1/a")
    second = await _seed_op("locktwo", "POST:/v1/b")
    low, high = sorted([first, second])
    order = [high, low] if reverse else [low, high]
    try:
        with kept_op_class_state():
            declare_op_classes(
                credential_write=("POST:/v1/a", "POST:/v1/b"),
                product="locktwo",
                impl_id="locktwo-rest",
            )
            # The ingest holds the lock first; the start waits for it.
            async with get_sessionmaker()() as ingest, ingest.begin():
                await lock_connector_op_classes(ingest, product="locktwo", impl_id="locktwo-rest")
                await ingest.execute(
                    update(EndpointDescriptor)
                    .where(EndpointDescriptor.id == order[0])
                    .values(op_class="write")
                )
                start = asyncio.create_task(_run_start())
                assert await _still_waiting(start)
                await ingest.execute(
                    update(EndpointDescriptor)
                    .where(EndpointDescriptor.id == order[1])
                    .values(op_class="write")
                )
            assert await start == 2

            # The start holds the lock first; the ingest waits until it commits.
            async with get_sessionmaker()() as session, session.begin():
                await _start_step_in(session)
                ingest_task = asyncio.create_task(
                    _ingest_writes("locktwo", [(row, "write") for row in order])
                )
                assert await _still_waiting(ingest_task)
            await ingest_task

        assert await _stored_class(low) == "write"
        assert await _stored_class(high) == "write"
    finally:
        await _remove(first)
        await _remove(second)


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


_SPEC = """
openapi: 3.0.3
info: {title: t, version: '1.0'}
paths:
  /v1/users:
    post:
      responses: {'200': {description: ok}}
"""


@pytest.mark.asyncio
async def test_an_ingest_waits_until_the_start_commits(pg_engine: None) -> None:
    embedder = AsyncMock()
    embedder.encode_one.return_value = [0.25] * 384
    embedder.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedder.dimension = 384
    try:
        with kept_op_class_state():
            declare_op_classes(write=(_OP_ID,), product="lockreal", impl_id="lockreal-rest")
            async with get_sessionmaker()() as session, session.begin():
                await _start_step_in(session)
                ingest = asyncio.create_task(
                    register_ingested_operations(
                        product="lockreal",
                        version="1.0",
                        impl_id="lockreal-rest",
                        spec_source="t.yaml",
                        operations=parse_openapi("file:///t.yaml", content=_SPEC),
                        embedding_service=embedder,
                    )
                )
                assert await _still_waiting(ingest)
            result = await ingest

        assert result.inserted_count == 1
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                delete(EndpointDescriptor).where(EndpointDescriptor.product == "lockreal")
            )


async def _lock_is_free(product: str) -> bool:
    async with get_sessionmaker()() as session, session.begin():
        return bool(
            await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:k)"),
                {"k": connector_op_classes._lock_key(product, f"{product}-rest")},
            )
        )


@pytest.mark.asyncio
async def test_the_start_releases_the_connector_lock_when_it_commits(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(typed_register, "_TYPED_OP_REGISTRARS", [])
    monkeypatch.setattr(typed_register, "assert_connector_declarations_valid", AsyncMock())
    with kept_op_class_state():
        declare_op_classes(write=(_OP_ID,), product="lockend", impl_id="lockend-rest")
        async with typed_register.operation_catalog_write():
            assert not await _lock_is_free("lockend")
        assert await _lock_is_free("lockend")


@pytest.mark.asyncio
async def test_an_ingest_locks_the_row_and_warns_when_another_writer_saved_a_secret_class(
    pg_engine: None,
) -> None:
    """Two PG sessions: a writer without the advisory lock commits a secret class first;
    the ingest's FOR UPDATE lookup sees it, keeps it, and logs one warning naming both."""
    row_id = await _seed("lockrow")
    embedder = AsyncMock()
    embedder.encode_one.return_value = [0.25] * 384
    embedder.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedder.dimension = 384
    try:
        with kept_op_class_state():
            declare_op_classes(credential_read=(_OP_ID,), product="lockrow", impl_id="lockrow-rest")
            with structlog.testing.capture_logs() as logs:
                async with get_sessionmaker()() as writer, writer.begin():
                    await writer.execute(
                        update(EndpointDescriptor)
                        .where(EndpointDescriptor.id == row_id)
                        .values(op_class="credential_write")
                    )
                    ingest = asyncio.create_task(
                        register_ingested_operations(
                            product="lockrow",
                            version="1.0",
                            impl_id="lockrow-rest",
                            spec_source="t.yaml",
                            operations=parse_openapi("file:///t.yaml", content=_SPEC),
                            embedding_service=embedder,
                        )
                    )
                    assert await _still_waiting(ingest)
                await ingest

        assert await _stored_class(row_id) == "credential_write"
        warned = [
            (entry["op_id"], entry["stored_class"], entry["incoming_class"])
            for entry in logs
            if entry["event"] == "ingest_secret_class_kept"
        ]
        assert warned == [(_OP_ID, "credential_write", "credential_read")]
    finally:
        await _remove(row_id)


@pytest.mark.asyncio
async def test_a_tenant_import_waits_for_concurrent_builtin_registration_and_refuses(
    pg_engine: None,
) -> None:
    """Two overlapping PG transactions on an unmarked connector: built-in typed
    registration holds the connector lock while inserting a built-in op; a
    concurrent tenant import blocks on that exact advisory lock (verified via
    ``pg_locks``), then sees the committed built-in row and refuses without
    storing any ingested rows."""
    from meho_backplane.operations.ingest.import_guard import (
        TenantImportOfBuiltinConnectorError,
    )

    product = "lockbuiltin"
    impl_id = f"{product}-rest"
    tenant_id = uuid.uuid4()
    embedder = AsyncMock()
    embedder.encode_one.return_value = [0.25] * 384
    embedder.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedder.dimension = 384
    try:
        async with get_sessionmaker()() as reg_session, reg_session.begin():
            await typed_register.register_typed_operation(
                product=product,
                version="1.0",
                impl_id=impl_id,
                op_id=f"{product}.items.list",
                method="GET",
                path="/v1/items",
                handler_ref="meho_backplane.connectors.harbor.ops:list_robots",
                summary="List items",
                description="List items",
                tags=["items"],
                parameter_schema={"type": "object"},
                safety_level="safe",
                requires_approval=False,
                session=reg_session,
                commit=False,
                embedding_service=embedder,
            )
            async with get_sessionmaker()() as ingest_session:
                ingest_pid = await ingest_session.scalar(text("SELECT pg_backend_pid()"))
                ingest = asyncio.create_task(
                    register_ingested_operations(
                        product=product,
                        version="1.0",
                        impl_id=impl_id,
                        tenant_id=tenant_id,
                        spec_source="t.yaml",
                        operations=parse_openapi("file:///t.yaml", content=_SPEC),
                        session=ingest_session,
                        commit=False,
                        embedding_service=embedder,
                    )
                )
                lock_key = connector_op_classes._lock_key(product, impl_id)
                lock_classid = (lock_key >> 32) & 0xFFFF_FFFF
                lock_objid = lock_key & 0xFFFF_FFFF
                waiting = False
                for _ in range(40):
                    async with get_sessionmaker()() as probe:
                        waiting = bool(
                            await probe.scalar(
                                text(
                                    "SELECT EXISTS ("
                                    "  SELECT 1 FROM pg_locks"
                                    "  WHERE locktype = 'advisory'"
                                    "    AND pid = :pid"
                                    "    AND classid = :cid AND objid = :oid"
                                    "    AND NOT granted"
                                    ")"
                                ),
                                {"pid": ingest_pid, "cid": lock_classid, "oid": lock_objid},
                            )
                        )
                    if waiting:
                        break
                    await asyncio.sleep(0.05)
                assert waiting, "tenant import did not block on the connector advisory lock"
                assert not ingest.done()
                await reg_session.commit()

                with pytest.raises(TenantImportOfBuiltinConnectorError):
                    await ingest

        async with get_sessionmaker()() as check:
            ingested = (
                await check.execute(
                    select(EndpointDescriptor.op_id).where(
                        EndpointDescriptor.product == product,
                        EndpointDescriptor.source_kind == "ingested",
                    )
                )
            ).all()
        assert ingested == []
    finally:
        async with get_sessionmaker()() as cleanup, cleanup.begin():
            await cleanup.execute(
                delete(EndpointDescriptor).where(EndpointDescriptor.product == product)
            )
