# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A new import that turns an imported operation into a delete asks for a new confirm.

A person confirms a group, so its stored answers say an operation does not
delete. When a later import of a changed API file decides that the operation
deletes (here: only its ``operationId`` changes to a delete name), MEHO clears
the group's mark and writes one audit row that names the group and the
operation. Clearing the confirm keeps the stored answers; the import itself
can raise the stored level or turn approval on, as every import does.
Only a change from "no" to "yes" does this: a new import of the same file
keeps the mark.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest import catalog as catalog_module
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.attribute_suggestion import suggestion_for
from meho_backplane.operations.ingest.catalog import parse_catalog
from meho_backplane.operations.ingest.declared_attributes import DeclaredAttributes
from meho_backplane.operations.ingest.group_attributes import (
    DELETE_DECISION_FACT,
    OP_IMPORT_CHANGED_CONFIRMED_ANSWERS,
    AnswerChange,
    new_delete_decision,
)
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.connectors.review_attributes import load_group_attributes
from meho_backplane.ui.templating import get_templates

_PRODUCT = "itemdelete"
_VERSION = "1.0"
_IMPL_ID = "itemdelete-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007895")
_LIST = "GET:/items"
_ACTION = "POST:/items/{id}/action"
_OTHER = "POST:/items/{id}/other"
_PERSON = "person-7895"

_CATALOG = f"""
entries:
  - product: {_PRODUCT}
    version: "{_VERSION}"
    impl_id: {_IMPL_ID}
    requires_connector_class: ItemDeleteConnector
"""

_PROPOSE = json.dumps(
    [
        {
            "group_key": "items",
            "name": "Items",
            "when_to_use": (
                "Use when the operator lists items or runs an action on one item of "
                "the fixture service. Covers every call on the item resource."
            ),
        }
    ]
)
_ASSIGN = json.dumps({_LIST: "items", _ACTION: "items"})
_ASSIGN_TWO = json.dumps({_LIST: "items", _ACTION: "items", _OTHER: "items"})


def _spec(operation_id: str, summary: str = "Run an action on an item") -> str:
    return f"""
openapi: 3.0.3
info: {{title: Items, version: "1.0"}}
paths:
  /items:
    get:
      operationId: listItems
      summary: List items
      responses: {{"200": {{description: The items.}}}}
  /items/{{id}}/action:
    post:
      operationId: {operation_id}
      summary: {summary}
      parameters:
        - {{name: id, in: path, required: true, schema: {{type: string}}}}
      responses: {{"204": {{description: Done.}}}}
"""


def _two_actions_spec(action_id: str, other_id: str) -> str:
    return (
        _spec(action_id)
        + f"""
  /items/{{id}}/other:
    post:
      operationId: {other_id}
      summary: Run another action on an item
      parameters:
        - {{name: id, in: path, required: true, schema: {{type: string}}}}
      responses: {{"204": {{description: Done.}}}}
"""
    )


class _StubLlm:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)

    async def generate_json(
        self, *, system_prompt: str, user_prompt: str, max_output_tokens: int
    ) -> str:
        return self._responses.pop(0)


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_registry()
    catalog = parse_catalog(_CATALOG)
    monkeypatch.setattr(catalog_module, "load_catalog", lambda: catalog)
    yield
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _operator() -> Operator:
    return Operator(
        sub=_PERSON,
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


async def _import(embedding: AsyncMock, spec: str, llm: list[str] | None = None) -> None:
    stub = _StubLlm(llm if llm is not None else [])
    service = IngestionPipelineService(
        _operator(),
        sessionmaker=get_sessionmaker(),
        embedding_service=embedding,
        llm_client_factory=lambda: stub,
    )
    await service.ingest(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        specs=[SpecSource(uri="items.yaml", content=spec)],
        tenant_id=_TENANT,
    )


async def _first_import(embedding: AsyncMock, operation_id: str = "runItem") -> None:
    await _import(embedding, _spec(operation_id), llm=[_PROPOSE, _ASSIGN])


async def _rows() -> dict[str, EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
        )
        return {row.op_id: row for row in result.scalars()}


async def _group() -> OperationGroup:
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(OperationGroup).where(OperationGroup.product == _PRODUCT)
        )
        return result.scalar_one()


async def _confirm(answers: dict[str, DeclaredAttributes] | None = None) -> None:
    await ReviewService(_operator()).confirm_group_attributes(
        _CONNECTOR_ID, "items", tenant_id=_TENANT, answers=answers
    )


