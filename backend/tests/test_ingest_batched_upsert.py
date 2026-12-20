# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An API file import reads, embeds and writes its operations in batches.

Before the fix each operation ran its own row lookup, its own embedding
call and its own flush, so an API file with a thousand operations made
thousands of database round trips and a thousand model calls. Now each
file reads the stored rows in a few ``IN`` queries, embeds all new or
changed texts in calls of up to 64 texts, and writes its rows 50 at a
time, pausing every 25 operations so the event loop stays free.

The tests count the statements the database receives for a small and a
large file: the reads and embedding calls stay the same, and the writes
add one statement per 50 operations. They also check the bad cases: a
service that gives back the wrong number of vectors, a clash with another
file, a typed operation with the same id, and a second tenant with the
same operation ids.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_engine, get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import embed as embed_module
from meho_backplane.operations.ingest import (
    EndpointDescriptorProto,
    OpIdCollision,
    _upsert,
    register_ingested_operations,
)
from meho_backplane.operations.ingest._upsert import build_upsert_context, upsert_operations
from meho_backplane.settings import get_settings

_CONNECTOR: dict[str, str] = {
    "product": "batchstore",
    "version": "1.0",
    "impl_id": "batchstore-rest",
}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_registry()
    yield
    clear_registry()
    get_settings.cache_clear()


def _vector(text: str) -> list[float]:
    """A vector that differs per text, so a row with another text's vector shows."""
    return [float(len(text) % 97)] + [0.5] * 383


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode.side_effect = lambda texts: [_vector(text) for text in texts]
    service.dimension = 384
    return service


def _proto(index: int, *, summary: str | None = None) -> EndpointDescriptorProto:
    return EndpointDescriptorProto(
        op_id=f"GET:/items{index}",
        method="GET",
        path=f"/items{index}",
        summary=summary or f"List items {index}",
        description="Description",
        tags=["items"],
        parameter_schema={"type": "object", "properties": {}},
        response_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
    )


