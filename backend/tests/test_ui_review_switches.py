# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The switches of the review drawer next to the per-op edit.

* An Admin of the tenant switches one operation of an install-wide
  connector off and on for the tenant, and back to the install default;
  the same for a whole group, and for an operation in no group. Another
  tenant's setting stays as it was.
* A person switches one imported operation in no group on and off; the row
  shows the new state and the warnings of the edit. The number "Switched
  on" and the tick box of the line "Operations in no group" come back with
  the new check value, so a confirm of the line in the same drawer works,
  and a confirm from an old page is refused.
* After every operation in no group is confirmed, the drawer still opens
  their list, and a person switches one of them.
* Every switch works on the picked copy. A switch that names no copy of an
  id with two copies stores nothing and answers with the dialog "Pick a
  copy". A switch of an operation an import moved into a group is refused
  and stores nothing.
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

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, TenantOperationSetting
from meho_backplane.operations.ingest._internals import OP_EDIT_OP
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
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
_OP_SETTING = f"{_REVIEW}/tenant-setting/operations/{_OP_ID}"
_LOOSE_SETTING = f"{_REVIEW}/tenant-setting/operations/{_NO_GROUP_OP}"
_GROUP_SETTING = f"{_REVIEW}/tenant-setting/groups/resources"
_SWITCH = f"{_REVIEW}/ungrouped/{_NO_GROUP_OP}"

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
) -> None:
    """Import the API file as the tenant's copy, or as the install-wide copy for ``None``.

    The grouping puts ``_OP_ID`` into the group ``resources``, and
    ``_NO_GROUP_OP`` into no group, or into the group with *loose_in_group*:
    a new import of a copy that has the group.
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
    embedding.encode.return_value = [[0.25] * 384, [0.25] * 384]
    embedding.dimension = 384
    assign = {_OP_ID: "resources", _NO_GROUP_OP: "resources" if loose_in_group else "none"}
    product, version, impl_id = connector

    async def _do() -> None:
        model = _GroupingModel(assign, regroup=loose_in_group)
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
                    content=_SPEC.replace(f'version: "{_VERSION}"', f'version: "{version}"'),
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
        set_b = client_b.put(_OP_SETTING, data={"enabled": "on"}, headers=_edit_headers(csrf_b))
    finally:
        mock_b.stop()
    assert set_b.status_code == 200, set_b.text
    person = _person(monkeypatch)
    try:
        on = _send(person, "PUT", _OP_SETTING, {"enabled": "on"})
        off = _send(person, "PUT", _OP_SETTING, {"enabled": "off"})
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
        _send(person, "PUT", _OP_SETTING, {"enabled": "on"})
        back = _send(person, "PUT", _OP_SETTING, {"enabled": "default"})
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
            _send(person, "PUT", _OP_SETTING, {"enabled": "on"}),
            _send(person, "PUT", _GROUP_SETTING, {"enabled": "on"}),
            _send(person, "PUT", _LOOSE_SETTING, {"enabled": "on", "row": "ungrouped"}),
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
        refused_op = _send(person, "PUT", _OP_SETTING, {"enabled": "off"})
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
        ("PUT", _OP_SETTING, {"enabled": "true"}),
        ("PUT", _OP_SETTING, {"enabled": ""}),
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

    assert 'hx-params="is_enabled,ungrouped"' in listed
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


def test_a_switch_refreshes_the_count_and_the_check_of_the_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        table = person.get(f"{_REVIEW}/waiting-groups").text
        old = _check(table)
        switched = _send(person, "PATCH", _SWITCH, {"is_enabled": "true", "ungrouped": old})
        new = _check(switched.text)
        confirmed = person.post(f"{_REVIEW}/confirm-groups", {"ungrouped": new})
    finally:
        person.stop()

    assert 'id="review-ungrouped-enabled-count"' in table
    assert switched.status_code == 200, switched.text
    count = re.search(
        r'<span id="review-ungrouped-enabled-count" hx-swap-oob="true">(\d+)</span>',
        switched.text,
    )
    assert count is not None and count.group(1) == "1", switched.text
    assert 'id="review-ungrouped-check" hx-swap-oob="true"' in switched.text
    assert " checked" in switched.text[switched.text.index('name="ungrouped"') :][:300]
    assert new != old
    assert confirmed.status_code == 200, confirmed.text
    assert "data-bulk-confirmed-ungrouped" in confirmed.text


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
    # Not ticked on the page, so the tick box comes back not ticked.
    assert " checked" not in switched.text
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
    assert "hx-swap-oob" not in off.text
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


# ---------------------------------------------------------------------------
# The picked copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "verb", "path", "data"),
    [
        ("/groups/resources", "put", _OP_SETTING, {"enabled": "on"}),
        ("/groups/resources", "put", _GROUP_SETTING, {"enabled": "on"}),
        ("/ungrouped", "put", _LOOSE_SETTING, {"enabled": "on", "row": "ungrouped"}),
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


def test_the_tenant_switches_of_a_picked_install_copy_name_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_import()
    _import(_TENANT_A)
    person = _person(monkeypatch)
    try:
        body = person.get(f"{_REVIEW}/groups/resources?prefer=builtin").text
        refused = _send(person, "PUT", _hx(body, "put", _OP_SETTING), {"enabled": "on"})
    finally:
        person.stop()

    assert _hx(body, "put", _GROUP_SETTING).endswith("?prefer=builtin")
    assert _hx(body, "put", _OP_SETTING).endswith("?prefer=builtin")
    # The tenant has its own copy, so a tenant setting would have no effect.
    assert refused.status_code == 400
    assert "its own copy" in refused.text
    assert _settings(_TENANT_A) == {}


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
            {"enabled": "on"},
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
