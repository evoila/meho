# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The attributes of imported operations: suggested, confirmed per group, declared by a pack.

* :func:`suggest_attributes` reads the HTTP verb, the import's rule for
  delete names on the path, and the marks of the floors.
* A whole import of a small API file leaves the attributes empty and the
  group not confirmed; a person confirms the group as suggested, and the
  rows then hold the nine attributes (the rule table reads them like those
  of a typed row).
* A catalog row's ``attributes_overlay`` declares the attributes at import;
  a group whose imported operations are all named counts as confirmed by
  the pack. A bad overlay entry refuses the catalog.
* A new import keeps the attributes of an unchanged operation; a changed
  operation gets empty attributes and its group loses the mark.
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
from meho_backplane.db.models import AuditEventClass, AuditLog, EndpointDescriptor, OperationGroup
from meho_backplane.operations.attribute_rules import OperationFacts, facts_of, lowest_level
from meho_backplane.operations.ingest import catalog as catalog_module
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.attribute_suggestion import FloorMarks, suggest_attributes
from meho_backplane.operations.ingest.catalog import CatalogError, parse_catalog
from meho_backplane.operations.ingest.declared_attributes import (
    AttributesOverlayEntry,
    DeclaredAttributes,
)
from meho_backplane.operations.ingest.group_attributes import (
    OP_IMPORT_CHANGED_CONFIRMED_ANSWERS,
    AnswerChange,
    AttributesNotConfirmableError,
    ImportNeedsOperatorError,
    apply_overlay,
    clear_marks_of_changed_answers,
)
from meho_backplane.operations.ingest.openapi import parse_openapi
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.register_ingested import register_ingested_operations
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.op_policy import OpKey, effective_policy_map
from meho_backplane.policy.fixed_rules import fixed_rule_of_operation
from meho_backplane.policy.level import level_in_force
from meho_backplane.settings import get_settings

_PRODUCT = "itemfixture"
_VERSION = "1.0"
_IMPL_ID = "itemfixture-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007327")
_LIST = "GET:/items"
_ADD = "POST:/items"
_DROP = "DELETE:/items/{id}"


def _spec(drop_param: str = "id") -> str:
    return f"""
openapi: 3.0.3
info: {{title: Items, version: "1.0"}}
paths:
  /items:
    get:
      operationId: listItems
      summary: List items
      responses: {{"200": {{description: The items.}}}}
    post:
      operationId: addItem
      summary: Add an item
      responses: {{"201": {{description: The new item.}}}}
  /items/{{id}}:
    delete:
      operationId: dropItem
      summary: Delete an item
      parameters:
        - {{name: {drop_param}, in: path, required: true, schema: {{type: string}}}}
      responses: {{"204": {{description: Deleted.}}}}
"""


_PROPOSE = json.dumps(
    [
        {
            "group_key": "items",
            "name": "Items",
            "when_to_use": (
                "Use when the operator lists, adds or deletes items of the fixture "
                "service. Covers every call on the item resource."
            ),
        }
    ]
)
_ASSIGN = json.dumps({_LIST: "items", _ADD: "items", _DROP: "items"})

_CATALOG_HEAD = f"""
entries:
  - product: {_PRODUCT}
    version: "{_VERSION}"
    impl_id: {_IMPL_ID}
    requires_connector_class: ItemFixtureConnector
"""


def _overlay_entry(method: str, path: str, **values: Any) -> str:
    facts = {
        "effect": "change",
        "credential": "null",
        "changes_rights": "false",
        "caller_address": "false",
        "cannot_be_undone": "false",
        "runs_caller_code": "false",
        "turns_off_safeguard": "false",
        "interrupts_service": "false",
        "deletes": "false",
    }
    facts.update(values)
    lines = [f"      - method: {method}", f"        path: {path}"]
    lines += [f"        {name}: {value}" for name, value in facts.items()]
    return "\n".join(lines) + "\n"


_FULL_OVERLAY = (
    "    attributes_overlay:\n"
    + _overlay_entry("GET", "/items", effect="read")
    + _overlay_entry("POST", "/items", runs_caller_code="true")
    + _overlay_entry("DELETE", "/items/{id}", deletes="true", cannot_be_undone="false")
)


class _StubLlm:
    """Return canned answers in order."""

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
    yield
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    service.dimension = 384
    return service


