# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The switches of the review drawer next to the per-op edit.

* An Admin of the tenant switches one operation of an install-wide
  connector off and on for the tenant, and back to the install default;
  the same for a whole group, and for an operation in no group. Another
  tenant's setting stays as it was.
* A person switches one imported operation in no group on and off; the row
  shows the new state and the warnings of the edit. The answer is the whole
  "not confirmed" table with the list open: the line has its new count and
  check value, and its tick box is not ticked. A confirm with the new value
  works, and a confirm with an old value stores nothing, also when an
  import added an operation in between.
* After every operation in no group is confirmed, the drawer still opens
  their list, and a person switches one of them.
* Every switch works on the picked copy. A switch that names no copy of an
  id with two copies stores nothing and answers with the dialog "Pick a
  copy". A switch of a row that is not as the page showed it (an import
  moved the operation into a group, or the list leaves the operation out)
  is refused, and stores no setting and no audit row.
* Every address has the op id in encoded form, so an op id with a ``?`` in
  it reaches that operation and the picked copy.
* The tenant switches do not show on an install-wide copy while the tenant
  holds its own copy; a hand-made request stays refused.
* The tenant switches find the connector the drawer shows, also when its
  version has a hyphen in it.
* A person who may not write sees no switch, and a hand-made request from
  that person is refused and stores nothing.
* Each write leaves the audit row of the write it calls.

The operations are made by importing a small API file through the importer
(:func:`_import`), as in the tests of the copy picker.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, TenantOperationSetting
from meho_backplane.operations.ingest._internals import OP_EDIT_OP
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.ungrouped_confirm import OP_CONFIRM_UNGROUPED_ATTRIBUTES
from meho_backplane.operations.tenant_operation_settings import OP_TENANT_OPERATION_SETTING
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _IMPL_ID,
    _OP_ID,
    _PRODUCT,
    _TENANT_A,
    _VERSION,
    _bff_env,
    _client_with_role,
    _edit_headers,
    _seed_tenant,
)
from tests.test_ui_review_pick_copy import _NO_GROUP_OP, _SPEC, _Person

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_REVIEW = f"/ui/connectors/registry/{_CONNECTOR_ID}/review"


def _in_path(op_id: str) -> str:
    """The op id as the pages put it into an address."""
    return quote(op_id, safe="/")


_OP_SETTING = f"{_REVIEW}/tenant-setting/operations/{_in_path(_OP_ID)}"
_LOOSE_SETTING = f"{_REVIEW}/tenant-setting/operations/{_in_path(_NO_GROUP_OP)}"
_GROUP_SETTING = f"{_REVIEW}/tenant-setting/groups/resources"
_SWITCH = f"{_REVIEW}/ungrouped/{_in_path(_NO_GROUP_OP)}"

#: What the tenant switch of a row sends next to ``enabled``: where the page showed the row.
_IN_GROUP = {"group": "resources"}
_IN_NO_GROUP = {"row": "ungrouped"}

#: One more operation that a later import of the API file adds, in no group.
_MORE_OP = "GET:/api/v1/loose/more"
_MORE_SPEC = (
    _SPEC
    + """  /api/v1/loose/more:
    get:
      operationId: listMore
      summary: List more loose items
      responses: {"200": {description: More loose items.}}
"""
)

#: Two operations whose op id has a ``?`` in it, next to the two without.
_QUERY_GROUPED = f"{_OP_ID}?action=start"
_QUERY_LOOSE = f"{_NO_GROUP_OP}?action=start"
_QUERY_SPEC = (
    _SPEC
    + """  /api/v1/resource?action=start:
    get:
      operationId: startResources
      summary: Start the resources
      responses: {"200": {description: Started.}}
  /api/v1/loose/list?action=start:
    get:
      operationId: startLoose
      summary: Start the loose items
      responses: {"200": {description: Started.}}
"""
)
_QUERY_ASSIGN = {_QUERY_GROUPED: "resources", _QUERY_LOOSE: "none"}

#: A connector whose version has a hyphen in it, as a date-based version has.
_DATED = ("acme", "2026-04", "acme-robot")
_DATED_ID = "acme-robot-2026-04"

_GROUP = {
    "group_key": "resources",
    "name": "Resources",
    "when_to_use": (
        "Use when the operator lists the resources of the service. "
        "Covers every read of the resource list."
    ),
}


class _GroupingModel:
    """The grouping model of an import: the group, then the assignment, then no new group.

    A new import of a connector that has the group asks for the assignment
    first (*regroup*).
    """

    def __init__(self, assign: dict[str, str], *, regroup: bool) -> None:
        self._answers = [json.dumps(assign)]
        if not regroup:
            self._answers.insert(0, json.dumps([_GROUP]))

    async def generate_json(
        self, *, system_prompt: str, user_prompt: str, max_output_tokens: int
    ) -> str:
        return self._answers.pop(0) if self._answers else "[]"


