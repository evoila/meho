# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check: two imports of one connector that overlap.

The first import updates the file of a source. The second brings the old
bytes of that file from a new address. The second import reads the stored
checksum under the connector lock, after the first import committed its
new checksum. So its old bytes are not "the same file" any more, and it is
refused as a clash: the update stays. SQLite has no advisory locks, so
this check needs a real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, SpecProvenance
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.exceptions import OpIdCollision
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.openapi import parse_openapi
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.register_ingested import register_ingested_specs
from meho_backplane.operations.ingest.source_replacement import SourceClaim

_PRODUCT = "replacelock"
_CONNECTOR = {"product": _PRODUCT, "version": "1.0", "impl_id": "replacelock-rest"}
_FIRST = "file:///home/alice/specs/replacelock.yaml"
_SECOND = "file:///tmp/import-7/replacelock.yaml"
_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")

_SPEC = """
openapi: 3.0.3
info:
  title: Replace lock
  version: "1.0"
paths:
  /items:
    get:
      operationId: listItems
      summary: List items
      responses:
        "200":
          description: The items.
"""
_CHANGED_SPEC = _SPEC.replace("List items", "List all items")


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _person() -> Operator:
    return Operator(
        sub="importer",
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
        principal_kind=PrincipalKind.USER,
    )


def _service(monkeypatch: pytest.MonkeyPatch) -> IngestionPipelineService:
    service = IngestionPipelineService(
        _person(), sessionmaker=get_sessionmaker(), embedding_service=_embedding()
    )

    async def _no_grouping(**_kwargs: Any) -> GroupingResult:
        return GroupingResult(
            connector_id="replacelock-rest-1.0",
            groups_created=0,
            operations_assigned=0,
            operations_unassigned=0,
            llm_call_count=0,
            llm_duration_ms=0.0,
        )

    monkeypatch.setattr(service, "_run_grouping_phase", _no_grouping)
    return service


async def _still_waiting(task: asyncio.Task[Any]) -> bool:
    await asyncio.sleep(0.5)
    return not task.done()


async def _clean() -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            delete(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
        )
        await session.execute(delete(SpecProvenance).where(SpecProvenance.product == _PRODUCT))
    clear_registry()


@pytest.mark.asyncio
async def test_old_bytes_from_a_new_address_wait_and_then_clash_with_the_update(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _clean()
    try:
        await _service(monkeypatch).ingest(
            **_CONNECTOR, specs=[SpecSource(uri=_FIRST, content=_SPEC)], tenant_id=None
        )
        changed_sha = hashlib.sha256(_CHANGED_SPEC.encode()).hexdigest()

        # The first import holds the connector lock while it writes the update.
        async with get_sessionmaker()() as first, first.begin():
            await register_ingested_specs(
                [(_FIRST, parse_openapi(_FIRST, content=_CHANGED_SPEC))],
                **_CONNECTOR,
                base_url=None,
                tenant_id=None,
                session=first,
                embedding_service=_embedding(),
                register_shim=False,
                operator=_person(),
                claims=[SourceClaim(uri=_FIRST, sha256=changed_sha, origin="inline")],
            )
            second = asyncio.create_task(
                _service(monkeypatch).ingest(
                    **_CONNECTOR, specs=[SpecSource(uri=_SECOND, content=_SPEC)], tenant_id=None
                )
            )
            assert await _still_waiting(second)

        with pytest.raises(OpIdCollision) as refused:
            await second

        assert refused.value.existing_spec_source == _FIRST
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
                )
            ).scalar_one()
            stored = (
                await session.execute(
                    select(SpecProvenance).where(SpecProvenance.product == _PRODUCT)
                )
            ).scalar_one()
        assert row.tags[-1] == f"spec:{_FIRST}"
        assert row.summary == "List all items"
        assert (stored.uri, stored.sha256) == (_FIRST, changed_sha)
    finally:
        await _clean()
