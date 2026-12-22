# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A group counts as confirmed by the pack only when the pack's answers are stored.

The connector here has two API files. The pack's overlay names the operations
of both, and one import can bring only one of the files.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.group_attributes import (
    DIFFERS_FROM_PACK_FACT,
    OPERATION_CHANGED_FACT,
)
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.settings import get_settings

from .test_operations_ingest_group_attributes import (
    _CATALOG_HEAD,
    _CONNECTOR_ID,
    _IMPL_ID,
    _PRODUCT,
    _PROPOSE,
    _VERSION,
    _changed_answers_audit,
    _overlay_entry,
    _serve_catalog,
    _StubLlm,
)

_PACK = f"pack:{_PRODUCT}/{_VERSION}"
_LIST = "GET:/items"
_PUT = "PUT:/things"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007327")
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007328")

_ITEMS = """
openapi: 3.0.3
info: {title: Items, version: "1.0"}
paths:
  /items:
    get:
      operationId: listItems
      summary: List items
      responses: {"200": {description: The items.}}
"""
_ITEMS_CHANGED = _ITEMS.replace(
    "      responses:",
    "      parameters:\n"
    "        - {name: page, in: query, required: false, schema: {type: integer}}\n"
    "      responses:",
)
_THINGS = """
openapi: 3.0.3
info: {title: Things, version: "1.0"}
paths:
  /things:
    put:
      operationId: putThing
      summary: Store a thing
      responses: {"200": {description: Stored.}}
"""


def _overlay(**put_answers: str) -> str:
    return (
        _CATALOG_HEAD
        + "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read")
        + _overlay_entry("PUT", "/things", **put_answers)
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_registry()
    yield
    clear_registry()
    get_settings.cache_clear()


def _person(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="person-7327",
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


async def _import(
    *files: tuple[str, str], llm: list[str] | None = None, tenant_id: uuid.UUID = _TENANT
) -> None:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedding.dimension = 384
    stub = _StubLlm(llm or [])
    await IngestionPipelineService(
        _person(tenant_id),
        sessionmaker=get_sessionmaker(),
        embedding_service=embedding,
        llm_client_factory=lambda: stub,
    ).ingest(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        specs=[SpecSource(uri=name, content=text) for name, text in files],
        tenant_id=tenant_id,
    )


async def _import_both_and_confirm(tenant_id: uuid.UUID = _TENANT) -> None:
    await _import(
        ("items.yaml", _ITEMS),
        ("things.yaml", _THINGS),
        llm=[_PROPOSE, json.dumps({_LIST: "items", _PUT: "items"})],
        tenant_id=tenant_id,
    )
    await ReviewService(_person(tenant_id)).confirm_group_attributes(
        _CONNECTOR_ID, "items", tenant_id=tenant_id, answers=None
    )


async def _mark(tenant_id: uuid.UUID = _TENANT) -> str | None:
    async with get_sessionmaker()() as session:
        group = (
            await session.execute(
                select(OperationGroup).where(
                    OperationGroup.product == _PRODUCT, OperationGroup.tenant_id == tenant_id
                )
            )
        ).scalar_one()
    assert (group.attributes_confirmed_by is None) == (group.attributes_confirmed_at is None)
    return group.attributes_confirmed_by


async def _stored(op_id: str) -> EndpointDescriptor:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.product == _PRODUCT,
                    EndpointDescriptor.tenant_id == _TENANT,
                    EndpointDescriptor.op_id == op_id,
                )
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_a_different_stored_answer_of_the_other_file_gives_no_pack_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()
    assert (await _stored(_PUT)).interrupts_service is False

    _serve_catalog(monkeypatch, _overlay(interrupts_service="true"))
    await _import(("items.yaml", _ITEMS))

    assert (await _stored(_PUT)).interrupts_service is False
    assert await _mark() is None
    [audit] = await _changed_answers_audit()
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert audit.payload["changes"] == [
        {
            "op_id": _PUT,
            "fact": DIFFERS_FROM_PACK_FACT,
            "value_before": False,
            "value_after": True,
        }
    ]