def _import(
    tenant_id: uuid.UUID | None,
    *,
    connector: tuple[str, str, str] = (_PRODUCT, _VERSION, _IMPL_ID),
    loose_in_group: bool = False,
    spec: str = _SPEC,
    more: dict[str, str] | None = None,
    again: bool = False,
) -> None:
    """Import the API file as the tenant's copy, or as the install-wide copy for ``None``.

    The grouping puts ``_OP_ID`` into the group ``resources``, and
    ``_NO_GROUP_OP`` into no group, or into the group with *loose_in_group*:
    a new import of a copy that has the group. *spec* is the API file and
    *more* the place of each operation it adds. *again* is a new import of
    a copy that has the group.
    """
    importer = Operator(
        sub="importer",
        name="Importing Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id or _TENANT_A,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=tenant_id is None,
    )
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.side_effect = lambda *a, **k: [
        [0.25] * 384 for _ in (a[0] if a else next(iter(k.values())))
    ]
    embedding.dimension = 384
    assign = {_OP_ID: "resources", _NO_GROUP_OP: "resources" if loose_in_group else "none"}
    assign.update(more or {})
    product, version, impl_id = connector

    async def _do() -> None:
        model = _GroupingModel(assign, regroup=loose_in_group or again)
        await IngestionPipelineService(
            importer,
            sessionmaker=get_sessionmaker(),
            embedding_service=embedding,
            llm_client_factory=lambda: model,
        ).ingest(
            product=product,
            version=version,
            impl_id=impl_id,
            specs=[
                SpecSource(
                    uri="harbor.yaml",
                    content=spec.replace(f'version: "{_VERSION}"', f'version: "{version}"'),
                )
            ],
            tenant_id=tenant_id,
        )

    asyncio.run(_do())


def _install_import(connector: tuple[str, str, str] = (_PRODUCT, _VERSION, _IMPL_ID)) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _import(None, connector=connector)


def _settings(tenant_id: uuid.UUID) -> dict[str, bool]:
    """The stored tenant settings of *tenant_id*: ``{op_id: enabled}``."""

    async def _do() -> dict[str, bool]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(TenantOperationSetting.op_id, TenantOperationSetting.enabled).where(
                    TenantOperationSetting.tenant_id == tenant_id
                )
            )
            return dict(rows.tuples().all())

    return asyncio.run(_do())


def _versions() -> set[str]:
    async def _do() -> set[str]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(TenantOperationSetting.version))
            return set(rows.scalars())

    return asyncio.run(_do())


def _audit(op_id: str) -> list[dict[str, Any]]:
    """The payloads of the audit rows of *op_id*, oldest first."""

    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog).where(AuditLog.path == op_id).order_by(AuditLog.occurred_at)
            )
            return [dict(row.payload or {}) for row in rows.scalars()]

    return asyncio.run(_do())


def _enabled(tenant_id: uuid.UUID | None, op_id: str = _NO_GROUP_OP) -> bool:
    async def _do() -> bool:
        clause = (
            EndpointDescriptor.tenant_id.is_(None)
            if tenant_id is None
            else EndpointDescriptor.tenant_id == tenant_id
        )
        async with get_sessionmaker()() as session:
            value = (
                await session.execute(
                    select(EndpointDescriptor.is_enabled).where(
                        clause, EndpointDescriptor.op_id == op_id
                    )
                )
            ).scalar_one()
            return bool(value)

    return asyncio.run(_do())


def _person(
    monkeypatch: pytest.MonkeyPatch,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    *,
    platform_admin: bool | None = None,
) -> _Person:
    return _Person(monkeypatch, role, platform_admin=platform_admin)


def _send(person: _Person, method: str, url: str, data: dict[str, str]) -> Any:
    return person.client.request(method, url, data=data, headers=person.headers())


def _hx(text: str, verb: str, path: str) -> str:
    """The URL of the ``hx-<verb>`` attribute that starts with *path*, as the page has it."""
    found = re.search(rf'hx-{verb}="({re.escape(path)}[^"]*)"', text)
    assert found is not None, text
    return found.group(1)


def _check(text: str) -> str:
    found = re.search(r'name="ungrouped"\s+value="([^"]+)"', text)
    assert found is not None, text
    return found.group(1)


# ---------------------------------------------------------------------------
# A tenant's own setting for one operation and for a group
# ---------------------------------------------------------------------------