def _serve_catalog(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    catalog = parse_catalog(text)
    monkeypatch.setattr(catalog_module, "load_catalog", lambda: catalog)


def _operator() -> Operator:
    return Operator(
        sub="person-7327",
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


async def _import(embedding: AsyncMock, spec: str, llm: list[str] | None = None) -> None:
    stub = _StubLlm(llm if llm is not None else [_PROPOSE, _ASSIGN])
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


async def _confirm() -> None:
    await ReviewService(_operator()).confirm_group_attributes(
        _CONNECTOR_ID, "items", tenant_id=_TENANT, answers=None
    )


async def _changed_answers_audit() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
        )
        return list(found.scalars())


# ---------------------------------------------------------------------------
# The suggestion
# ---------------------------------------------------------------------------

_NO_FLOORS = FloorMarks(credential=None, caller_address=False)


@pytest.mark.parametrize("verb", ["GET", "get", "HEAD"])
def test_suggestion_of_a_read_verb_is_read_with_every_flag_off(verb: str) -> None:
    assert suggest_attributes(verb, _NO_FLOORS, path="/items") == OperationFacts(
        effect="read",
        credential=None,
        changes_rights=False,
        caller_address=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=False,
    )


@pytest.mark.parametrize("verb", ["POST", "PUT", "PATCH"])
def test_suggestion_of_a_write_verb_is_change(verb: str) -> None:
    facts = suggest_attributes(verb, _NO_FLOORS, path="/items")
    assert facts.effect == "change"
    assert facts.deletes is False
    assert facts.cannot_be_undone is False
    assert lowest_level(facts).level == "caution"


def test_suggestion_of_delete_deletes_and_cannot_be_undone() -> None:
    facts = suggest_attributes("DELETE", _NO_FLOORS, path="/items/{id}")
    assert facts.effect == "change"
    assert facts.deletes is True
    assert facts.cannot_be_undone is True
    assert lowest_level(facts).level == "destructive"


def test_suggestion_takes_the_credential_class_and_address_mark_of_the_floors() -> None:
    facts = suggest_attributes(
        "GET", FloorMarks(credential="read", caller_address=True), path="/items"
    )
    assert facts.effect == "read"
    assert facts.credential == "read"
    assert facts.caller_address is True
    assert lowest_level(facts).level == "dangerous"


@pytest.mark.parametrize(
    "path",
    [
        "/VirtualMachine/{moId}/Destroy_Task",
        "/items/{id}/Delete",
        "/clusters/{id}/VsanClusterRemoveShare",
        "/hvc/links/{link}?action=delete",
    ],
)
def test_suggestion_of_a_post_with_a_delete_name_deletes(path: str) -> None:
    facts = suggest_attributes("POST", _NO_FLOORS, path=path)
    assert facts.effect == "change"
    assert facts.deletes is True
    assert facts.cannot_be_undone is False
    assert lowest_level(facts).level == "dangerous"


@pytest.mark.parametrize("path", ["/items", "/items/{id}/Destroyer", "/deletedItems"])
def test_suggestion_of_a_post_without_a_delete_name_does_not_delete(path: str) -> None:
    assert suggest_attributes("POST", _NO_FLOORS, path=path).deletes is False


def test_suggestion_carries_the_import_delete_decision() -> None:
    facts = suggest_attributes("POST", _NO_FLOORS, path="/items/{id}/action", import_deletes=True)
    assert facts.effect == "change"
    assert facts.deletes is True
    assert facts.cannot_be_undone is False


@pytest.mark.parametrize(
    ("path", "import_deletes"),
    [("/items/{id}/Destroy", False), ("/items/{id}", True)],
)
def test_suggestion_that_deletes_is_never_read(path: str, import_deletes: bool) -> None:
    for verb in ("GET", "HEAD"):
        facts = suggest_attributes(verb, _NO_FLOORS, path=path, import_deletes=import_deletes)
        assert facts.deletes is True
        assert facts.effect == "change"


# ---------------------------------------------------------------------------
# Whole path: import, confirm as suggested, read the rows back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_then_confirm_as_suggested_stores_the_attributes(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())

    rows = await _rows()
    assert set(rows) == {_LIST, _ADD, _DROP}
    assert all(row.effect is None for row in rows.values())
    assert all(lowest_level(facts_of(row)).level == "destructive" for row in rows.values())
    assert (await _group()).attributes_confirmed_by is None

    await _confirm()

    rows = await _rows()
    assert lowest_level(facts_of(rows[_LIST])).level == "safe"
    assert lowest_level(facts_of(rows[_ADD])).level == "caution"
    assert lowest_level(facts_of(rows[_DROP])).level == "destructive"
    assert rows[_DROP].deletes is True
    group = await _group()
    assert group.attributes_confirmed_by == "person-7327"
    assert group.attributes_confirmed_at is not None


_DESTROY = "POST:/items/{id}/Destroy"
_SEARCH = "POST:/items/search"


@pytest.mark.asyncio
async def test_confirm_as_suggested_does_not_lower_any_level(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    spec = (
        _spec()
        + """
  /items/{id}/Destroy:
    post:
      summary: Destroy an item
      parameters:
        - {name: id, in: path, required: true, schema: {type: string}}
      responses: {"204": {description: Destroyed.}}
  /items/search:
    post:
      summary: Search the items
      responses: {"200": {description: The items found.}}
"""
    )
    assign = json.dumps(dict.fromkeys((_LIST, _ADD, _DROP, _DESTROY, _SEARCH), "items"))
    await _import(embedding, spec, llm=[_PROPOSE, assign])
    stored = {op_id: row.safety_level for op_id, row in (await _rows()).items()}
    assert stored[_DESTROY] == "dangerous"

    await _confirm()

    rows = await _rows()
    assert rows[_DESTROY].deletes is True
    order = ["safe", "caution", "dangerous", "destructive"]
    for op_id, row in rows.items():
        assert row.safety_level == stored[op_id]
        level = level_in_force(row, high_risk=False).level
        assert order.index(level) >= order.index(stored[op_id]), (op_id, level, stored[op_id])
    assert level_in_force(rows[_DESTROY], high_risk=False).level == "dangerous"
    assert level_in_force(rows[_SEARCH], high_risk=False).level == stored[_SEARCH]


_ACTION = "POST:/items/{id}/action"
_GET_DESTROY = "GET:/items/{id}/Destroy"


@pytest.mark.asyncio
async def test_confirm_as_suggested_keeps_the_import_delete_decision(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    spec = (
        _spec()
        + """
  /items/{id}/action:
    post:
      operationId: DeleteItem
      summary: Run an action on an item
      parameters:
        - {name: id, in: path, required: true, schema: {type: string}}
      responses: {"204": {description: Done.}}
  /items/{id}/Destroy:
    get:
      summary: Destroy an item
      parameters:
        - {name: id, in: path, required: true, schema: {type: string}}
      responses: {"204": {description: Destroyed.}}
"""
    )
    assign = json.dumps(dict.fromkeys((_LIST, _ADD, _DROP, _ACTION, _GET_DESTROY), "items"))
    await _import(embedding, spec, llm=[_PROPOSE, assign])
    rows = await _rows()
    assert rows[_ACTION].import_deletes is True
    assert rows[_ACTION].requires_approval is True
    assert rows[_ADD].import_deletes is False

    await _confirm()

    rows = await _rows()
    assert rows[_ACTION].deletes is True
    assert rows[_ACTION].effect == "change"
    assert rows[_GET_DESTROY].deletes is True
    assert rows[_GET_DESTROY].effect == "change"
    assert rows[_LIST].effect == "read"
    assert rows[_ADD].deletes is False


@pytest.mark.asyncio
async def test_confirm_does_not_change_the_level_or_approval_in_force(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    before = {
        op_id: (row.safety_level, row.requires_approval, row.is_enabled, row.op_class)
        for op_id, row in (await _rows()).items()
    }

    await _confirm()

    after = {
        op_id: (row.safety_level, row.requires_approval, row.is_enabled, row.op_class)
        for op_id, row in (await _rows()).items()
    }
    assert after == before


@pytest.mark.asyncio
async def test_confirmed_rights_change_does_not_change_the_approval_decision(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())

    async def decision() -> tuple[str, bool, object]:
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(EndpointDescriptor).where(
                        EndpointDescriptor.product == _PRODUCT,
                        EndpointDescriptor.op_id == _LIST,
                    )
                )
            ).scalar_one()
            policy = (await effective_policy_map(session, tenant_id=_TENANT, rows=[row]))[
                OpKey.of(row)
            ]
            return policy.safety_level, policy.requires_approval, fixed_rule_of_operation(row)

    before = await decision()
    answers = {
        row.op_id: DeclaredAttributes(
            **dataclasses.asdict(
                suggest_attributes(row.method or "", _NO_FLOORS, path=row.path or "")
            )
        )
        for row in (await _rows()).values()
    }
    answers[_LIST] = answers[_LIST].model_copy(update={"changes_rights": True})
    await ReviewService(_operator()).confirm_group_attributes(
        _CONNECTOR_ID, "items", tenant_id=_TENANT, answers=answers
    )

    assert (await _rows())[_LIST].changes_rights is True
    assert await decision() == before
    assert before[1] is False
    assert before[2] is None


# ---------------------------------------------------------------------------
# A new import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_import_of_the_same_file_keeps_attributes_and_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    await _import(embedding, _spec(), llm=[])

    rows = await _rows()
    assert rows[_LIST].effect == "read"
    assert rows[_DROP].deletes is True
    assert (await _group()).attributes_confirmed_by == "person-7327"


@pytest.mark.asyncio
async def test_new_import_with_a_changed_operation_clears_it_and_the_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    changed = "DELETE:/items/{itemId}"
    await _import(
        embedding,
        _spec(drop_param="itemId").replace("{id}", "{itemId}"),
        llm=[json.dumps({changed: "items"})],
    )

    rows = await _rows()
    assert changed in rows
    assert rows[changed].effect is None
    assert rows[_LIST].effect == "read"
    assert rows[_ADD].effect == "change"
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None


@pytest.mark.asyncio
async def test_new_import_with_a_changed_parameter_clears_that_row(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()
    changed_spec = _spec().replace(
        "      summary: Add an item\n",
        "      summary: Add an item\n"
        "      parameters:\n"
        "        - {name: dryRun, in: query, required: false, schema: {type: boolean}}\n",
    )

    await _import(embedding, changed_spec, llm=[])

    rows = await _rows()
    assert rows[_ADD].effect is None
    assert rows[_LIST].effect == "read"
    assert rows[_DROP].deletes is True
    assert (await _group()).attributes_confirmed_by is None


@pytest.mark.asyncio
async def test_new_operation_the_pack_declares_clears_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()
    assert (await _group()).attributes_confirmed_by == "person-7327"

    added = "PUT:/items/{id}"
    overlay = "    attributes_overlay:\n" + _overlay_entry("PUT", "/items/{id}")
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    spec_with_put = _spec().replace(
        "  /items/{id}:\n",
        "  /items/{id}:\n"
        "    put:\n"
        "      operationId: putItem\n"
        "      summary: Replace an item\n"
        "      parameters:\n"
        "        - {name: id, in: path, required: true, schema: {type: string}}\n"
        '      responses: {"200": {description: Replaced.}}\n',
    )
    await _import(embedding, spec_with_put, llm=[json.dumps({added: "items"})])

    rows = await _rows()
    assert rows[added].effect == "change"
    assert rows[_LIST].effect == "read"
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.operator_sub == "person-7327"
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    changes = audit.payload["changes"]
    assert {change["op_id"] for change in changes} == {added}
    assert all(change["value_before"] is None for change in changes)
    assert {
        "op_id": added,
        "fact": "effect",
        "value_before": None,
        "value_after": "change",
    } in changes


@pytest.mark.asyncio
async def test_changed_operation_the_pack_declares_clears_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    overlay = "    attributes_overlay:\n" + _overlay_entry("POST", "/items")
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    changed_spec = _spec().replace(
        "      summary: Add an item\n",
        "      summary: Add an item\n"
        "      parameters:\n"
        "        - {name: dryRun, in: query, required: false, schema: {type: boolean}}\n",
    )
    await _import(embedding, changed_spec, llm=[])

    rows = await _rows()
    assert rows[_ADD].effect == "change"
    assert rows[_LIST].effect == "read"
    assert (await _group()).attributes_confirmed_by is None


@pytest.mark.asyncio
async def test_overlay_with_a_less_strict_answer_clears_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()
    assert (await _rows())[_DROP].cannot_be_undone is True

    overlay = "    attributes_overlay:\n" + _overlay_entry(
        "DELETE", "/items/{id}", deletes="true", cannot_be_undone="false"
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec(), llm=[])

    rows = await _rows()
    assert rows[_DROP].cannot_be_undone is False
    assert rows[_LIST].effect == "read"
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    async with get_sessionmaker()() as session:
        audit = (
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
                )
            )
            .scalars()
            .one()
        )
    assert audit.operator_sub == "person-7327"
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["connector_id"] == _CONNECTOR_ID
    assert audit.payload["group_key"] == "items"
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert audit.payload["changes"] == [
        {
            "op_id": _DROP,
            "fact": "cannot_be_undone",
            "value_before": True,
            "value_after": False,
        }
    ]


@pytest.mark.asyncio
async def test_overlay_with_the_same_answer_keeps_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    overlay = "    attributes_overlay:\n" + _overlay_entry(
        "DELETE", "/items/{id}", deletes="true", cannot_be_undone="true"
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec(), llm=[])

    assert (await _rows())[_DROP].cannot_be_undone is True
    assert (await _group()).attributes_confirmed_by == "person-7327"
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
        )
        assert found.scalars().first() is None