@pytest.mark.asyncio
async def test_the_pack_mark_goes_when_a_new_overlay_differs_from_a_stored_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _overlay())
    await _import(
        ("items.yaml", _ITEMS),
        ("things.yaml", _THINGS),
        llm=[_PROPOSE, json.dumps({_LIST: "items", _PUT: "items"})],
    )
    assert await _mark() == _PACK

    _serve_catalog(monkeypatch, _overlay(changes_rights="true"))
    await _import(("items.yaml", _ITEMS))
    assert await _mark() is None

    # The other file brings the pack's answer, so the pack stands behind all of them.
    await _import(("things.yaml", _THINGS))
    assert (await _stored(_PUT)).changes_rights is True
    assert await _mark() == _PACK


@pytest.mark.asyncio
async def test_the_pack_mark_is_set_when_every_stored_answer_is_the_packs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()

    _serve_catalog(monkeypatch, _overlay())
    await _import(("items.yaml", _ITEMS))

    assert await _mark() == _PACK
    [audit] = await _changed_answers_audit()
    assert audit.payload["cleared_confirmed_by"] == "person-7327"


@pytest.mark.asyncio
async def test_an_import_of_one_tenant_leaves_the_mark_of_another_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()
    await _import_both_and_confirm(_OTHER_TENANT)

    _serve_catalog(monkeypatch, _overlay(interrupts_service="true"))
    await _import(("items.yaml", _ITEMS))

    assert await _mark() is None
    assert await _mark(_OTHER_TENANT) == "person-7327"


@pytest.mark.asyncio
async def test_the_audit_row_names_a_changed_operation_whose_answers_stay_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()

    _serve_catalog(
        monkeypatch,
        _CATALOG_HEAD
        + "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read"),
    )
    await _import(("items.yaml", _ITEMS_CHANGED))

    assert await _mark() is None
    [audit] = await _changed_answers_audit()
    assert audit.payload["changes"] == [
        {
            "op_id": _LIST,
            "fact": OPERATION_CHANGED_FACT,
            "value_before": False,
            "value_after": True,
        }
    ]


@pytest.mark.asyncio
async def test_the_audit_row_names_an_operation_with_no_stored_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product == _PRODUCT, EndpointDescriptor.op_id == _PUT)
            .values(effect=None)
        )
        await session.commit()

    await _import(("items.yaml", _ITEMS))

    assert await _mark() is None
    [audit] = await _changed_answers_audit()
    assert {change["op_id"] for change in audit.payload["changes"]} == {_PUT}


@pytest.mark.asyncio
async def test_the_pack_mark_goes_when_a_later_overlay_stops_naming_an_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _overlay())
    await _import(
        ("items.yaml", _ITEMS),
        ("things.yaml", _THINGS),
        llm=[_PROPOSE, json.dumps({_LIST: "items", _PUT: "items"})],
    )
    assert await _mark() == _PACK

    _serve_catalog(
        monkeypatch,
        _CATALOG_HEAD
        + "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read"),
    )
    await _import(("items.yaml", _ITEMS))

    assert await _mark() is None
    assert await _changed_answers_audit() == []


@pytest.mark.asyncio
async def test_the_pack_mark_goes_when_a_later_overlay_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _overlay())
    await _import(
        ("items.yaml", _ITEMS),
        ("things.yaml", _THINGS),
        llm=[_PROPOSE, json.dumps({_LIST: "items", _PUT: "items"})],
    )
    assert await _mark() == _PACK

    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(("items.yaml", _ITEMS))

    assert await _mark() is None
    assert await _changed_answers_audit() == []


@pytest.mark.asyncio
async def test_a_persons_mark_stays_when_a_partial_or_empty_overlay_leaves_ops_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import_both_and_confirm()
    assert await _mark() == "person-7327"

    _serve_catalog(
        monkeypatch,
        _CATALOG_HEAD
        + "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read"),
    )
    await _import(("items.yaml", _ITEMS))

    assert await _mark() == "person-7327"
    assert await _changed_answers_audit() == []

    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(("items.yaml", _ITEMS))

    assert await _mark() == "person-7327"
    assert await _changed_answers_audit() == []
