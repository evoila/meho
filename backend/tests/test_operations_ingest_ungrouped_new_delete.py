# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A new import that turns an operation in no group into a delete asks for a new confirm.

A person confirms the line "Operations in no group" in the console, so the
stored answer of an operation says it does not delete. When a later import
of a changed API file decides that the operation deletes (here: only its
``operationId`` changes to a delete name), MEHO empties the stored facts of
the operation, the line shows it again, and one audit row names it. Only a
change from "no" to "yes" does this: a new import of the same file keeps a
later answer. An import with no operator that would empty such facts is
refused and changes nothing.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest._upsert import UpsertContext, _new_delete_changes
from meho_backplane.operations.ingest.group_attributes import (
    DELETE_DECISION_FACT,
    OP_IMPORT_CHANGED_CONFIRMED_ANSWERS,
    STORED_ANSWERS,
    AnswerChange,
    ImportNeedsOperatorError,
    new_delete_decision,
)
from meho_backplane.operations.ingest.openapi import parse_openapi
from meho_backplane.operations.ingest.register_ingested import register_ingested_operations
from meho_backplane.operations.ingest.ungrouped_confirm import (
    confirm_ungrouped_as_suggested,
    waiting_ungrouped,
)
from tests.test_ui_connectors_registry_review import (
    _bff_env,
    _client_with_role,
    _edit_headers,
    _seed_tenant,
)

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_PRODUCT = "looseitems"
_VERSION = "1.0"
_IMPL_ID = "looseitems-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007916")
_PERSON = "person-7916"
_LIST = "GET:/items"
_ACTION = "POST:/items/{id}/action"


def _spec(
    operation_id: str, summary: str = "Run an action on an item", *, note: bool = False
) -> str:
    """The API file. *note* adds an optional query parameter to the action."""
    extra = "        - {name: note, in: query, required: false, schema: {type: string}}\n"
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
{extra if note else ""}      responses: {{"204": {{description: Done.}}}}
"""


def _operator() -> Operator:
    return Operator(
        sub=_PERSON,
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _import(spec: str, *, operator: Operator | None = None) -> None:
    """Import *spec* for real; the import puts its operations in no group."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await register_ingested_operations(
                product=_PRODUCT,
                version=_VERSION,
                impl_id=_IMPL_ID,
                spec_source="items.yaml",
                operations=parse_openapi("items.yaml", content=spec),
                tenant_id=_TENANT,
                session=session,
                embedding_service=_embedding(),
                register_shim=False,
                operator=operator,
            )

    asyncio.run(_do())


def _rows() -> dict[str, EndpointDescriptor]:
    async def _do() -> dict[str, EndpointDescriptor]:
        async with get_sessionmaker()() as session:
            found = await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
            )
            return {row.op_id: row for row in found.scalars()}

    return asyncio.run(_do())


def _facts(row: EndpointDescriptor) -> dict[str, Any]:
    return {name: getattr(row, name) for name in STORED_ANSWERS}


def _audit_rows() -> list[AuditLog]:
    async def _do() -> list[AuditLog]:
        async with get_sessionmaker()() as session:
            found = await session.execute(
                select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
            )
            return list(found.scalars())

    return asyncio.run(_do())


def _get(path: str) -> Any:
    client, mock, _token = _client_with_role(
        tenant_id=_TENANT, operator_sub=_PERSON, role=TenantRole.TENANT_ADMIN
    )
    try:
        return client.get(path, headers={"HX-Request": "true"})
    finally:
        mock.stop()


def _waiting_line() -> str | None:
    """The line "Operations in no group" of the console's "not confirmed" table."""
    table = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/waiting-groups")
    assert table.status_code == 200, table.text
    rows = re.findall(r"<tr data-waiting-ungrouped.*?</tr>", table.text, flags=re.S)
    return rows[0] if rows else None