@pytest.mark.asyncio
async def test_changed_answer_and_changed_operation_in_one_import_write_one_audit_row(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    overlay = "    attributes_overlay:\n" + _overlay_entry("GET", "/items", effect="change")
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec("item_id"), llm=[])

    assert (await _rows())[_LIST].effect == "change"
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert {
        "op_id": _LIST,
        "fact": "effect",
        "value_before": "read",
        "value_after": "change",
    } in audit.payload["changes"]


@pytest.mark.asyncio
async def test_changed_operation_alone_writes_one_audit_row_for_the_cleared_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    await _import(embedding, _spec("item_id"), llm=[])

    assert (await _group()).attributes_confirmed_by is None
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.operator_sub == "person-7327"
    assert audit.payload["group_key"] == "items"
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    changes = audit.payload["changes"]
    assert {change["op_id"] for change in changes} == {_DROP}
    assert all(change["value_after"] is None for change in changes)
    assert {
        "op_id": _DROP,
        "fact": "deletes",
        "value_before": True,
        "value_after": None,
    } in changes


@pytest.mark.asyncio
async def test_overlay_naming_every_row_gives_the_pack_mark_and_one_audit_row(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()

    overlay = (
        "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read")
        + _overlay_entry("POST", "/items")
        + _overlay_entry("DELETE", "/items/{id}", deletes="true", cannot_be_undone="true")
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec(), llm=[])

    assert (await _group()).attributes_confirmed_by == f"pack:{_PRODUCT}/{_VERSION}"
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert audit.payload["changes"] == []


