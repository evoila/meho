# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The switches of the review drawer next to the per-op edit (#7931).

* An Admin of the tenant switches one operation of an install-wide
  connector off and on for the tenant, and back to the install default.
  Another tenant's setting stays as it was.
* The same for a whole group.
* A person switches one imported operation in no group on and off; the row
  shows the new state after each click.
* A person who may not write sees no switch, and a hand-made request from
  that person is refused and stores nothing.
* Each write leaves the audit row of the write it calls.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, TenantOperationSetting
from meho_backplane.operations.ingest._internals import OP_EDIT_OP
from meho_backplane.operations.tenant_operation_settings import (
    OP_TENANT_OPERATION_SETTING,
    list_operation_settings,
)
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _IMPL_ID,
    _OP_ADMIN,
    _OP_ID,
    _OP_OPERATOR,
    _PRODUCT,
    _TENANT_A,
    _VERSION,
    _bff_env,
    _client_with_role,
    _edit_headers,
    _seed_connector,
    _seed_tenant,
)
from tests.test_ui_review_ungrouped_confirm import _NO_GROUP, _seed_with_no_group_ops

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_OTHER_OP_ID = "GET:/api/v1/other"
_LOOSE_GET, _LOOSE_POST = _NO_GROUP
_BASE = f"/ui/connectors/registry/{_CONNECTOR_ID}"


