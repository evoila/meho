# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shared row type and registrar of typed connector operations.

The rules: every field of a row reaches ``register_typed_operation``; a wrong
row stops the start and stores nothing, also no row before it; a second run
changes nothing; and the rows of a tenant with the same op id stay as they are.
"""

from __future__ import annotations

import dataclasses
import inspect
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.connectors._shared.typed_ops import TypedOpSpec, register_typed_op_specs
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations import typed_register
from meho_backplane.settings import get_settings

_PRODUCT, _VERSION, _IMPL = "spec-demo", "1.x", "spec-demo-api"
_GROUPS = {"widgets": "Use to read and change the widgets of a made-up product."}


class _DemoConnector:
    product, version, impl_id = _PRODUCT, _VERSION, _IMPL

    async def widget_list(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        return {"rows": []}


#: The registrar needs a class with the three names and the handlers, no more.
_CONNECTOR: Any = _DemoConnector


def _op(op_id: str = "spec-demo.widget.list", **changes: Any) -> TypedOpSpec:
    row = TypedOpSpec(
        op_id=op_id,
        handler_attr="widget_list",
        summary="List the widgets.",
        description="Lists the widgets of a made-up product.",
        parameter_schema={"type": "object", "properties": {}},
        response_schema=None,
        group_key="widgets",
        tags=("read-only", "widget"),
        safety_level="safe",
        requires_approval=False,
        llm_instructions=None,
    )
    return dataclasses.replace(row, **changes)


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of each ``register_typed_operation`` call."""
    seen: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        seen.append(kwargs)

    monkeypatch.setattr(typed_register, "register_typed_operation", record)
    return seen


async def _rows() -> list[EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(EndpointDescriptor)
            .where(EndpointDescriptor.product == _PRODUCT)
            .order_by(EndpointDescriptor.op_id)
        )
        return list(found.scalars())


@pytest.mark.asyncio
async def test_every_field_of_a_row_is_passed_on(calls: list[dict[str, Any]]) -> None:
    # A made-up value per field, so a dropped or a mixed-up field shows.
    names = [f.name for f in dataclasses.fields(TypedOpSpec)]
    values: dict[str, Any] = {name: f"value of {name}" for name in names}
    values |= {"handler_attr": "widget_list", "group_key": "widgets", "tags": ("a", "b")}

    await register_typed_op_specs(_CONNECTOR, [TypedOpSpec(**values)], when_to_use_by_group=_GROUPS)

    [passed] = calls
    expected = {**values, "tags": ["a", "b"], "handler": _DemoConnector.widget_list}
    del expected["handler_attr"]
    assert {name: passed[name] for name in expected} == expected
    assert (passed["product"], passed["version"], passed["impl_id"]) == (_PRODUCT, _VERSION, _IMPL)
    assert passed["when_to_use"] == _GROUPS["widgets"]


def test_the_row_type_has_every_setting_of_the_register_call() -> None:
    # A new setting of register_typed_operation needs a field here, or no
    # connector can use it.
    settings = set(inspect.signature(typed_register.register_typed_operation).parameters)
    from_elsewhere = {"product", "version", "impl_id", "handler", "when_to_use"}
    not_for_built_in_rows = {"custom_description", "session", "embedding_service"}
    fields = {f.name for f in dataclasses.fields(TypedOpSpec)}
    assert fields - {"handler_attr"} == settings - from_elsewhere - not_for_built_in_rows


@pytest.mark.asyncio
async def test_a_row_without_a_group_gets_no_group_text(calls: list[dict[str, Any]]) -> None:
    await register_typed_op_specs(_CONNECTOR, [_op(group_key=None)], when_to_use_by_group={})
    assert (calls[0]["group_key"], calls[0]["when_to_use"]) == (None, None)


@pytest.mark.asyncio
async def test_no_rows_is_zero_and_registers_nothing(calls: list[dict[str, Any]]) -> None:
    assert await register_typed_op_specs(_CONNECTOR, (), when_to_use_by_group={}) == 0
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "error", "names"),
    [
        ({"handler_attr": "no_such_method"}, AttributeError, "no_such_method"),
        ({"handler_attr": ""}, AttributeError, "handler_attr=''"),
        ({"group_key": "gadgets"}, ValueError, "gadgets"),
        ({"group_key": ""}, ValueError, "group_key=''"),
    ],
)
async def test_a_wrong_last_row_stops_before_the_first_is_stored(
    calls: list[dict[str, Any]], changes: dict[str, Any], error: type[Exception], names: str
) -> None:
    rows = [_op(), _op("spec-demo.widget.bad", **changes)]
    with pytest.raises(error, match=names) as caught:
        await register_typed_op_specs(_CONNECTOR, rows, when_to_use_by_group=_GROUPS)
    assert "_DemoConnector op 'spec-demo.widget.bad'" in str(caught.value)
    assert calls == []


@pytest.mark.asyncio
async def test_two_runs_store_each_row_once(embedding: AsyncMock) -> None:
    rows = [_op(), _op("spec-demo.widget.show")]
    for _ in range(2):
        count = await register_typed_op_specs(
            _CONNECTOR, rows, when_to_use_by_group=_GROUPS, embedding_service=embedding
        )
        assert count == 2
    stored = await _rows()
    assert [row.op_id for row in stored] == ["spec-demo.widget.list", "spec-demo.widget.show"]
    assert {row.tenant_id for row in stored} == {None}
    assert stored[0].handler_ref == f"{__name__}._DemoConnector.widget_list"


@pytest.mark.asyncio
async def test_rows_of_two_tenants_with_the_same_op_id_stay_as_they_are(
    embedding: AsyncMock,
) -> None:
    tenants = {uuid.uuid4(): "text of tenant one", uuid.uuid4(): "text of tenant two"}
    async with get_sessionmaker()() as session:
        for tenant_id, summary in tenants.items():
            session.add(
                EndpointDescriptor(
                    tenant_id=tenant_id,
                    product=_PRODUCT,
                    version=_VERSION,
                    impl_id=_IMPL,
                    op_id="spec-demo.widget.list",
                    source_kind="ingested",
                    method="GET",
                    path="/widgets",
                    summary=summary,
                    safety_level="dangerous",
                    requires_approval=True,
                    is_enabled=False,
                )
            )
        await session.commit()

    await register_typed_op_specs(
        _CONNECTOR, [_op()], when_to_use_by_group=_GROUPS, embedding_service=embedding
    )

    by_tenant = {row.tenant_id: row for row in await _rows()}
    assert set(by_tenant) == {None, *tenants}
    assert (by_tenant[None].summary, by_tenant[None].safety_level) == ("List the widgets.", "safe")
    for tenant_id, summary in tenants.items():
        row = by_tenant[tenant_id]
        assert (row.summary, row.safety_level, row.requires_approval, row.is_enabled) == (
            summary,
            "dangerous",
            True,
            False,
        )
    async with get_sessionmaker()() as session:
        groups = await session.execute(
            select(OperationGroup.tenant_id).where(OperationGroup.product == _PRODUCT)
        )
        assert list(groups.scalars()) == [None]