@pytest.mark.asyncio
async def test_operation_that_joins_a_group_under_a_full_overlay_gives_the_pack_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(
        embedding, _spec(), llm=[_PROPOSE, json.dumps({_LIST: "items", _ADD: "items"}), "{}"]
    )
    assert (await _rows())[_DROP].group_id is None
    await _confirm()

    overlay = (
        "    attributes_overlay:\n"
        + _overlay_entry("GET", "/items", effect="read")
        + _overlay_entry("POST", "/items")
        + _overlay_entry("DELETE", "/items/{id}", deletes="true", cannot_be_undone="false")
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec(), llm=[json.dumps({_DROP: "items"})])

    rows = await _rows()
    assert rows[_DROP].group_id is not None
    assert rows[_DROP].cannot_be_undone is False
    assert (await _group()).attributes_confirmed_by == f"pack:{_PRODUCT}/{_VERSION}"
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert {change["op_id"] for change in audit.payload["changes"]} == {_DROP}
    assert {
        "op_id": _DROP,
        "fact": "cannot_be_undone",
        "value_before": None,
        "value_after": False,
    } in audit.payload["changes"]


@pytest.mark.asyncio
async def test_operation_that_joins_a_group_ends_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(
        embedding, _spec(), llm=[_PROPOSE, json.dumps({_LIST: "items", _ADD: "items"}), "{}"]
    )
    assert (await _rows())[_DROP].group_id is None
    await _confirm()

    overlay = "    attributes_overlay:\n" + _overlay_entry(
        "DELETE", "/items/{id}", deletes="true", cannot_be_undone="false"
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    await _import(embedding, _spec(), llm=[json.dumps({_DROP: "items"})])

    assert (await _rows())[_DROP].group_id is not None
    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True
    assert {change["op_id"] for change in audit.payload["changes"]} == {_DROP}


@pytest.mark.asyncio
async def test_mark_set_while_the_import_runs_gets_its_audit_row(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    from meho_backplane.operations.ingest import register_ingested as _reg

    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    assert (await _group()).attributes_confirmed_by is None

    real_person_marks = _reg.person_marks

    async def marks_then_confirm(session: Any, **kwargs: Any) -> Any:
        found = await real_person_marks(session, **kwargs)
        await _confirm()
        return found

    monkeypatch.setattr(_reg, "person_marks", marks_then_confirm)
    await register_ingested_operations(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        spec_source="items.yaml",
        operations=parse_openapi("items.yaml", spec_source="items.yaml", content=_spec("item_id")),
        tenant_id=_TENANT,
        embedding_service=embedding,
        operator=_operator(),
    )

    group = await _group()
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    [audit] = await _changed_answers_audit()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["mark_cleared"] is True


@pytest.mark.asyncio
async def test_clearing_step_reads_the_marks_again(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()
    group = await _group()

    async with get_sessionmaker()() as session:
        await clear_marks_of_changed_answers(
            session,
            [
                AnswerChange(
                    group_id=group.id,
                    op_id=_LIST,
                    fact="effect",
                    value_before="read",
                    value_after="change",
                )
            ],
            marks_before={},
            pack_confirmer_id=f"pack:{_PRODUCT}/{_VERSION}",
            connector_id=_CONNECTOR_ID,
            operator_sub="person-7327",
            operator_tenant_id=_TENANT,
        )
        await session.commit()

    assert (await _group()).attributes_confirmed_by is None
    [audit] = await _changed_answers_audit()
    assert audit.payload["cleared_confirmed_by"] == "person-7327"
    assert audit.payload["changes"] == [
        {"op_id": _LIST, "fact": "effect", "value_before": "read", "value_after": "change"}
    ]


@pytest.mark.asyncio
async def test_register_without_an_operator_refuses_to_clear_a_persons_mark(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD)
    await _import(embedding, _spec())
    await _confirm()
    confirmed = await _group()

    overlay = "    attributes_overlay:\n" + _overlay_entry(
        "DELETE", "/items/{id}", deletes="true", cannot_be_undone="false"
    )
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)
    with pytest.raises(ImportNeedsOperatorError, match="items"):
        await register_ingested_operations(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source="items.yaml",
            operations=parse_openapi("items.yaml", spec_source="items.yaml", content=_spec()),
            tenant_id=_TENANT,
            embedding_service=embedding,
        )

    assert (await _rows())[_DROP].cannot_be_undone is True
    group = await _group()
    assert group.attributes_confirmed_by == "person-7327"
    assert group.attributes_confirmed_at == confirmed.attributes_confirmed_at
    assert await _changed_answers_audit() == []


# ---------------------------------------------------------------------------
# The pack's overlay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlay_naming_every_row_declares_them_and_confirms_the_group(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    _serve_catalog(monkeypatch, _CATALOG_HEAD + _FULL_OVERLAY)

    await _import(embedding, _spec())

    rows = await _rows()
    assert rows[_LIST].effect == "read"
    assert rows[_ADD].runs_caller_code is True
    assert rows[_DROP].deletes is True
    assert rows[_DROP].cannot_be_undone is False
    assert lowest_level(facts_of(rows[_DROP])).level == "dangerous"
    group = await _group()
    assert group.attributes_confirmed_by == f"pack:{_PRODUCT}/{_VERSION}"
    assert group.attributes_confirmed_at is not None


@pytest.mark.asyncio
async def test_overlay_naming_some_rows_leaves_the_group_not_confirmed(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    overlay = "    attributes_overlay:\n" + _overlay_entry("GET", "/items", effect="read")
    _serve_catalog(monkeypatch, _CATALOG_HEAD + overlay)

    await _import(embedding, _spec())

    rows = await _rows()
    assert rows[_LIST].effect == "read"
    assert rows[_ADD].effect is None
    assert (await _group()).attributes_confirmed_by is None


def test_overlay_entry_with_a_missing_attribute_refuses_the_catalog() -> None:
    entry = _overlay_entry("GET", "/items", effect="read").replace("        deletes: false\n", "")
    with pytest.raises(CatalogError, match="deletes"):
        parse_catalog(_CATALOG_HEAD + "    attributes_overlay:\n" + entry)


def test_overlay_entries_must_be_unique() -> None:
    entry = _overlay_entry("GET", "/items", effect="read")
    with pytest.raises(CatalogError, match="attributes_overlay"):
        parse_catalog(_CATALOG_HEAD + "    attributes_overlay:\n" + entry + entry)


def test_overlay_with_another_credential_class_than_the_floors_is_refused() -> None:
    entry = AttributesOverlayEntry(
        method="GET",
        path="/items",
        effect="read",
        credential="read",
        changes_rights=False,
        caller_address=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=False,
    )
    row = EndpointDescriptor(
        op_id=_LIST, method="GET", path="/items", parameter_schema={"type": "object"}
    )
    with pytest.raises(AttributesNotConfirmableError, match="credential"):
        apply_overlay(row, {entry.key: entry})
    assert row.effect is None