def _seed_install_connector() -> None:
    """Tenant A and B, and an install-wide connector whose two ops are on by default.

    Tenant B has its own setting "on" for the first op.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_connector(tenant_id=None, op_ids=(_OP_ID, _OTHER_OP_ID), enabled=True)

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                TenantOperationSetting(
                    tenant_id=_TENANT_B,
                    product=_PRODUCT,
                    version=_VERSION,
                    impl_id=_IMPL_ID,
                    op_id=_OP_ID,
                    enabled=True,
                    set_by_sub="someone-of-b",
                    set_at=datetime.now(UTC),
                )
            )

    asyncio.run(_do())


def _settings(tenant_id: uuid.UUID) -> dict[str, bool | None]:
    """The tenant setting read: ``{op_id: tenant_enabled}`` for each op with a setting."""
    read = asyncio.run(list_operation_settings(tenant_id=tenant_id, connector_id=_CONNECTOR_ID))
    return {item.op_id: item.tenant_enabled for item in read.items}


def _audit(op_id: str) -> list[dict[str, Any]]:
    """The payloads of the audit rows of *op_id*, oldest first."""

    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog).where(AuditLog.path == op_id).order_by(AuditLog.occurred_at)
            )
            return [dict(row.payload or {}) for row in rows.scalars()]

    return asyncio.run(_do())


def _is_enabled(op_id: str) -> bool:
    async def _do() -> bool:
        async with get_sessionmaker()() as session:
            row = (
                await session.execute(
                    select(EndpointDescriptor.is_enabled).where(EndpointDescriptor.op_id == op_id)
                )
            ).scalar_one()
            return bool(row)

    return asyncio.run(_do())


def _session(
    role: TenantRole = TenantRole.TENANT_ADMIN, *, platform_admin: bool | None = None
) -> tuple[Any, Any, str]:
    sub = _OP_ADMIN if role is TenantRole.TENANT_ADMIN else _OP_OPERATOR
    return _client_with_role(
        tenant_id=_TENANT_A, operator_sub=sub, role=role, platform_admin=platform_admin
    )


def _send(
    method: str,
    path: str,
    data: dict[str, str],
    *,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    platform_admin: bool | None = None,
) -> Any:
    client, mock, csrf = _session(role, platform_admin=platform_admin)
    try:
        return client.request(method, f"{_BASE}{path}", data=data, headers=_edit_headers(csrf))
    finally:
        mock.stop()


def _get(path: str, *, role: TenantRole = TenantRole.TENANT_ADMIN) -> Any:
    client, mock, _csrf = _session(role)
    try:
        return client.get(f"{_BASE}{path}", headers={"HX-Request": "true"})
    finally:
        mock.stop()


# ---------------------------------------------------------------------------
# A tenant's own setting for one operation
# ---------------------------------------------------------------------------


def test_admin_switches_an_operation_off_and_on_for_the_tenant() -> None:
    _seed_install_connector()

    off = _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "off"})
    assert off.status_code == 200, off.text
    assert f'data-op-id="{_OP_ID}"' in off.text
    assert 'data-op-tenant-setting="off"' in off.text
    assert "This tenant: off." in off.text
    assert _settings(_TENANT_A) == {_OP_ID: False}

    on = _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "on"})
    assert on.status_code == 200, on.text
    assert 'data-op-tenant-setting="on"' in on.text
    assert _settings(_TENANT_A) == {_OP_ID: True}

    assert _settings(_TENANT_B) == {_OP_ID: True}
    audit = _audit(OP_TENANT_OPERATION_SETTING)
    assert [row["tenant_enabled"] for row in audit] == [False, True]
    assert {row["op_id"] for row in audit} == {_OP_ID}
    assert {row["target_tenant_id"] for row in audit} == {str(_TENANT_A)}


def test_use_the_install_default_removes_the_tenant_setting() -> None:
    _seed_install_connector()
    _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "off"})

    back = _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "default"})

    assert back.status_code == 200, back.text
    assert 'data-op-tenant-setting="default"' in back.text
    assert "Install default: on." in back.text
    assert "This tenant: uses the install default." in back.text
    assert _settings(_TENANT_A) == {}
    assert _settings(_TENANT_B) == {_OP_ID: True}
    assert [row["tenant_enabled"] for row in _audit(OP_TENANT_OPERATION_SETTING)] == [False, None]


def test_the_row_shows_three_switches_and_asks_before_it_turns_on() -> None:
    _seed_install_connector()
    _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "off"})

    body = _get("/review/groups/resources").text

    assert "data-op-tenant-controls" in body
    assert body.count('data-control="tenant_setting"') == 6
    start = body.index(f'data-op-id="{_OP_ID}"')
    end = body.find("<li", start)
    row = body[start:] if end == -1 else body[start:end]
    # The "on" and "default" forms of an op that is off for the tenant ask first.
    assert row.count(f'hx-confirm="Enable {_OP_ID} for dispatch in this tenant?') == 2
    off_button = row[row.index('data-value="off"') :][:120]
    assert "disabled" in off_button


def test_an_operator_sees_no_switch_and_a_hand_made_request_stores_nothing() -> None:
    _seed_install_connector()

    body = _get("/review/groups/resources", role=TenantRole.OPERATOR)
    refused = _send(
        "PUT",
        f"/review/tenant-setting/operations/{_OP_ID}",
        {"enabled": "off"},
        role=TenantRole.OPERATOR,
    )
    refused_group = _send(
        "PUT",
        "/review/tenant-setting/groups/resources",
        {"enabled": "off"},
        role=TenantRole.OPERATOR,
    )

    assert body.status_code == 200, body.text
    assert "data-op-tenant-controls" not in body.text
    assert "data-group-tenant-controls" not in body.text
    assert refused.status_code == 403
    assert refused_group.status_code == 403
    assert _settings(_TENANT_A) == {}
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


def test_a_tenant_import_has_no_tenant_switch_and_a_hand_made_one_stores_nothing() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A, enabled=True)

    body = _get("/review/groups/resources")
    refused = _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": "off"})

    assert "data-op-tenant-controls" not in body.text
    assert "data-group-tenant-controls" not in body.text
    assert refused.status_code == 400
    assert "Edit rejected" in refused.text
    assert "its own copy" in refused.text
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


@pytest.mark.parametrize("value", ["", "true", "maybe"])
def test_a_tenant_setting_with_another_value_is_refused(value: str) -> None:
    _seed_install_connector()

    refused = _send("PUT", f"/review/tenant-setting/operations/{_OP_ID}", {"enabled": value})

    assert refused.status_code == 422
    assert _settings(_TENANT_A) == {}


# ---------------------------------------------------------------------------
# A tenant's own setting for a group
# ---------------------------------------------------------------------------


def test_admin_switches_a_group_off_on_and_back_to_the_default() -> None:
    _seed_install_connector()
    both = {_OP_ID, _OTHER_OP_ID}
    path = "/review/tenant-setting/groups/resources"

    off = _send("PUT", path, {"enabled": "off"})
    assert off.status_code == 200, off.text
    assert off.text.count('data-op-tenant-setting="off"') == 2
    assert 'data-group-tenant-controls="resources"' in off.text
    assert _settings(_TENANT_A) == dict.fromkeys(both, False)

    on = _send("PUT", path, {"enabled": "on"})
    assert on.status_code == 200, on.text
    assert on.text.count('data-op-tenant-setting="on"') == 2
    assert _settings(_TENANT_A) == dict.fromkeys(both, True)

    back = _send("PUT", path, {"enabled": "default"})
    assert back.status_code == 200, back.text
    assert back.text.count('data-op-tenant-setting="default"') == 2
    assert _settings(_TENANT_A) == {}

    assert _settings(_TENANT_B) == {_OP_ID: True}
    audit = _audit(OP_TENANT_OPERATION_SETTING)
    assert [row["tenant_enabled"] for row in audit] == [False, True, None]
    assert {row["group_key"] for row in audit} == {"resources"}
    assert {row["ops_changed_count"] for row in audit} == {2}


def test_the_group_switches_ask_before_they_can_turn_operations_on() -> None:
    _seed_install_connector()

    body = _get("/review/groups/resources").text

    controls = body[body.index("data-group-tenant-controls") :]
    controls = controls[: controls.index("data-group-tenant-setting-result")]
    assert controls.count('data-control="group_tenant_setting"') == 3
    assert controls.count("hx-confirm=") == 2


def test_a_group_switch_on_a_tenant_import_shows_a_panel_and_stores_nothing() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A, enabled=True)

    refused = _send("PUT", "/review/tenant-setting/groups/resources", {"enabled": "off"})

    assert refused.status_code == 200
    assert refused.headers["HX-Retarget"] == "next [data-group-tenant-setting-result]"
    assert "Not switched" in refused.text
    assert _audit(OP_TENANT_OPERATION_SETTING) == []


# ---------------------------------------------------------------------------
# One operation in no group
# ---------------------------------------------------------------------------


def test_admin_switches_an_operation_in_no_group_off_and_on() -> None:
    _seed_with_no_group_ops()
    assert _is_enabled(_LOOSE_GET)

    off = _send("PATCH", f"/review/ungrouped/{_LOOSE_GET}", {"is_enabled": "false"})
    assert off.status_code == 200, off.text
    assert 'data-ungrouped-op-switch="off"' in off.text
    assert "Switched off" in off.text
    assert not _is_enabled(_LOOSE_GET)

    on = _send("PATCH", f"/review/ungrouped/{_LOOSE_GET}", {"is_enabled": "true"})
    assert on.status_code == 200, on.text
    assert 'data-ungrouped-op-switch="on"' in on.text
    assert "Switched on" in on.text
    assert _is_enabled(_LOOSE_GET)

    audit = [row for row in _audit(OP_EDIT_OP) if row.get("op_id") == _LOOSE_GET]
    assert len(audit) == 2


def test_the_list_in_no_group_shows_a_switch_that_asks_before_it_turns_on() -> None:
    _seed_with_no_group_ops()

    body = _get("/review/ungrouped").text

    assert body.count('data-control="ungrouped_is_enabled"') == 2
    post_row = body[body.index(f'data-ungrouped-op="{_LOOSE_POST}"') :]
    assert f'hx-patch="{_BASE}/review/ungrouped/{_LOOSE_POST}"' in post_row
    assert "hx-confirm=" in post_row
    get_row = body[: body.index(f'data-ungrouped-op="{_LOOSE_POST}"')]
    assert "hx-confirm=" not in get_row
    assert 'hx-params="is_enabled"' in body


def test_an_operator_sees_no_switch_in_no_group_and_a_hand_made_one_stores_nothing() -> None:
    _seed_with_no_group_ops()

    body = _get("/review/ungrouped", role=TenantRole.OPERATOR)
    refused = _send(
        "PATCH",
        f"/review/ungrouped/{_LOOSE_POST}",
        {"is_enabled": "true"},
        role=TenantRole.OPERATOR,
    )

    assert body.status_code == 200, body.text
    assert "Switched off" in body.text
    assert 'data-control="ungrouped_is_enabled"' not in body.text
    assert refused.status_code == 403
    assert not _is_enabled(_LOOSE_POST)
    assert _audit(OP_EDIT_OP) == []


def test_an_install_import_in_no_group_needs_a_platform_admin() -> None:
    _seed_with_no_group_ops(tenant_id=None)
    _seed_tenant(_TENANT_A, "tenant-a")

    body = _get("/review/ungrouped")
    refused = _send("PATCH", f"/review/ungrouped/{_LOOSE_POST}", {"is_enabled": "true"})

    assert body.status_code == 200, body.text
    assert 'data-control="ungrouped_is_enabled"' not in body.text
    assert refused.status_code == 403
    assert not _is_enabled(_LOOSE_POST)
    assert _audit(OP_EDIT_OP) == []

    stored = _send(
        "PATCH",
        f"/review/ungrouped/{_LOOSE_POST}",
        {"is_enabled": "true"},
        platform_admin=True,
    )
    assert stored.status_code == 200, stored.text
    assert 'data-ungrouped-op-switch="on"' in stored.text
    assert _is_enabled(_LOOSE_POST)


@pytest.mark.parametrize("value", ["", "on", "yes"])
def test_a_switch_in_no_group_with_another_value_is_refused(value: str) -> None:
    _seed_with_no_group_ops()

    refused = _send("PATCH", f"/review/ungrouped/{_LOOSE_POST}", {"is_enabled": value})

    assert refused.status_code == 422
    assert not _is_enabled(_LOOSE_POST)