def test_admin_switches_an_operation_on_and_off_for_the_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    client_b, mock_b, csrf_b = _client_with_role(
        tenant_id=_TENANT_B, operator_sub="admin-b", role=TenantRole.TENANT_ADMIN
    )
    try:
        set_b = client_b.put(
            _OP_SETTING, data={"enabled": "on", **_IN_GROUP}, headers=_edit_headers(csrf_b)
        )
    finally:
        mock_b.stop()
    assert set_b.status_code == 200, set_b.text
    person = _person(monkeypatch)
    try:
        on = _send(person, "PUT", _OP_SETTING, {"enabled": "on", **_IN_GROUP})
        off = _send(person, "PUT", _OP_SETTING, {"enabled": "off", **_IN_GROUP})
    finally:
        person.stop()

    assert on.status_code == 200, on.text
    assert f'data-op-id="{_OP_ID}"' in on.text
    assert 'data-op-tenant-setting="on"' in on.text
    assert off.status_code == 200, off.text
    assert 'data-op-tenant-setting="off"' in off.text
    assert "This tenant: off." in off.text
    assert _settings(_TENANT_A) == {_OP_ID: False}
    assert _settings(_TENANT_B) == {_OP_ID: True}
    audit = [
        r for r in _audit(OP_TENANT_OPERATION_SETTING) if r["target_tenant_id"] == str(_TENANT_A)
    ]
    assert [row["tenant_enabled"] for row in audit] == [True, False]
    assert {row["op_id"] for row in audit} == {_OP_ID}


def test_use_the_install_default_removes_the_tenant_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        _send(person, "PUT", _OP_SETTING, {"enabled": "on", **_IN_GROUP})
        back = _send(person, "PUT", _OP_SETTING, {"enabled": "default", **_IN_GROUP})
    finally:
        person.stop()

    assert back.status_code == 200, back.text
    assert 'data-op-tenant-setting="default"' in back.text
    assert "Install default: off." in back.text
    assert "This tenant: uses the install default." in back.text
    assert _settings(_TENANT_A) == {}
    assert [row["tenant_enabled"] for row in _audit(OP_TENANT_OPERATION_SETTING)] == [True, None]


def test_the_row_shows_three_switches_and_asks_before_it_turns_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        body = person.get(f"{_REVIEW}/groups/resources").text
    finally:
        person.stop()

    row = body[body.index(f'data-op-id="{_OP_ID}"') :]
    assert "data-op-tenant-controls" in row
    assert row.count('data-control="tenant_setting"') == 3
    assert row.count('name="group" value="resources"') == 3
    # The install default is off, so "on" asks first; "default" keeps it off.
    assert row.count(f'hx-confirm="Enable {_OP_ID} for dispatch in this tenant?') == 1
    assert 'data-value="default"' in row


def test_admin_switches_a_group_on_off_and_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        on = _send(person, "PUT", _GROUP_SETTING, {"enabled": "on"})
        on_settings = _settings(_TENANT_A)
        off = _send(person, "PUT", _GROUP_SETTING, {"enabled": "off"})
        off_settings = _settings(_TENANT_A)
        back = _send(person, "PUT", _GROUP_SETTING, {"enabled": "default"})
        group_body = person.get(f"{_REVIEW}/groups/resources").text
    finally:
        person.stop()

    assert on.status_code == 200, on.text
    assert 'data-op-tenant-setting="on"' in on.text
    assert 'data-group-tenant-controls="resources"' in on.text
    assert on_settings == {_OP_ID: True}
    assert 'data-op-tenant-setting="off"' in off.text
    assert off_settings == {_OP_ID: False}
    assert 'data-op-tenant-setting="default"' in back.text
    assert _settings(_TENANT_A) == {}
    assert _settings(_TENANT_B) == {}
    controls = group_body[group_body.index("data-group-tenant-controls") :]
    controls = controls[: controls.index("data-group-tenant-setting-result")]
    assert controls.count('data-control="group_tenant_setting"') == 3
    assert controls.count("hx-confirm=") == 2
    audit = _audit(OP_TENANT_OPERATION_SETTING)
    assert [row["tenant_enabled"] for row in audit] == [True, False, None]
    assert {row["group_key"] for row in audit} == {"resources"}


def test_an_operator_sees_no_switch_and_a_hand_made_request_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch, TenantRole.OPERATOR)
    try:
        body = person.get(f"{_REVIEW}/groups/resources")
        listed = person.get(f"{_REVIEW}/ungrouped")
        refused = [
            _send(person, "PUT", _OP_SETTING, {"enabled": "on", **_IN_GROUP}),
            _send(person, "PUT", _GROUP_SETTING, {"enabled": "on"}),
            _send(person, "PUT", _LOOSE_SETTING, {"enabled": "on", **_IN_NO_GROUP}),
            _send(person, "PATCH", _SWITCH, {"is_enabled": "true"}),
        ]
    finally:
        person.stop()

    assert body.status_code == 200, body.text
    assert "data-op-tenant-controls" not in body.text
    assert "data-group-tenant-controls" not in body.text
    assert listed.status_code == 200, listed.text
    assert "data-op-tenant-controls" not in listed.text
    assert 'data-control="ungrouped_is_enabled"' not in listed.text
    assert [response.status_code for response in refused] == [403] * 4
    assert _settings(_TENANT_A) == {}
    assert not _enabled(None)
    assert _audit(OP_TENANT_OPERATION_SETTING) == []
    assert _audit(OP_EDIT_OP) == []