def _confirm_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tick the line "Operations in no group" in the console, as a person with a fresh sign-in."""
    import meho_backplane.ui.routes.connectors.review_bulk as bulk_mod

    table = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/waiting-groups").text
    [check] = re.findall(r'name="ungrouped"\s+value="([^"]+)"', table)

    async def _sign_in(_operator: Any) -> object:
        return object()

    monkeypatch.setattr(bulk_mod, "console_run_auth", _sign_in)
    client, mock, token = _client_with_role(
        tenant_id=_TENANT, operator_sub=_PERSON, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.post(
            f"/ui/connectors/registry/{_CONNECTOR_ID}/review/confirm-groups",
            data={"ungrouped": check},
            headers=_edit_headers(token),
        )
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    assert "Confirmed" in response.text, response.text


def _first_import_confirmed(monkeypatch: pytest.MonkeyPatch, operation_id: str = "runItem") -> None:
    _seed_tenant(_TENANT, "tenant-7916")
    _import(_spec(operation_id), operator=_operator())
    _confirm_line(monkeypatch)
    assert _waiting_line() is None


# ---------------------------------------------------------------------------
# The rule, without a database
# ---------------------------------------------------------------------------


def test_a_row_in_no_group_gives_a_change_with_no_group() -> None:
    row = EndpointDescriptor(op_id=_ACTION, group_id=None, deletes_at_import=True, deletes=False)

    assert new_delete_decision(row, False, False) == [
        AnswerChange(
            group_id=None,
            op_id=_ACTION,
            fact=DELETE_DECISION_FACT,
            value_before=False,
            value_after=True,
        )
    ]


def _stored_no_row() -> EndpointDescriptor:
    return EndpointDescriptor(
        op_id=_ACTION,
        method="POST",
        path="/items/{id}/action",
        group_id=None,
        deletes_at_import=True,
        effect="change",
        changes_rights=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=False,
    )


def test_the_import_empties_the_facts_of_a_row_in_no_group() -> None:
    row = _stored_no_row()
    ctx = cast(UpsertContext, SimpleNamespace(overlay={}))

    changes = _new_delete_changes(row, ctx, False, {"deletes": False})

    assert [change.op_id for change in changes] == [_ACTION]
    assert set(_facts(row).values()) == {None}


def test_a_row_whose_facts_the_import_emptied_still_gives_the_change() -> None:
    row = _stored_no_row()
    for name in STORED_ANSWERS:
        setattr(row, name, None)
    ctx = cast(UpsertContext, SimpleNamespace(overlay={}))

    changes = _new_delete_changes(row, ctx, False, {"deletes": False})

    assert [change.op_id for change in changes] == [_ACTION]


def test_a_row_in_no_group_the_pack_declares_keeps_its_facts() -> None:
    row = _stored_no_row()
    ctx = cast(UpsertContext, SimpleNamespace(overlay={("POST", "/items/{id}/action"): object()}))

    assert _new_delete_changes(row, ctx, False, {"deletes": False}) == []
    assert row.effect == "change"
    assert row.deletes is False


# ---------------------------------------------------------------------------
# A real import and the console route
# ---------------------------------------------------------------------------


def test_new_operation_id_with_a_delete_name_empties_the_facts_and_asks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _first_import_confirmed(monkeypatch)
    rows = _rows()
    assert rows[_ACTION].group_id is None
    assert rows[_ACTION].deletes is False
    list_facts = _facts(rows[_LIST])
    stored = {
        op_id: (row.safety_level, row.requires_approval, row.is_enabled, row.op_class)
        for op_id, row in rows.items()
    }

    _import(_spec("DeleteItem"), operator=_operator())

    rows = _rows()
    assert rows[_ACTION].deletes_at_import is True
    assert set(_facts(rows[_ACTION]).values()) == {None}
    assert _facts(rows[_LIST]) == list_facts
    line = _waiting_line()
    assert line is not None
    assert 'data-ops="1"' in line
    opened = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped")
    assert f'data-ungrouped-op="{_ACTION}"' in opened.text
    assert opened.text.count("data-ungrouped-op-waits") == 1
    (audit,) = _audit_rows()
    assert audit.operator_sub == _PERSON
    assert audit.payload["connector_id"] == _CONNECTOR_ID
    assert audit.payload["group_id"] is None
    assert audit.payload["group_key"] is None
    assert audit.payload["mark_cleared"] is False
    assert audit.payload["facts_emptied"] is True
    assert audit.payload["changes"] == [
        {
            "op_id": _ACTION,
            "fact": DELETE_DECISION_FACT,
            "value_before": False,
            "value_after": True,
        }
    ]
    order = ["safe", "caution", "dangerous", "destructive"]
    for op_id, row in rows.items():
        level, approval, enabled, op_class = stored[op_id]
        assert order.index(row.safety_level) >= order.index(level)
        assert row.requires_approval or not approval
        assert (row.is_enabled, row.op_class) == (enabled, op_class)


def test_a_new_delete_that_also_gains_a_parameter_asks_again_with_an_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _first_import_confirmed(monkeypatch)
    list_facts = _facts(_rows()[_LIST])

    _import(_spec("DeleteItem", note=True), operator=_operator())

    rows = _rows()
    assert rows[_ACTION].deletes_at_import is True
    assert "note" in str(rows[_ACTION].parameter_schema)
    assert set(_facts(rows[_ACTION]).values()) == {None}
    assert _facts(rows[_LIST]) == list_facts
    line = _waiting_line()
    assert line is not None
    assert 'data-ops="1"' in line
    (audit,) = _audit_rows()
    assert audit.operator_sub == _PERSON
    assert audit.payload["facts_emptied"] is True
    assert audit.payload["changes"] == [
        {
            "op_id": _ACTION,
            "fact": DELETE_DECISION_FACT,
            "value_before": False,
            "value_after": True,
        }
    ]


def test_a_new_delete_that_also_gains_a_parameter_needs_an_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _first_import_confirmed(monkeypatch)
    before = _rows()

    with pytest.raises(ImportNeedsOperatorError, match="operations in no group"):
        _import(_spec("DeleteItem", note=True))

    after = _rows()
    assert after[_ACTION].deletes_at_import is False
    assert after[_ACTION].parameter_schema == before[_ACTION].parameter_schema
    assert _facts(after[_ACTION]) == _facts(before[_ACTION])
    assert _waiting_line() is None
    assert _audit_rows() == []


def test_after_a_new_confirm_an_import_of_the_unchanged_file_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _first_import_confirmed(monkeypatch)
    _import(_spec("DeleteItem"), operator=_operator())
    assert len(_audit_rows()) == 1
    _confirm_line(monkeypatch)
    confirmed = _facts(_rows()[_ACTION])
    assert confirmed["deletes"] is True

    _import(_spec("DeleteItem"), operator=_operator())

    assert _facts(_rows()[_ACTION]) == confirmed
    assert _waiting_line() is None
    assert len(_audit_rows()) == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("runItem", _spec("runItem"), id="same-file"),
        pytest.param("runItem", _spec("startItem"), id="new-name-without-delete"),
        pytest.param("runItem", _spec("runItem", summary="Start an item"), id="new-summary"),
        pytest.param("DeleteItem", _spec("runItem"), id="decision-goes-to-no"),
    ],
)
def test_import_that_does_not_turn_an_operation_into_a_delete_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    _first_import_confirmed(monkeypatch, operation_id=first)
    before = {op_id: _facts(row) for op_id, row in _rows().items()}

    _import(second, operator=_operator())

    assert {op_id: _facts(row) for op_id, row in _rows().items()} == before
    assert _waiting_line() is None
    assert _audit_rows() == []


def test_an_import_with_no_operator_is_refused_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _first_import_confirmed(monkeypatch)
    before = _rows()

    with pytest.raises(ImportNeedsOperatorError, match="operations in no group"):
        _import(_spec("DeleteItem"))

    after = _rows()
    assert after[_ACTION].deletes_at_import is False
    assert _facts(after[_ACTION]) == _facts(before[_ACTION])
    assert _waiting_line() is None
    assert _audit_rows() == []


@pytest.mark.parametrize("with_operator", [True, False], ids=["operator", "no-operator"])
def test_an_import_session_that_holds_the_operation_reads_the_confirm(
    with_operator: bool,
) -> None:
    """The import's session loads the operation, the console confirms it, then the import runs."""
    _seed_tenant(_TENANT, "tenant-loose-items")
    _import(_spec("runItem"), operator=_operator())
    operator = _operator() if with_operator else None
    scope = ConnectorScope(product=_PRODUCT, version=_VERSION, impl_id=_IMPL_ID, tenant_id=_TENANT)

    async def _do() -> None:
        async with get_sessionmaker()() as session:
            held = (
                await session.execute(
                    select(EndpointDescriptor).where(
                        EndpointDescriptor.product == _PRODUCT,
                        EndpointDescriptor.op_id == _ACTION,
                    )
                )
            ).scalar_one()
            assert held.deletes is None
            async with get_sessionmaker()() as console:
                waiting = await waiting_ungrouped(console, scope)
                assert waiting is not None
                assert (
                    await confirm_ungrouped_as_suggested(console, scope, check=waiting.check) == 2
                )
                await console.commit()
            try:
                await register_ingested_operations(
                    product=_PRODUCT,
                    version=_VERSION,
                    impl_id=_IMPL_ID,
                    spec_source="items.yaml",
                    operations=parse_openapi("items.yaml", content=_spec("DeleteItem")),
                    tenant_id=_TENANT,
                    session=session,
                    embedding_service=_embedding(),
                    register_shim=False,
                    operator=operator,
                )
            except ImportNeedsOperatorError:
                await session.rollback()
                raise
            await session.commit()

    if not with_operator:
        with pytest.raises(ImportNeedsOperatorError, match="operations in no group"):
            asyncio.run(_do())
        assert _facts(_rows()[_ACTION])["deletes"] is False
        assert _waiting_line() is None
        assert _audit_rows() == []
        return

    asyncio.run(_do())

    assert set(_facts(_rows()[_ACTION]).values()) == {None}
    line = _waiting_line()
    assert line is not None
    assert 'data-ops="1"' in line
    (audit,) = _audit_rows()
    assert audit.operator_sub == _PERSON
    assert audit.payload["facts_emptied"] is True
    assert [change["op_id"] for change in audit.payload["changes"]] == [_ACTION]
