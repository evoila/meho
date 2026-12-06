# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The line "Operations in no group" of the "not confirmed" table in the console.

* The table has one more line for the imported operations of the connector
  that are in no group, with its counts and a tick box for an Admin.
* Opening the line shows the operations.
* Ticking the line with a fresh sign-in stores their facts; without a fresh
  sign-in, or with an agent login, nothing is stored.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _IMPL_ID,
    _OP_ADMIN,
    _PRODUCT,
    _TENANT_A,
    _VERSION,
    _bff_env,  # noqa: F401 -- the autouse fixture of the drawer tests
    _client_with_role,
    _edit_headers,
    _seed_connector,
    _seed_tenant,
    _waiting_table,
)

_NO_GROUP = ("GET:/api/v1/loose/list", "POST:/api/v1/loose/add")


def _seed_with_no_group_ops() -> None:
    """One connector with its groups, and two imported operations in no group."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A)

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for op_id in _NO_GROUP:
                method, path = op_id.split(":", 1)
                session.add(
                    EndpointDescriptor(
                        tenant_id=_TENANT_A,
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
    assert "2 of them have empty facts." in row
    cells = [c.strip() for c in re.findall(r'<td class="text-right[^"]*">([^<]*)</td>', row)]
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
    assert set(_effects().values()) == {None}


def test_an_agent_login_stores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_with_no_group_ops()
    check = _line_check(_waiting_table().text)

    response = _click(monkeypatch, {"ungrouped": check}, principal_kind="agent")

    assert response.status_code == 200, response.text
    assert "a person confirms the attributes of a group" in response.text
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