def test_a_tenant_import_has_no_tenant_switch_and_a_hand_made_one_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        body = person.get(f"{_REVIEW}/groups/resources").text
        listed = person.get(f"{_REVIEW}/ungrouped").text
        refused_op = _send(person, "PUT", _OP_SETTING, {"enabled": "off", **_IN_GROUP})
        refused_group = _send(person, "PUT", _GROUP_SETTING, {"enabled": "off"})
    finally:
        person.stop()

    assert "data-op-tenant-controls" not in body
    assert "data-group-tenant-controls" not in body
    assert "data-op-tenant-controls" not in listed
    assert refused_op.status_code == 400
    assert "Edit rejected" in refused_op.text
    assert "its own copy" in refused_op.text
    assert refused_group.headers["HX-Retarget"] == "next [data-group-tenant-setting-result]"
    assert "Not switched" in refused_group.text
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


@pytest.mark.parametrize(
    ("method", "url", "data"),
    [
        ("PUT", _OP_SETTING, {"enabled": "true", **_IN_GROUP}),
        ("PUT", _OP_SETTING, {"enabled": "", **_IN_GROUP}),
        ("PUT", _OP_SETTING, {"enabled": "on"}),
        ("PUT", _OP_SETTING, {"enabled": "on", **_IN_GROUP, **_IN_NO_GROUP}),
        ("PUT", _LOOSE_SETTING, {"enabled": "on", "row": "group"}),
        ("PATCH", _SWITCH, {"is_enabled": "on"}),
        ("PATCH", _SWITCH, {"is_enabled": ""}),
    ],
)
def test_a_switch_with_another_value_is_refused(
    monkeypatch: pytest.MonkeyPatch, method: str, url: str, data: dict[str, str]
) -> None:
    _install_import()
    person = _person(monkeypatch, platform_admin=True)
    try:
        refused = _send(person, method, url, data)
    finally:
        person.stop()

    assert refused.status_code == 422
    assert _settings(_TENANT_A) == {}
    assert not _enabled(None)
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


# ---------------------------------------------------------------------------
# A tenant's own setting for an operation in no group
# ---------------------------------------------------------------------------


def test_a_tenant_admin_sets_and_clears_the_tenant_setting_of_an_operation_in_no_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        listed = person.get(f"{_REVIEW}/ungrouped").text
        url = _hx(listed, "put", _LOOSE_SETTING)
        on = _send(person, "PUT", url, {"enabled": "on", "row": "ungrouped"})
        on_settings = _settings(_TENANT_A)
        off = _send(person, "PUT", url, {"enabled": "off", "row": "ungrouped"})
        off_settings = _settings(_TENANT_A)
        back = _send(person, "PUT", url, {"enabled": "default", "row": "ungrouped"})
    finally:
        person.stop()

    # A tenant Admin may not switch the install-wide row, but sets the tenant's own choice.
    assert 'data-control="ungrouped_is_enabled"' not in listed
    assert listed.count('data-control="tenant_setting"') == 3
    assert 'hx-params="enabled,row"' in listed
    for response, state in ((on, "on"), (off, "off"), (back, "default")):
        assert response.status_code == 200, response.text
        assert f'data-op-tenant-setting="{state}"' in response.text
        assert 'data-ungrouped-op-switch="off"' in response.text
    assert on_settings == {_NO_GROUP_OP: True}
    assert off_settings == {_NO_GROUP_OP: False}
    assert _settings(_TENANT_A) == {}
    assert _settings(_TENANT_B) == {}
    assert not _enabled(None)
    audit = _audit(OP_TENANT_OPERATION_SETTING)
    assert [row["tenant_enabled"] for row in audit] == [True, False, None]
    assert {row["op_id"] for row in audit} == {_NO_GROUP_OP}


# ---------------------------------------------------------------------------
# One operation in no group: the install switch
# ---------------------------------------------------------------------------


def test_admin_switches_an_operation_in_no_group_on_and_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        listed = person.get(f"{_REVIEW}/ungrouped").text
        url = _hx(listed, "patch", _SWITCH)
        on = _send(person, "PATCH", url, {"is_enabled": "true"})
        on_state = _enabled(_TENANT_A)
        off = _send(person, "PATCH", url, {"is_enabled": "false"})
    finally:
        person.stop()

    assert 'hx-params="is_enabled"' in listed
    assert 'hx-target="closest [data-bulk-confirm-section]"' in listed
    assert f'hx-confirm="Enable {_NO_GROUP_OP} for dispatch?' in listed
    assert on.status_code == 200, on.text
    assert 'data-ungrouped-op-switch="on"' in on.text
    assert on_state
    assert off.status_code == 200, off.text
    assert 'data-ungrouped-op-switch="off"' in off.text
    assert not _enabled(_TENANT_A)
    audit = [row for row in _audit(OP_EDIT_OP) if row.get("op_id") == _NO_GROUP_OP]
    assert [row["is_enabled_set_to"] for row in audit] == [True, False]


