# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check: a console write that names no copy picks its copy once.

The confirm of a group, the confirm of the line "Operations in no group"
and the edit of one operation read the copies of the connector id one time,
in the transaction that writes, and write to exactly that copy. Each test
opens two sessions: the write runs in one, and a tenant import commits in
the other between the pick of the copy and the write. PostgreSQL's default
isolation lets the write see that import, so the write answers ``409`` with
the copies, and both copies are unchanged. SQLite runs one write at a time,
so this check needs a real PostgreSQL.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from meho_backplane.api.v1.connectors_group_attributes import (
    ConfirmGroupAttributesBody,
    confirm_group_attributes,
)
from meho_backplane.api.v1.connectors_ingest import apply_op_edit
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    EndpointDescriptor,
    OperationGroup,
    OperationPolicyOverride,
    Tenant,
)
from meho_backplane.operations.ingest import AmbiguousConnectorScopeError
from meho_backplane.operations.ingest import service as service_module
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.api_schemas import EditOpBody, SpecSource
from meho_backplane.operations.ingest.connector_copies import ConnectorCopy
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.service import ReviewService

_VERSION = "1.0"
_TENANT = uuid.UUID("22222222-2222-2222-2222-222222222222")
_GROUPED = "GET:/items"
_LOOSE = "GET:/loose"
_SPEC = """
openapi: 3.0.3
info: {title: Items, version: "1.0"}
paths:
  /items:
    get:
      operationId: listItems
      summary: List the items
      responses: {"200": {description: The items.}}
  /loose:
    get:
      operationId: listLoose
      summary: List the loose items
      responses: {"200": {description: The loose items.}}
"""
_PROPOSE = json.dumps(
    [
        {
            "group_key": "items",
            "name": "Items",
            "when_to_use": (
                "Use when the operator lists the items of the service. "
                "Covers every read of the item list."
            ),
        }
    ]
)
_ASSIGN = json.dumps({_GROUPED: "items", _LOOSE: "none"})


class _GroupingModel:
    """The grouping model of the import: the group, then the assignment, then no new group."""

    def __init__(self) -> None:
        self._answers = [_PROPOSE, _ASSIGN]

    async def generate_json(
        self, *, system_prompt: str, user_prompt: str, max_output_tokens: int
    ) -> str:
        return self._answers.pop(0) if self._answers else "[]"


def _person(*, platform_admin: bool, sub: str = "person") -> Operator:
    return Operator(
        sub=sub,
        name="Person",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=platform_admin,
    )


async def _import(product: str, tenant_id: uuid.UUID | None) -> None:
    """Import the API file as the tenant's copy, or as the install-wide copy for ``None``."""
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384, [0.25] * 384]
    embedding.dimension = 384
    model = _GroupingModel()
    await IngestionPipelineService(
        _person(platform_admin=tenant_id is None, sub="importer"),
        sessionmaker=get_sessionmaker(),
        embedding_service=embedding,
        llm_client_factory=lambda: model,
    ).ingest(
        product=product,
        version=_VERSION,
        impl_id=f"{product}-rest",
        specs=[SpecSource(uri="items.yaml", content=_SPEC)],
        tenant_id=tenant_id,
    )


async def _only_install_copy() -> str:
    """The tenant and the install-wide copy of a new connector id; returns the id."""
    product = f"items{uuid.uuid4().hex[:8]}"
    async with get_sessionmaker()() as session, session.begin():
        if await session.get(Tenant, _TENANT) is None:
            session.add(Tenant(id=_TENANT, slug="tenant-race", name="Tenant race"))
    await _import(product, None)
    return f"{product}-rest-{_VERSION}"