async def _explicit_answers() -> dict[str, DeclaredAttributes]:
    """A person's explicit answers: the suggestion, but ``_ACTION`` does not delete."""
    answers = {}
    for op_id, row in (await _rows()).items():
        values = dataclasses.asdict(suggestion_for(row)) | {"credential": None}
        if op_id == _ACTION:
            values |= {"deletes": False, "cannot_be_undone": False}
        answers[op_id] = DeclaredAttributes(**values)
    return answers


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
        )
        return list(found.scalars())


async def _drawer() -> tuple[Any, str]:
    """The drawer's view of the group, and the group body the drawer renders from it."""
    payload = await ReviewService(_operator()).get_review_payload(_CONNECTOR_ID, _TENANT)
    group = next(group for group in payload.groups if group.group_key == "items")
    attributes = await load_group_attributes(
        payload, "items", shown={op.op_id: op.is_enabled for op in group.ops}
    )
    html = (
        get_templates()
        .env.get_template("connectors/_review_group_body.html")
        .render(
            connector_id=_CONNECTOR_ID,
            group_key="items",
            ops=[],
            attributes=attributes,
            is_tenant_admin=False,
            can_confirm=False,
            csrf_token="",
        )
    )
    return attributes, html


def _policy(rows: dict[str, EndpointDescriptor]) -> dict[str, tuple[Any, ...]]:
    return {
        op_id: (row.safety_level, row.requires_approval, row.is_enabled, row.op_class)
        for op_id, row in rows.items()
    }


# ---------------------------------------------------------------------------
# The rule, without a database
# ---------------------------------------------------------------------------

_GROUP_ID = uuid.UUID("00000000-0000-0000-0000-00000000a001")


def _row(
    *, decision: bool | None, deletes: bool | None, grouped: bool = True
) -> EndpointDescriptor:
    return EndpointDescriptor(
        op_id=_ACTION,
        group_id=_GROUP_ID if grouped else None,
        deletes_at_import=decision,
        deletes=deletes,
    )


def test_a_decision_from_no_to_yes_against_a_stored_no_is_a_change() -> None:
    assert new_delete_decision(_row(decision=True, deletes=False), False, False) == [
        AnswerChange(
            group_id=_GROUP_ID,
            op_id=_ACTION,
            fact=DELETE_DECISION_FACT,
            value_before=False,
            value_after=True,
        )
    ]


@pytest.mark.parametrize(
    ("decision_before", "decision", "deletes", "grouped"),
    [
        pytest.param(True, True, False, True, id="decision-was-yes-already"),
        pytest.param(None, True, False, True, id="decision-was-not-stored"),
        pytest.param(False, False, False, True, id="decision-stays-no"),
        pytest.param(True, False, False, True, id="decision-goes-to-no"),
        pytest.param(False, True, True, True, id="stored-answer-deletes"),
        pytest.param(False, True, None, True, id="no-stored-answer"),
        pytest.param(True, True, False, False, id="no-group-decision-was-yes-already"),
    ],
)
def test_no_change_without_a_new_yes_against_a_stored_no(
    decision_before: bool | None, decision: bool, deletes: bool | None, grouped: bool
) -> None:
    row = _row(decision=decision, deletes=deletes, grouped=grouped)
    assert new_delete_decision(row, decision_before, deletes) == []


# ---------------------------------------------------------------------------
# A real import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_operation_id_with_a_delete_name_ends_a_persons_mark(
    embedding: AsyncMock,
) -> None:
    await _first_import(embedding)
    await _confirm()
    rows = await _rows()
    assert rows[_ACTION].deletes is False
    stored = _policy(rows)

    await _import(embedding, _spec("DeleteItem"))

    rows = await _rows()
    assert rows[_ACTION].deletes_at_import is True
    assert rows[_ACTION].deletes is False
    assert rows[_ACTION].effect == "change"
    assert rows[_LIST].effect == "read"
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    (audit,) = await _audit_rows()
    assert audit.operator_sub == _PERSON
    assert audit.payload["group_key"] == "items"
    assert audit.payload["cleared_confirmed_by"] == _PERSON
    assert audit.payload["mark_cleared"] is True
    assert audit.payload["changes"] == [
        {
            "op_id": _ACTION,
            "fact": DELETE_DECISION_FACT,
            "value_before": False,
            "value_after": True,
        }
    ]
    for op_id, (level, approval, enabled, op_class) in _policy(rows).items():
        before_level, before_approval, before_enabled, before_class = stored[op_id]
        order = ["safe", "caution", "dangerous", "destructive"]
        assert order.index(level) >= order.index(before_level)
        assert approval or not before_approval
        assert (enabled, op_class) == (before_enabled, before_class)