def test_the_switch_in_no_group_shows_the_warnings_of_the_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A, connector=_DATED)
    base = f"/ui/connectors/registry/{_DATED_ID}"
    person = _person(monkeypatch)
    try:
        on = _send(
            person, "PATCH", f"{base}/review/ungrouped/{_NO_GROUP_OP}", {"is_enabled": "true"}
        )
        grouped = _send(person, "PATCH", f"{base}/operations/{_OP_ID}", {"is_enabled": "true"})
    finally:
        person.stop()

    assert on.status_code == 200, on.text
    assert grouped.status_code == 200, grouped.text
    warnings = re.findall(r'data-op-warning="([a-z_]+)"', grouped.text)
    assert warnings, grouped.text
    assert re.findall(r'data-op-warning="([a-z_]+)"', on.text) == warnings
    assert 'data-ungrouped-op-switch="on"' in on.text


def test_an_install_import_in_no_group_needs_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    admin = _person(monkeypatch)
    try:
        refused = _send(admin, "PATCH", _SWITCH, {"is_enabled": "true"})
    finally:
        admin.stop()
    platform = _person(monkeypatch, platform_admin=True)
    try:
        listed = platform.get(f"{_REVIEW}/ungrouped").text
        stored = _send(platform, "PATCH", _hx(listed, "patch", _SWITCH), {"is_enabled": "true"})
    finally:
        platform.stop()

    assert refused.status_code == 403
    assert stored.status_code == 200, stored.text
    assert 'data-ungrouped-op-switch="on"' in stored.text
    assert _enabled(None)
    assert len(_audit(OP_EDIT_OP)) == 1


def test_a_switch_answers_with_the_table_and_a_line_that_is_not_ticked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        table = person.get(f"{_REVIEW}/waiting-groups").text
        old = _check(table)
        switched = _send(person, "PATCH", _SWITCH, {"is_enabled": "true"})
        new = _check(switched.text)
        confirmed = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": new})
    finally:
        person.stop()

    assert switched.status_code == 200, switched.text
    assert "data-bulk-confirm-section" in switched.text
    line = switched.text[switched.text.index("data-waiting-ungrouped") :]
    # The list is open and in the page, so it does not load again.
    assert re.search(r"<details\s+data-ungrouped-details\s+open\s*>", line), line
    assert f'data-ungrouped-op="{_NO_GROUP_OP}"' in line
    assert 'data-ungrouped-op-switch="on"' in line
    assert re.findall(r'<td class="text-right">(\d+)</td>', line)[:2] == ["1", "1"]
    box = re.search(r'<input type="checkbox"[^>]*name="ungrouped"[^>]*>', switched.text)
    assert box is not None and "checked" not in box.group(0)
    assert "hx-swap-oob" not in switched.text
    assert new != old
    assert confirmed.status_code == 200, confirmed.text
    assert "data-bulk-confirmed-ungrouped" in confirmed.text


def test_an_import_between_the_list_and_a_switch_gives_the_new_list_and_no_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        old = _check(person.get(f"{_REVIEW}/waiting-groups").text)
        listed = person.get(f"{_REVIEW}/ungrouped").text
        _import(_TENANT_A, spec=_MORE_SPEC, more={_MORE_OP: "none"}, again=True)
        switched = _send(person, "PATCH", _hx(listed, "patch", _SWITCH), {"is_enabled": "true"})
        refused = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": old})
        nothing_stored = _audit(OP_CONFIRM_UNGROUPED_ATTRIBUTES)
        confirmed = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": _check(switched.text)})
    finally:
        person.stop()

    assert f'data-ungrouped-op="{_MORE_OP}"' not in listed
    assert switched.status_code == 200, switched.text
    # The answer shows both operations the new check value covers, and no tick.
    assert f'data-ungrouped-op="{_NO_GROUP_OP}"' in switched.text
    assert f'data-ungrouped-op="{_MORE_OP}"' in switched.text
    box = re.search(r'<input type="checkbox"[^>]*name="ungrouped"[^>]*>', switched.text)
    assert box is not None and "checked" not in box.group(0)
    assert 'data-ops="2"' in box.group(0)
    assert "changed since this page was built" in refused.text
    assert nothing_stored == []
    assert confirmed.status_code == 200, confirmed.text
    assert [row["operations_confirmed"] for row in _audit(OP_CONFIRM_UNGROUPED_ATTRIBUTES)] == [2]