def _import_after_the_pick(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> Callable[[], Awaitable[None]]:
    """Commit a tenant import right after the write read the copies the first time."""
    real = service_module.find_copies
    calls: list[int] = []

    async def _find_copies(session: Any, scope: ConnectorScope) -> list[ConnectorCopy]:
        copies = await real(session, scope)
        if not calls:
            calls.append(1)
            assert [copy.prefer for copy in copies] == ["builtin"]
            await _import(product, _TENANT)
        return copies

    monkeypatch.setattr(service_module, "find_copies", _find_copies)

    async def _was_called() -> None:
        assert calls == [1]

    return _was_called


async def _state(product: str, tenant_id: uuid.UUID | None) -> tuple[Any, ...]:
    """Who confirmed the group of the copy, the effect of its loose operation, its overrides."""
    async with get_sessionmaker()() as session:
        group_tenant = (
            OperationGroup.tenant_id.is_(None)
            if tenant_id is None
            else OperationGroup.tenant_id == tenant_id
        )
        row_tenant = (
            EndpointDescriptor.tenant_id.is_(None)
            if tenant_id is None
            else EndpointDescriptor.tenant_id == tenant_id
        )
        confirmed_by = (
            await session.execute(
                select(OperationGroup.attributes_confirmed_by).where(
                    group_tenant, OperationGroup.product == product
                )
            )
        ).scalar_one()
        effect = (
            await session.execute(
                select(EndpointDescriptor.effect).where(
                    row_tenant,
                    EndpointDescriptor.product == product,
                    EndpointDescriptor.op_id == _LOOSE,
                )
            )
        ).scalar_one()
        overrides = (
            await session.execute(
                select(func.count())
                .select_from(OperationPolicyOverride)
                .where(OperationPolicyOverride.product == product)
            )
        ).scalar_one()
        return confirmed_by, effect, overrides


async def _assert_both_unchanged(connector_id: str) -> None:
    product = connector_id.removesuffix(f"-rest-{_VERSION}")
    assert await _state(product, None) == (None, None, 0)
    assert await _state(product, _TENANT) == (None, None, 0)


async def test_a_group_confirm_refuses_a_tenant_copy_that_comes_during_the_write(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector_id = await _only_install_copy()
    was_called = _import_after_the_pick(monkeypatch, connector_id.removesuffix(f"-rest-{_VERSION}"))

    with pytest.raises(HTTPException) as refused:
        await confirm_group_attributes(
            connector_id,
            "items",
            ConfirmGroupAttributesBody(as_suggested=True),
            _person(platform_admin=True),
            one_copy_only=True,
        )

    await was_called()
    assert refused.value.status_code == 409
    assert refused.value.detail["detail"] == "connector_scope_ambiguous"
    await _assert_both_unchanged(connector_id)


async def test_a_line_confirm_refuses_a_tenant_copy_that_comes_during_the_write(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector_id = await _only_install_copy()
    person = _person(platform_admin=True)
    _scope, _groups, line = await ReviewService(person).waiting_groups(connector_id, _TENANT)
    assert line is not None
    was_called = _import_after_the_pick(monkeypatch, connector_id.removesuffix(f"-rest-{_VERSION}"))

    with pytest.raises(AmbiguousConnectorScopeError):
        await ReviewService(person).confirm_groups_as_suggested(
            connector_id,
            {},
            tenant_id=_TENANT,
            ungrouped_check=line.check,
            one_copy_only=True,
        )

    await was_called()
    await _assert_both_unchanged(connector_id)


async def test_an_operation_edit_refuses_a_tenant_copy_that_comes_during_the_write(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector_id = await _only_install_copy()
    was_called = _import_after_the_pick(monkeypatch, connector_id.removesuffix(f"-rest-{_VERSION}"))

    with pytest.raises(HTTPException) as refused:
        await apply_op_edit(
            connector_id,
            _GROUPED,
            EditOpBody(requires_approval=True),
            _person(platform_admin=True),
            person_present=True,
            one_copy_only=True,
        )

    await was_called()
    assert refused.value.status_code == 409
    await _assert_both_unchanged(connector_id)
