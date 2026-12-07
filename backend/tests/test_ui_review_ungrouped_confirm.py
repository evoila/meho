# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The line "Operations in no group" of the "not confirmed" table in the console.

* The table has one more line for the imported operations of the connector
  that are in no group, with its counts and a tick box for an Admin.
* Opening the line shows the operations.
* Ticking the line with a fresh sign-in stores their facts; without a fresh
  sign-in, or with an agent login, nothing is stored, and the panel names the
  line.
* A connector with no group row is listed, shows the line, and the click
  confirms its operations.
* An operation whose facts are stored keeps them.
* Opening the line asks for nothing; the save keeps its prompt.
* With a tenant copy and an install copy of the same id, and no copy named,
  the drawer, the table and the line answer ``409`` with the dialog "Pick a
  copy", which lists the copies.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from html.parser import HTMLParser
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest.group_attributes import STORED_ANSWERS
from meho_backplane.operations.ingest.imported_groups import imported_counts
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _IMPL_ID,
    _OP_ADMIN,
    _PRODUCT,
    _TENANT_A,
    _VERSION,
    _bff_env,
    _client_with_role,
    _edit_headers,
    _seed_connector,
    _seed_tenant,
    _waiting_table,
)

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_NO_GROUP = ("GET:/api/v1/loose/list", "POST:/api/v1/loose/add")

#: The seven stored facts of an operation a person confirmed earlier.
_STORED: dict[str, Any] = {
    "effect": "change",
    "changes_rights": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}


def _seed_with_no_group_ops(
    *, groups: bool = True, tenant_id: uuid.UUID | None = _TENANT_A, stored: str | None = None
) -> None:
    """Two imported operations of the connector in no group, under *tenant_id*.

    *groups* seeds the connector's groups too. The operation *stored* has
    its seven facts stored already. The tenant row is seeded with a tenant
    copy only.
    """
    if tenant_id is not None:
        _seed_tenant(tenant_id, "tenant-a")
    if groups:
        _seed_connector(tenant_id=tenant_id)

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for op_id in _NO_GROUP:
                method, path = op_id.split(":", 1)
                facts = _STORED if op_id == stored else {}
                session.add(
                    EndpointDescriptor(
                        tenant_id=tenant_id,
                        product=_PRODUCT,
                        version=_VERSION,
                        impl_id=_IMPL_ID,
                        op_id=op_id,
                        source_kind="ingested",
                        method=method,
                        path=path,
                        summary=f"{method} {path}",
                        group_id=None,
                        tags=["test"],
                        parameter_schema={"type": "object"},
                        safety_level="safe",
                        requires_approval=False,
                        is_enabled=method == "GET",
                        deletes_at_import=False,
                        **facts,
                    )
                )

    asyncio.run(_do())


def _effects() -> dict[str, str | None]:
    """The stored ``effect`` of each imported operation in no group."""

    async def _do() -> dict[str, str | None]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(EndpointDescriptor.op_id, EndpointDescriptor.effect).where(
                    EndpointDescriptor.group_id.is_(None),
                    EndpointDescriptor.source_kind == "ingested",
                )
            )
            return dict(rows.tuples().all())

    return asyncio.run(_do())


def _stored_facts(op_id: str) -> dict[str, Any]:
    async def _do() -> dict[str, Any]:
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
                )
            ).scalar_one()
            return {name: getattr(row, name) for name in STORED_ANSWERS}

    return asyncio.run(_do())


def _ungrouped_undeclared() -> int:
    """``ungrouped_undeclared_op_count`` of the connector, as the list read counts it."""

    async def _do() -> int:
        async with get_sessionmaker()() as session:
            counts = await imported_counts(session, tenant_id=_TENANT_A, connector_id=_CONNECTOR_ID)
        [connector] = counts.connectors
        return connector.ungrouped_undeclared_op_count

    return asyncio.run(_do())


def _group_marks() -> set[str | None]:
    async def _do() -> set[str | None]:
        async with get_sessionmaker()() as session:
            marks = await session.execute(select(OperationGroup.attributes_confirmed_by))
            return set(marks.scalars())

    return asyncio.run(_do())


def _line_check(table: str) -> str:
    [check] = re.findall(r'name="ungrouped"\s+value="([^"]+)"', table)
    return check


