# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The writes of the connector review drawer when a connector id has several copies.

* A console write that names no copy is refused when the id has more than
  one copy, at the moment of the write and before anything is stored. A
  platform admin opens the drawer of the only, install-wide copy; a tenant
  copy with the same group is imported; the click from the open form then
  answers ``409`` with the dialog that lists the copies, and both copies
  are unchanged. This holds for the confirm of a group, the confirm of the
  line "Operations in no group" and the edit of one operation.
* A change of the risk level or approval is stored as an override under
  the name of the operation, so it holds in every copy. The drawer says so
  before the save, and after an edit with the tenant's copy picked, the
  review read of both copies shows the new value.

The copies are made by importing an API file through the importer.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from sqlalchemy import func, select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationPolicyOverride
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _OP_ID,
    _TENANT_A,
    _bff_env,
    _seed_tenant,
)
from tests.test_ui_review_pick_copy import (
    _REVIEW,
    _import_copy,
    _Person,
    _seed_two_copies,
    _state,
)

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_UNCHANGED = (None, None)


def _overrides() -> int:
    async def _do() -> int:
        async with get_sessionmaker()() as session:
            return int(
                (
                    await session.execute(select(func.count()).select_from(OperationPolicyOverride))
                ).scalar_one()
            )

    return asyncio.run(_do())


def _assert_refused_with_the_copies(response: Any) -> None:
    assert response.status_code == 409, response.text
    assert "data-review-pick-copy" in response.text
    assert "data-pick-copy-refused" in response.text
    assert response.headers["Meho-Review-Pick-Copy"] == "1"
    assert response.headers["HX-Retarget"] == "#connectors-modal-container"


def _open_the_only_install_copy(monkeypatch: pytest.MonkeyPatch) -> tuple[_Person, str, str]:
    """A platform admin opens the drawer of the only copy, then a tenant copy is imported.

    Returns the person, the group body and the "not confirmed" table, as the
    open drawer shows them.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _import_copy(None)
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN, platform_admin=True)
    drawer = person.get(_REVIEW)
    assert drawer.status_code == 200, drawer.text
    assert "?prefer=" not in drawer.text
    body = person.get(f"{_REVIEW}/groups/resources").text
    table = person.get(f"{_REVIEW}/waiting-groups").text
    _import_copy(_TENANT_A)
    return person, body, table


def test_a_group_confirm_that_names_no_copy_is_refused_after_a_second_copy_comes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, body, _table = _open_the_only_install_copy(monkeypatch)
    try:
        url = re.search(r'hx-post="([^"]+/confirm-attributes)"', body)
        assert url is not None, body
        response = person.post(url.group(1))
    finally:
        person.stop()

    _assert_refused_with_the_copies(response)
    assert _state(None) == _UNCHANGED
    assert _state(_TENANT_A) == _UNCHANGED


def test_a_line_confirm_that_names_no_copy_is_refused_after_a_second_copy_comes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, _body, table = _open_the_only_install_copy(monkeypatch)
    try:
        url = re.search(r'hx-post="([^"]+/confirm-groups)"', table)
        check = re.search(r'name="ungrouped"\s+value="([^"]+)"', table)
        assert url is not None and check is not None, table
        response = person.post(url.group(1), {"ungrouped": check.group(1)})
    finally:
        person.stop()

    _assert_refused_with_the_copies(response)
    assert _state(None) == _UNCHANGED
    assert _state(_TENANT_A) == _UNCHANGED


def test_an_operation_edit_that_names_no_copy_is_refused_after_a_second_copy_comes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, body, _table = _open_the_only_install_copy(monkeypatch)
    try:
        url = re.search(r'hx-patch="([^"]+/operations/GET:/api/v1/resource)"', body)
        assert url is not None, body
        response = person.client.patch(
            url.group(1), data={"requires_approval": "true"}, headers=person.headers()
        )
    finally:
        person.stop()

    _assert_refused_with_the_copies(response)
    assert _overrides() == 0


def _approval_of(text: str) -> str:
    row = text[text.index(f'data-op-id="{_OP_ID}"') :]
    found = re.search(r'data-control="requires_approval"\s+data-current="(true|false)"', row)
    assert found is not None, row
    return found.group(1)


def test_an_approval_edit_on_the_picked_copy_holds_for_both_copies_as_the_drawer_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        pick = person.get(_REVIEW).text
        before = {
            copy: person.get(f"{_REVIEW}/groups/resources?prefer={copy}").text
            for copy in ("tenant", "builtin")
        }
        edit = person.client.patch(
            f"/ui/connectors/registry/{_CONNECTOR_ID}/operations/{_OP_ID}?prefer=tenant",
            data={"requires_approval": "true"},
            headers=person.headers(),
        )
        after = {
            copy: person.get(f"{_REVIEW}/groups/resources?prefer={copy}").text
            for copy in ("tenant", "builtin")
        }
    finally:
        person.stop()

    assert "data-pick-copy-policy-note" in pick
    assert "only the selected copy" not in pick
    assert "data-op-policy-every-copy" in before["tenant"]
    assert {copy: _approval_of(text) for copy, text in before.items()} == {
        "tenant": "false",
        "builtin": "false",
    }
    assert edit.status_code == 200, edit.text
    assert {copy: _approval_of(text) for copy, text in after.items()} == {
        "tenant": "true",
        "builtin": "true",
    }
    assert _overrides() == 1