def test_a_confirm_from_an_old_page_is_refused_after_a_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        old = _check(person.get(f"{_REVIEW}/waiting-groups").text)
        switched = _send(person, "PATCH", _SWITCH, {"is_enabled": "true"})
        refused = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": old})
        table = person.get(f"{_REVIEW}/waiting-groups").text
    finally:
        person.stop()

    assert switched.status_code == 200, switched.text
    assert "Not confirmed" in refused.text
    assert "changed since this page was built" in refused.text
    assert "data-waiting-ungrouped" in table


def test_after_every_operation_in_no_group_is_confirmed_the_list_still_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        table = person.get(f"{_REVIEW}/waiting-groups").text
        confirmed = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": _check(table)})
        listed = person.get(_hx(confirmed.text, "get", f"{_REVIEW}/ungrouped")).text
        on = _send(person, "PATCH", _hx(listed, "patch", _SWITCH), {"is_enabled": "true"})
        off = _send(person, "PATCH", _hx(on.text, "patch", _SWITCH), {"is_enabled": "false"})
    finally:
        person.stop()

    assert confirmed.status_code == 200, confirmed.text
    assert "data-waiting-ungrouped" not in confirmed.text
    assert "Operations in no group (1)" in confirmed.text
    assert f'data-ungrouped-op="{_NO_GROUP_OP}"' in listed
    assert 'data-ungrouped-op-switch="on"' in on.text
    assert 'data-ungrouped-op-switch="off"' in off.text
    # No operation waits, so the answer has the link with the list open, and no line.
    assert "data-waiting-ungrouped" not in off.text
    assert "Operations in no group (1)" in off.text
    assert not _enabled(_TENANT_A)


def test_a_switch_of_an_operation_an_import_moved_into_a_group_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        url = _hx(person.get(f"{_REVIEW}/ungrouped").text, "patch", _SWITCH)
        _import(_TENANT_A, loose_in_group=True)
        refused = _send(person, "PATCH", url, {"is_enabled": "true"})
    finally:
        person.stop()

    assert refused.status_code == 200, refused.text
    assert refused.headers["HX-Retarget"] == "next [data-ungrouped-op-result]"
    assert "Not switched" in refused.text
    assert "is in a group now" in refused.text
    assert not _enabled(_TENANT_A)
    assert _audit(OP_EDIT_OP) == []


def test_a_tenant_switch_of_an_operation_an_import_moved_into_a_group_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        url = _hx(person.get(f"{_REVIEW}/ungrouped").text, "put", _LOOSE_SETTING)
        _import(None, loose_in_group=True)
        refused = _send(person, "PUT", url, {"enabled": "on", **_IN_NO_GROUP})
    finally:
        person.stop()

    assert refused.status_code == 200, refused.text
    assert refused.headers["HX-Retarget"] == "next [data-ungrouped-op-result]"
    assert "Not switched" in refused.text
    assert "is in a group now" in refused.text
    assert "Nothing was stored." in refused.text
    assert _settings(_TENANT_A) == {}
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


def test_a_tenant_switch_that_names_another_group_than_the_row_has_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        refused = [
            _send(person, "PUT", _LOOSE_SETTING, {"enabled": "on", **_IN_GROUP}),
            _send(person, "PUT", _OP_SETTING, {"enabled": "on", "group": "other"}),
            _send(person, "PUT", _OP_SETTING, {"enabled": "on", **_IN_NO_GROUP}),
        ]
    finally:
        person.stop()

    assert [response.status_code for response in refused] == [400, 400, 200]
    assert "is not in the group &#39;resources&#39; now" in refused[0].text
    assert "is not in the group &#39;other&#39; now" in refused[1].text
    assert "is in a group now" in refused[2].text
    assert _settings(_TENANT_A) == {}
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