def _click(
    monkeypatch: pytest.MonkeyPatch,
    data: dict[str, Any],
    *,
    fresh: bool = True,
    principal_kind: str | None = None,
) -> Any:
    import meho_backplane.ui.routes.connectors.review_bulk as bulk_mod

    async def _sign_in(_operator: Any) -> object | None:
        return object() if fresh else None

    monkeypatch.setattr(bulk_mod, "console_run_auth", _sign_in)
    client, mock, token = _client_with_role(
        tenant_id=_TENANT_A,
        operator_sub=_OP_ADMIN,
        role=TenantRole.TENANT_ADMIN,
        principal_kind=principal_kind,
    )
    try:
        return client.post(
            f"/ui/connectors/registry/{_CONNECTOR_ID}/review/confirm-groups",
            data=data,
            headers=_edit_headers(token),
        )
    finally:
        mock.stop()


def test_the_table_has_a_line_for_the_operations_in_no_group() -> None:
    _seed_with_no_group_ops()

    table = _waiting_table().text

    [row] = re.findall(r"<tr data-waiting-ungrouped.*?</tr>", table, flags=re.S)
    assert "Operations in no group" in row
    assert 'data-ops="2"' in row
    assert "Stores the facts of 2 operations with empty facts." in row
    assert "Leaves 0 operations as they are." in row
    cells = [
        c.strip()
        for c in re.findall(r'<td class="text-right[^"]*">(?:<span id="[^"]+">)?([^<]*)<', row)
    ]
    assert cells == ["2", "1", "1", "1", "0", "0", "0"]
    assert f'hx-get="/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped"' in row
    assert _line_check(table)


def test_an_operator_sees_the_line_without_a_tick_box() -> None:
    _seed_with_no_group_ops()

    table = _waiting_table(TenantRole.OPERATOR).text

    assert "data-waiting-ungrouped" in table
    assert 'name="ungrouped"' not in table


def test_opening_the_line_shows_the_operations() -> None:
    _seed_with_no_group_ops()
    client, mock, _token = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.OPERATOR
    )
    try:
        response = client.get(
            f"/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped",
            headers={"HX-Request": "true"},
        )
    finally:
        mock.stop()

    assert response.status_code == 200, response.text
    for op_id in _NO_GROUP:
        assert f'data-ungrouped-op="{op_id}"' in response.text
    assert response.text.count("data-ungrouped-op-waits") == 2


def test_ticking_the_line_stores_the_facts_of_the_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_with_no_group_ops()
    check = _line_check(_waiting_table().text)

    response = _click(monkeypatch, {"ungrouped": check})

    assert response.status_code == 200, response.text
    assert "Confirmed 2 operations" in response.text
    assert "data-waiting-ungrouped" not in response.text
    assert _effects() == {_NO_GROUP[0]: "read", _NO_GROUP[1]: "change"}
    assert _group_marks() == {None}


def test_without_a_fresh_sign_in_the_line_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_with_no_group_ops()
    check = _line_check(_waiting_table().text)

    response = _click(monkeypatch, {"ungrouped": check}, fresh=False)

    assert response.status_code == 200, response.text
    assert 'data-action="sign-in-to-confirm"' in response.text
    assert (
        "Confirming the operations in no group needs a recent sign-in. Sign in again, "
        "then confirm the operations in no group. Nothing was stored."
    ) in response.text
    assert set(_effects().values()) == {None}


def test_an_agent_login_stores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_with_no_group_ops()
    check = _line_check(_waiting_table().text)

    response = _click(monkeypatch, {"ungrouped": check}, principal_kind="agent")

    assert response.status_code == 200, response.text
    assert "a person confirms the operations in no group" in response.text
    assert set(_effects().values()) == {None}


@pytest.mark.parametrize("values", [["", ""], [""], ["a", "b"]])
def test_a_hand_made_line_value_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, values: list[str]
) -> None:
    _seed_with_no_group_ops()

    response = _click(monkeypatch, {"ungrouped": values})

    assert response.status_code == 200, response.text
    assert "The list of ticked lines is not valid" in response.text
    assert set(_effects().values()) == {None}


def test_a_connector_with_no_waiting_line_shows_no_line() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A)

    table = _waiting_table().text

    assert "data-waiting-ungrouped" not in table


def _get(path: str, role: TenantRole = TenantRole.TENANT_ADMIN) -> Any:
    client, mock, _token = _client_with_role(tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=role)
    try:
        return client.get(path, headers={"HX-Request": "true"})
    finally:
        mock.stop()