@contextmanager
def _count_statements() -> Iterator[list[str]]:
    seen: list[str] = []

    def _on_execute(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", _on_execute)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _on_execute)


async def _import(
    embedding: AsyncMock,
    operations: list[EndpointDescriptorProto],
    *,
    spec_source: str = "items.yaml",
    tenant_id: uuid.UUID | None = None,
) -> Any:
    return await register_ingested_operations(
        **_CONNECTOR,
        spec_source=spec_source,
        operations=operations,
        tenant_id=tenant_id,
        embedding_service=embedding,
    )


async def _counted_import(
    embedding: AsyncMock, operations: list[EndpointDescriptorProto], **kw: Any
) -> int:
    with _count_statements() as seen:
        await _import(embedding, operations, **kw)
    return len(seen)


async def _rows(tenant_id: uuid.UUID | None = None) -> dict[str, EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        stmt = select(EndpointDescriptor).where(EndpointDescriptor.product == _CONNECTOR["product"])
        if tenant_id is None:
            stmt = stmt.where(EndpointDescriptor.tenant_id.is_(None))
        else:
            stmt = stmt.where(EndpointDescriptor.tenant_id == tenant_id)
        return {row.op_id: row for row in (await session.execute(stmt)).scalars()}


def _texts_embedded(embedding: AsyncMock) -> int:
    return sum(len(call.args[0]) for call in embedding.encode.await_args_list)


@pytest.mark.asyncio
async def test_statement_count_does_not_grow_with_the_number_of_operations(
    embedding: AsyncMock,
) -> None:
    """A first import, an unchanged repeat and a changed repeat, for 6 and 120 operations.

    The reads stay the same. The 120 operations are written in three parts
    of up to 50, so they cost two more write statements than 6 do.
    """
    counts: dict[int, list[int]] = {}
    for size in (6, 120):
        tenant = uuid.uuid4()
        first = [_proto(i) for i in range(size)]
        changed = [_proto(i, summary=f"Changed {i}") for i in range(size)]
        counts[size] = [
            await _counted_import(embedding, first, tenant_id=tenant),
            await _counted_import(embedding, first, tenant_id=tenant),
            await _counted_import(embedding, changed, tenant_id=tenant),
        ]
    extra_writes = 120 // _upsert._FLUSH_EVERY
    assert extra_writes == 2
    assert counts[120] == [count + extra_writes for count in counts[6]]
    assert all(count < 20 for count in counts[120])


@pytest.mark.asyncio
async def test_texts_are_embedded_in_batches_and_only_when_new_or_changed(
    embedding: AsyncMock,
) -> None:
    operations = [_proto(i) for i in range(130)]
    result = await _import(embedding, operations)

    assert result.inserted_count == 130
    assert [len(call.args[0]) for call in embedding.encode.await_args_list] == [64, 64, 2]
    embedding.encode_one.assert_not_awaited()
    rows = await _rows()
    assert len(rows) == 130
    # Each row has the vector of its own text, not of another one.
    for proto in operations:
        ctx = build_upsert_context(
            tenant_id=None,
            spec_source="items.yaml",
            proto=proto,
            now=rows[proto.op_id].created_at,
            **_CONNECTOR,
        )
        assert rows[proto.op_id].embedding == _vector(ctx.incoming_text)

    embedding.encode.reset_mock()
    again = await _import(embedding, operations)
    assert again.skipped_count == 130
    embedding.encode.assert_not_awaited()

    one_changed = [*operations[:-1], _proto(129, summary="A new summary")]
    changed = await _import(embedding, one_changed)
    assert (changed.updated_count, changed.skipped_count) == (1, 129)
    assert _texts_embedded(embedding) == 1


@pytest.mark.asyncio
async def test_an_empty_file_embeds_nothing(embedding: AsyncMock) -> None:
    result = await _import(embedding, [])
    assert (result.inserted_count, result.updated_count, result.skipped_count) == (0, 0, 0)
    embedding.encode.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_service_with_the_wrong_number_of_vectors_stores_nothing(
    embedding: AsyncMock,
) -> None:
    """One vector for three texts fails closed: no row gets another text's vector."""
    embedding.encode.side_effect = None
    embedding.encode.return_value = [[0.1] * 384]
    with pytest.raises(ValueError, match="1 vectors for 3 texts"):
        await _import(embedding, [_proto(i) for i in range(3)])
    assert await _rows() == {}


@pytest.mark.asyncio
async def test_a_failure_in_the_second_embedding_batch_stores_nothing(
    embedding: AsyncMock,
) -> None:
    """The first 64 texts embed, the next call fails: no row of the file is written."""
    calls: list[int] = []

    def _second_call_fails(texts: list[str]) -> list[list[float]]:
        calls.append(len(texts))
        if len(calls) == 2:
            raise RuntimeError("embedding service is down")
        return [_vector(text) for text in texts]

    embedding.encode.side_effect = _second_call_fails
    with pytest.raises(RuntimeError, match="embedding service is down"):
        await _import(embedding, [_proto(i) for i in range(70)])
    assert calls == [64, 6]
    assert await _rows() == {}


@pytest.mark.asyncio
async def test_one_import_inserts_updates_and_skips_together(embedding: AsyncMock) -> None:
    """Old rows kept, one changed and one new op: one embedding call for the two texts."""
    await _import(embedding, [_proto(i) for i in range(3)])
    embedding.encode.reset_mock()

    result = await _import(
        embedding, [_proto(0), _proto(1, summary="Changed one"), _proto(2), _proto(3)]
    )

    assert (result.inserted_count, result.updated_count, result.skipped_count) == (1, 1, 2)
    assert [len(call.args[0]) for call in embedding.encode.await_args_list] == [2]
    rows = await _rows()
    assert set(rows) == {f"GET:/items{i}" for i in range(4)}
    assert rows["GET:/items1"].summary == "Changed one"


@pytest.mark.asyncio
async def test_the_test_stub_gives_one_zero_vector_per_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEHO_TEST_STUB_DESCRIPTOR_EMBEDDING", "true")
    get_settings.cache_clear()
    vectors = await embed_module.encode_endpoint_texts(["a", "b", "c"])
    assert vectors == [[0.0] * 384] * 3
    assert await embed_module.encode_endpoint_texts([]) == []


@pytest.mark.asyncio
async def test_a_clash_with_another_file_raises_before_any_embedding_or_write(
    embedding: AsyncMock,
) -> None:
    await _import(embedding, [_proto(0)], spec_source="first.yaml")
    before = await _rows()
    embedding.encode.reset_mock()

    with pytest.raises(OpIdCollision):
        await _import(
            embedding,
            [_proto(5), _proto(0, summary="Other file")],
            spec_source="second.yaml",
        )
    embedding.encode.assert_not_awaited()
    after = await _rows()
    assert set(after) == {"GET:/items0"}
    assert after["GET:/items0"].summary == before["GET:/items0"].summary


@pytest.mark.asyncio
async def test_a_second_tenant_with_the_same_ids_is_never_read_or_changed(
    embedding: AsyncMock,
) -> None:
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    await _import(embedding, [_proto(i) for i in range(3)], tenant_id=tenant_a)
    before_a = {op: (row.summary, row.updated_at) for op, row in (await _rows(tenant_a)).items()}

    result = await _import(
        embedding, [_proto(i, summary="Tenant B") for i in range(3)], tenant_id=tenant_b
    )

    # Tenant B starts from nothing: the rows of tenant A are not its rows.
    assert result.inserted_count == 3
    after_a = {op: (row.summary, row.updated_at) for op, row in (await _rows(tenant_a)).items()}
    assert after_a == before_a
    assert {row.summary for row in (await _rows(tenant_b)).values()} == {"Tenant B"}
    # The built-in scope (no tenant) has none of them.
    assert await _rows(None) == {}


@pytest.mark.asyncio
async def test_a_second_tenant_written_in_several_parts_never_touches_the_first(
    embedding: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writes in parts of 2 rows keep each tenant's rows apart."""
    monkeypatch.setattr(_upsert, "_FLUSH_EVERY", 2)
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    await _import(embedding, [_proto(i) for i in range(7)], tenant_id=tenant_a)
    before_a = {op: (row.summary, row.updated_at) for op, row in (await _rows(tenant_a)).items()}

    result = await _import(
        embedding, [_proto(i, summary="Tenant B") for i in range(7)], tenant_id=tenant_b
    )

    assert result.inserted_count == 7
    after_a = {op: (row.summary, row.updated_at) for op, row in (await _rows(tenant_a)).items()}
    assert after_a == before_a
    rows_b = await _rows(tenant_b)
    assert len(rows_b) == 7
    assert {row.summary for row in rows_b.values()} == {"Tenant B"}


@pytest.mark.asyncio
async def test_a_failure_after_the_first_written_part_stores_nothing(
    embedding: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first 50 rows are already sent when the 61st fails: the import stores none."""
    real_build = _upsert._build_new_descriptor
    built: list[str] = []

    def _fails_at_61(ctx: Any, embedding_vector: list[float]) -> EndpointDescriptor:
        built.append(ctx.proto.op_id)
        if len(built) == 61:
            raise RuntimeError("row 61 is broken")
        return real_build(ctx, embedding_vector)

    monkeypatch.setattr(_upsert, "_build_new_descriptor", _fails_at_61)
    with pytest.raises(RuntimeError, match="row 61 is broken"):
        await _import(embedding, [_proto(i) for i in range(80)])
    assert len(built) == 61
    assert await _rows() == {}


@pytest.mark.asyncio
async def test_the_loop_gets_a_turn_every_25_operations() -> None:
    """Another task runs once per 25 operations, and never before the 25th."""
    turns = 0
    stop = asyncio.Event()

    async def _other_task() -> None:
        nonlocal turns
        while not stop.is_set():
            turns += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(_other_task())
    await asyncio.sleep(0)
    started = turns
    for index in range(24):
        await _upsert.let_loop_run(index)
    assert turns == started
    for index in range(24, 100):
        await _upsert.let_loop_run(index)
    assert turns == started + 4
    stop.set()
    await other


@pytest.mark.asyncio
async def test_lookups_split_over_several_in_queries_give_the_same_result(
    embedding: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_upsert, "_LOOKUP_BATCH", 2)
    operations = [_proto(i) for i in range(7)]
    await _import(embedding, operations)
    again = await _import(embedding, [*operations[:6], _proto(6, summary="New")])
    assert (again.skipped_count, again.updated_count, again.inserted_count) == (6, 1, 0)


@pytest.mark.asyncio
async def test_a_typed_row_with_the_same_id_is_refused_and_the_rest_written(
    embedding: AsyncMock,
) -> None:
    async with get_sessionmaker()() as session:
        ctx = build_upsert_context(
            tenant_id=None, spec_source="x.yaml", proto=_proto(1), now=_now(), **_CONNECTOR
        )
        await upsert_operations(session, [ctx], embedding_service=embedding)
        typed = (await _rows_in(session))["GET:/items1"]
        typed.source_kind = "typed"
        typed.tags = ["typed"]
        await session.commit()
    embedding.encode.reset_mock()

    result = await _import(embedding, [_proto(0), _proto(1), _proto(2)])

    assert result.inserted_count == 2
    assert [op.op_id for op in result.refused_ops] == ["GET:/items1"]
    assert _texts_embedded(embedding) == 2
    rows = await _rows()
    assert rows["GET:/items1"].source_kind == "typed"
    assert rows["GET:/items1"].tags == ["typed"]


@pytest.mark.asyncio
async def test_an_operation_named_twice_gets_the_vector_of_its_last_text(
    embedding: AsyncMock,
) -> None:
    """The second write of one id sees the first and embeds its own text."""
    now = _now()
    first = build_upsert_context(
        tenant_id=None, spec_source="items.yaml", proto=_proto(0), now=now, **_CONNECTOR
    )
    second = build_upsert_context(
        tenant_id=None,
        spec_source="items.yaml",
        proto=_proto(0, summary="A much longer second summary"),
        now=now,
        **_CONNECTOR,
    )
    async with get_sessionmaker()() as session:
        outcomes = await upsert_operations(session, [first, second], embedding_service=embedding)
        await session.commit()
    assert [outcome[0] for outcome in outcomes] == ["inserted", "updated"]
    row = (await _rows())["GET:/items0"]
    assert row.summary == "A much longer second summary"
    assert row.embedding == _vector(second.incoming_text)


@pytest.mark.asyncio
async def test_operations_of_two_connectors_in_one_call_are_refused(
    embedding: AsyncMock,
) -> None:
    now = _now()
    contexts = [
        build_upsert_context(
            tenant_id=tenant, spec_source="items.yaml", proto=_proto(0), now=now, **_CONNECTOR
        )
        for tenant in (None, uuid.uuid4())
    ]
    async with get_sessionmaker()() as session:
        with pytest.raises(ValueError, match="one connector and tenant"):
            await upsert_operations(session, contexts, embedding_service=embedding)
    embedding.encode.assert_not_awaited()


def _now() -> datetime:
    return datetime.now(UTC)


async def _rows_in(session: Any) -> dict[str, EndpointDescriptor]:
    stmt = select(EndpointDescriptor).where(EndpointDescriptor.product == _CONNECTOR["product"])
    return {row.op_id: row for row in (await session.execute(stmt)).scalars()}