def _package_is_gone(op_id: str) -> None:
    """The connector package that owns the imported operation is not installed here."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(EndpointDescriptor)
                .where(EndpointDescriptor.op_id == op_id)
                .values(owner_package="meho-connector-that-is-gone")
            )

    asyncio.run(_do())


def test_a_switch_of_an_operation_the_list_leaves_out_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    _package_is_gone(_NO_GROUP_OP)
    person = _person(monkeypatch, platform_admin=True)
    try:
        listed = person.get(f"{_REVIEW}/ungrouped").text
        switch = _send(person, "PATCH", _SWITCH, {"is_enabled": "true"})
        setting = _send(person, "PUT", _LOOSE_SETTING, {"enabled": "on", **_IN_NO_GROUP})
    finally:
        person.stop()

    assert f'data-ungrouped-op="{_NO_GROUP_OP}"' not in listed
    for refused in (switch, setting):
        assert refused.status_code == 200, refused.text
        assert refused.headers["HX-Retarget"] == "next [data-ungrouped-op-result]"
        assert "Not switched" in refused.text
        assert "is not in the list of operations in no group" in refused.text
        assert "Nothing was stored." in refused.text
    assert not _enabled(None)
    assert _settings(_TENANT_A) == {}
    assert _audit(OP_EDIT_OP) == []
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


# ---------------------------------------------------------------------------
# The picked copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "verb", "path", "data"),
    [
        ("/groups/resources", "put", _OP_SETTING, {"enabled": "on", **_IN_GROUP}),
        ("/groups/resources", "put", _GROUP_SETTING, {"enabled": "on"}),
        ("/ungrouped", "put", _LOOSE_SETTING, {"enabled": "on", **_IN_NO_GROUP}),
        ("/ungrouped", "patch", _SWITCH, {"is_enabled": "true"}),
    ],
)
def test_a_switch_that_names_no_copy_is_refused_after_a_second_copy_comes(
    monkeypatch: pytest.MonkeyPatch, page: str, verb: str, path: str, data: dict[str, str]
) -> None:
    _install_import()
    person = _person(monkeypatch, platform_admin=True)
    try:
        url = _hx(person.get(f"{_REVIEW}{page}").text, verb, path)
        _import(_TENANT_A)
        refused = _send(person, verb.upper(), url, data)
    finally:
        person.stop()

    assert "?prefer=" not in url
    assert refused.status_code == 409, refused.text
    assert "data-pick-copy-refused" in refused.text
    assert refused.headers["Meho-Review-Pick-Copy"] == "1"
    assert _settings(_TENANT_A) == {}
    assert not _enabled(None)
    assert not _enabled(_TENANT_A)
    assert _audit(OP_TENANT_OPERATION_SETTING) == []
    assert _audit(OP_EDIT_OP) == []


@pytest.mark.parametrize(("prefer", "tenant_id"), [("tenant", _TENANT_A), ("builtin", None)])
def test_the_switch_in_no_group_changes_only_the_picked_copy(
    monkeypatch: pytest.MonkeyPatch, prefer: str, tenant_id: uuid.UUID | None
) -> None:
    _install_import()
    _import(_TENANT_A)
    person = _person(monkeypatch, platform_admin=True)
    try:
        listed = person.get(f"{_REVIEW}/ungrouped?prefer={prefer}").text
        url = _hx(listed, "patch", _SWITCH)
        on = _send(person, "PATCH", url, {"is_enabled": "true"})
    finally:
        person.stop()

    other = None if tenant_id is not None else _TENANT_A
    assert url.endswith(f"?prefer={prefer}")
    assert on.status_code == 200, on.text
    assert 'data-ungrouped-op-switch="on"' in on.text
    assert f"?prefer={prefer}" in _hx(on.text, "patch", _SWITCH)
    assert _enabled(tenant_id)
    assert not _enabled(other)


def test_a_picked_install_copy_shows_no_tenant_switch_while_the_tenant_has_its_own_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        body = person.get(f"{_REVIEW}/groups/resources?prefer=builtin").text
        listed = person.get(f"{_REVIEW}/ungrouped?prefer=builtin").text
        refused = [
            _send(person, "PUT", f"{_OP_SETTING}?prefer=builtin", {"enabled": "on", **_IN_GROUP}),
            _send(person, "PUT", f"{_GROUP_SETTING}?prefer=builtin", {"enabled": "on"}),
            _send(
                person, "PUT", f"{_LOOSE_SETTING}?prefer=builtin", {"enabled": "on", **_IN_NO_GROUP}
            ),
        ]
    finally:
        person.stop()

    # The tenant's own copy is the one MEHO calls, so a tenant setting would have no effect.
    assert f'data-op-id="{_OP_ID}"' in body
    assert f'data-ungrouped-op="{_NO_GROUP_OP}"' in listed
    for page in (body, listed):
        assert "data-op-tenant-controls" not in page
        assert "data-group-tenant-controls" not in page
        assert "/review/tenant-setting/" not in page
    assert [response.status_code for response in refused] == [400, 200, 200]
    for response in refused:
        assert "its own copy" in response.text
    assert _settings(_TENANT_A) == {}
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


def test_the_tenant_switches_of_a_picked_install_copy_name_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    person = _person(monkeypatch)
    try:
        body = person.get(f"{_REVIEW}/groups/resources?prefer=builtin").text
        listed = person.get(f"{_REVIEW}/ungrouped?prefer=builtin").text
        urls = [
            _hx(body, "put", _OP_SETTING),
            _hx(body, "put", _GROUP_SETTING),
            _hx(listed, "put", _LOOSE_SETTING),
        ]
        row = _send(person, "PUT", urls[0], {"enabled": "on", **_IN_GROUP})
    finally:
        person.stop()

    assert all(url.endswith("?prefer=builtin") for url in urls)
    assert row.status_code == 200, row.text
    assert _hx(row.text, "put", _OP_SETTING).endswith("?prefer=builtin")
    assert _settings(_TENANT_A) == {_OP_ID: True}


# ---------------------------------------------------------------------------
# The op id in an address
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("prefer", "tenant_id"), [("tenant", _TENANT_A), ("builtin", None)])
def test_a_switch_of_an_op_id_with_a_question_mark_reaches_that_operation_and_copy(
    monkeypatch: pytest.MonkeyPatch, prefer: str, tenant_id: uuid.UUID | None
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    for copy in (None, _TENANT_A):
        _import(copy, spec=_QUERY_SPEC, more=_QUERY_ASSIGN)
    person = _person(monkeypatch, platform_admin=True)
    try:
        listed = person.get(f"{_REVIEW}/ungrouped?prefer={prefer}").text
        url = _hx(listed, "patch", f"{_REVIEW}/ungrouped/{_in_path(_QUERY_LOOSE)}")
        on = _send(person, "PATCH", url, {"is_enabled": "true"})
    finally:
        person.stop()

    other = None if tenant_id is not None else _TENANT_A
    assert url.endswith(f"/loose/list%3Faction%3Dstart?prefer={prefer}")
    assert on.status_code == 200, on.text
    assert _enabled(tenant_id, _QUERY_LOOSE)
    assert not _enabled(tenant_id, _NO_GROUP_OP)
    assert not _enabled(other, _QUERY_LOOSE)
    assert not _enabled(other, _NO_GROUP_OP)
    assert [row["op_id"] for row in _audit(OP_EDIT_OP)] == [_QUERY_LOOSE]


def test_a_tenant_switch_of_an_op_id_with_a_question_mark_reaches_that_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(None, spec=_QUERY_SPEC, more=_QUERY_ASSIGN)
    person = _person(monkeypatch)
    setting = f"{_REVIEW}/tenant-setting/operations"
    try:
        body = person.get(f"{_REVIEW}/groups/resources?prefer=builtin").text
        listed = person.get(f"{_REVIEW}/ungrouped?prefer=builtin").text
        grouped_url = _hx(body, "put", f"{setting}/{_in_path(_QUERY_GROUPED)}")
        loose_url = _hx(listed, "put", f"{setting}/{_in_path(_QUERY_LOOSE)}")
        grouped = _send(person, "PUT", grouped_url, {"enabled": "on", **_IN_GROUP})
        after_grouped = _settings(_TENANT_A)
        loose = _send(person, "PUT", loose_url, {"enabled": "off", **_IN_NO_GROUP})
    finally:
        person.stop()

    assert grouped_url.endswith("/resource%3Faction%3Dstart?prefer=builtin")
    assert loose_url.endswith("/loose/list%3Faction%3Dstart?prefer=builtin")
    assert grouped.status_code == 200, grouped.text
    assert f'data-op-id="{_QUERY_GROUPED}"' in grouped.text
    assert after_grouped == {_QUERY_GROUPED: True}
    assert loose.status_code == 200, loose.text
    assert _settings(_TENANT_A) == {_QUERY_GROUPED: True, _QUERY_LOOSE: False}
    assert [row["op_id"] for row in _audit(OP_TENANT_OPERATION_SETTING)] == [
        _QUERY_GROUPED,
        _QUERY_LOOSE,
    ]


# ---------------------------------------------------------------------------
# One connector identity
# ---------------------------------------------------------------------------


def test_the_tenant_switches_work_on_a_connector_whose_version_has_a_hyphen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import(_DATED)
    review = f"/ui/connectors/registry/{_DATED_ID}/review"
    person = _person(monkeypatch)
    try:
        body = person.get(f"{review}/groups/resources").text
        op = _send(
            person,
            "PUT",
            _hx(body, "put", f"{review}/tenant-setting/operations/"),
            {"enabled": "on", **_IN_GROUP},
        )
        group = _send(
            person, "PUT", _hx(body, "put", f"{review}/tenant-setting/groups/"), {"enabled": "off"}
        )
        listed = person.get(f"{review}/ungrouped").text
        loose = _send(
            person,
            "PUT",
            _hx(listed, "put", f"{review}/tenant-setting/operations/"),
            {"enabled": "on", "row": "ungrouped"},
        )
    finally:
        person.stop()

    assert op.status_code == 200, op.text
    assert 'data-op-tenant-setting="on"' in op.text
    assert group.status_code == 200, group.text
    assert 'data-op-tenant-setting="off"' in group.text
    assert loose.status_code == 200, loose.text
    assert 'data-op-tenant-setting="on"' in loose.text
    assert _settings(_TENANT_A) == {_OP_ID: False, _NO_GROUP_OP: True}
    assert _versions() == {"2026-04"}