def test_a_connector_with_no_group_row_is_confirmed_in_the_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_with_no_group_ops(groups=False)
    assert _group_marks() == set()

    listed = _get("/ui/connectors/registry")
    assert f'hx-get="/ui/connectors/registry/{_CONNECTOR_ID}/review"' in listed.text
    drawer = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review")
    assert drawer.status_code == 200, drawer.text
    assert f'hx-get="/ui/connectors/registry/{_CONNECTOR_ID}/review/waiting-groups"' in drawer.text
    table = _waiting_table().text
    assert "data-waiting-ungrouped" in table
    assert _ungrouped_undeclared() == 2

    response = _click(monkeypatch, {"ungrouped": _line_check(table)})

    assert response.status_code == 200, response.text
    assert "Confirmed 2 operations" in response.text
    assert _effects() == {_NO_GROUP[0]: "read", _NO_GROUP[1]: "change"}
    assert _ungrouped_undeclared() == 0
    assert "data-waiting-ungrouped" not in _waiting_table().text


def test_an_operation_with_stored_facts_keeps_them(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_with_no_group_ops(stored=_NO_GROUP[0])
    table = _waiting_table().text
    [row] = re.findall(r"<tr data-waiting-ungrouped.*?</tr>", table, flags=re.S)
    assert 'data-ops="1"' in row
    assert "Stores the facts of 1 operation with empty facts." in row
    assert "Leaves 1 operation as it is." in row
    opened = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped")
    assert opened.text.count("data-ungrouped-op-kept") == 1
    [kept] = re.findall(rf'data-ungrouped-op="{_NO_GROUP[0]}".*?</li>', opened.text, flags=re.S)
    assert re.search(r"stored:\s*change", kept)
    assert "as suggested" not in kept

    response = _click(monkeypatch, {"ungrouped": _line_check(table)})

    assert response.status_code == 200, response.text
    assert "Confirmed 1 operation\n" in response.text
    assert _stored_facts(_NO_GROUP[0]) == _STORED
    assert _effects()[_NO_GROUP[1]] == "change"
    assert _ungrouped_undeclared() == 0


class _Tree(HTMLParser):
    """The attributes of each open element, with the attributes of its parents."""

    _VOID = frozenset({"input", "br", "img", "meta", "link", "hr"})

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[dict[str, str | None]] = []
        self.found: dict[str, list[dict[str, str | None]]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = dict(attrs)
        for mark in ("data-bulk-confirm", "data-ungrouped-details"):
            if mark in element:
                self.found[mark] = [*self.stack, element]
        if tag not in self._VOID:
            self.stack.append(element)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self._VOID and self.stack:
            self.stack.pop()


def _confirm_prompt(chain: list[dict[str, str | None]]) -> str | None:
    """The ``hx-confirm`` that htmx 2 uses for a request of the last element of *chain*.

    The element's own value counts first; then the nearest parent with the
    attribute, unless a parent on the way names it in ``hx-disinherit``.
    """
    element = chain[-1]
    if "hx-confirm" in element:
        return element["hx-confirm"]
    for parent in reversed(chain[:-1]):
        disinherit = (parent.get("hx-disinherit") or "").split()
        if "hx-confirm" in disinherit or "*" in disinherit:
            return None
        if "hx-confirm" in parent:
            return parent["hx-confirm"]
    return None


def test_opening_the_line_asks_for_nothing_and_the_save_keeps_its_prompt() -> None:
    _seed_with_no_group_ops()
    tree = _Tree()
    tree.feed(_waiting_table().text)

    opening = tree.found["data-ungrouped-details"]
    saving = tree.found["data-bulk-confirm"]

    assert opening[-1]["hx-get"] == f"/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped"
    assert _confirm_prompt(opening) is None
    assert _confirm_prompt(saving) == (
        "Store the suggested facts? For a ticked group: every operation. "
        'For the line "Operations in no group": only the operations with empty facts.'
    )


def test_two_copies_of_the_id_and_no_copy_named_answer_409() -> None:
    _seed_with_no_group_ops(groups=False)
    _seed_with_no_group_ops(groups=False, tenant_id=None)

    drawer = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review")
    table = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/waiting-groups")
    line = _get(f"/ui/connectors/registry/{_CONNECTOR_ID}/review/ungrouped")

    assert drawer.status_code == table.status_code == line.status_code == 409
    for response in (drawer, table, line):
        assert "data-review-pick-copy" in response.text
        assert response.headers["Meho-Review-Pick-Copy"] == "1"