@pytest.mark.asyncio
async def test_drawer_of_a_mixed_group_asks_for_a_confirm_without_a_claim_on_other_calls(
    embedding: AsyncMock,
) -> None:
    await _first_import(embedding)
    await _confirm()
    await _import(embedding, _spec("DeleteItem"))

    attributes, html = await _drawer()

    rows = await _rows()
    assert rows[_LIST].effect == "read"
    assert rows[_LIST].deletes is False
    assert attributes.confirmed_by is None
    assert attributes.new_deletes == [_ACTION]
    assert "data-attributes-not-confirmed" in html
    assert "This group needs a confirm by an Admin" in html
    assert "a later import changed what MEHO found" in html
    assert "waits" not in html
    assert "data-attributes-new-deletes" in html
    assert "The import says these operations delete" in html
    assert _ACTION in html
    assert _LIST not in html.split("data-attributes-new-deletes", 1)[1]


@pytest.mark.asyncio
async def test_drawer_lists_every_operation_the_import_says_deletes_against_a_stored_no(
    embedding: AsyncMock,
) -> None:
    await _import(
        embedding, _two_actions_spec("DeleteItem", "runOther"), llm=[_PROPOSE, _ASSIGN_TWO]
    )
    await _confirm(await _explicit_answers())
    assert (await _rows())[_ACTION].deletes is False

    await _import(embedding, _two_actions_spec("DeleteItem", "DeleteOther"))

    (audit,) = await _audit_rows()
    assert [change["op_id"] for change in audit.payload["changes"]] == [_OTHER]
    rows = await _rows()
    for op_id in (_ACTION, _OTHER):
        assert rows[op_id].deletes_at_import is True
        assert rows[op_id].deletes is False
    attributes, html = await _drawer()
    assert attributes.confirmed_by is None
    assert attributes.new_deletes == [_ACTION, _OTHER]
    assert (
        "The import says these operations delete, but their stored answer says they do not" in html
    )
    assert f"{_ACTION}, {_OTHER}" in html


@pytest.mark.asyncio
async def test_confirm_as_suggested_after_the_change_stores_the_delete(
    embedding: AsyncMock,
) -> None:
    await _first_import(embedding)
    await _confirm()
    await _import(embedding, _spec("DeleteItem"))

    await _confirm()

    rows = await _rows()
    assert rows[_ACTION].deletes is True
    assert (await _group()).attributes_confirmed_by == _PERSON
    assert (await _drawer())[0].new_deletes == []


@pytest.mark.asyncio
async def test_new_import_of_the_unchanged_file_keeps_a_later_explicit_answer(
    embedding: AsyncMock,
) -> None:
    await _first_import(embedding)
    await _confirm()
    await _import(embedding, _spec("DeleteItem"))
    assert len(await _audit_rows()) == 1
    await _confirm(await _explicit_answers())

    await _import(embedding, _spec("DeleteItem"))

    rows = await _rows()
    assert rows[_ACTION].deletes is False
    assert (await _group()).attributes_confirmed_by == _PERSON
    assert len(await _audit_rows()) == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(_spec("runItem"), _spec("runItem"), id="same-file"),
        pytest.param(_spec("runItem"), _spec("startItem"), id="new-name-without-delete"),
        pytest.param(_spec("runItem"), _spec("runItem", summary="Start an item"), id="new-summary"),
        pytest.param(_spec("DeleteItem"), _spec("runItem"), id="decision-goes-to-no"),
    ],
)
@pytest.mark.asyncio
async def test_import_that_does_not_turn_an_operation_into_a_delete_keeps_the_mark(
    embedding: AsyncMock, first: str, second: str
) -> None:
    await _import(embedding, first, llm=[_PROPOSE, _ASSIGN])
    await _confirm(await _explicit_answers())

    await _import(embedding, second)

    assert (await _group()).attributes_confirmed_by == _PERSON
    assert await _audit_rows() == []
