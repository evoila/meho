# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only a person in the web console switches an operation, a group or a connector on.

Each path that can switch something on is run through the real app: the
REST routes (``PATCH .../operations/{op}``, ``POST .../enable``, ``PUT
.../tenant-settings/operations/{op}`` and ``.../groups/{group}``) and the
MCP tools ``meho_connector_edit_op`` and ``meho_connector_enable`` through
``POST /mcp``. For each one:

* a person's token used by a tool, a service login, an agent login and a
  runner are refused (``switch_on_needs_person`` with one text), and the
  rows read afterwards show that nothing changed: no operation, no group,
  no tenant setting, no audit row of the write, no approval request;
* a person in the web console switches on at once;
* switching off works for a person's token and a service login;
* a call that also sets other fields is refused as a whole, also with
  ``CUSTOM_POLICY`` on (no approval request);
* a call that turns nothing on is not changed;
* each write itself, called with ``may_switch_on=False``, leaves the
  operation off and stores nothing.

The DB is the autouse per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.op_edit import register_policy_op_edit_operations
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.switch_on_rule import SwitchOnNeedsPersonError
from meho_backplane.operations.tenant_operation_settings import (
    set_group_setting,
    set_operation_setting,
)

from . import _switch_on_rule_helpers as s
from ._install_limits_helpers import (
    client_fixture,
    embedding_fixture,
    switch_on_fixture,
)
from ._switch_on_rule_helpers import as_caller_fixture
from ._targets_helpers import _empty_connector_registry, _isolated_jwks_cache, _settings_env

#: The shared fixtures this module uses; pytest finds them by these names.
__all__ = [
    "_empty_connector_registry",
    "_isolated_jwks_cache",
    "_settings_env",
    "as_caller_fixture",
    "client_fixture",
    "embedding_fixture",
    "switch_on_fixture",
]

_TEXT = "Switch it on in the web console, or ask an Admin to do it there."
_TENANT = str(s.TENANT)
_OP = f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.list"
_TENANT_OP = f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/operations/swbi.vm.list"
_TENANT_GROUP = f"/api/v1/connectors/{s.BUILTIN}/tenant-settings/groups/vm"


def _rest(client: TestClient, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.request(method, path, json=body)


#: Each path that switches on: (``rest`` or ``mcp``, how to call it with *value*).
_PATHS: dict[str, Callable[[TestClient, bool | None], Any]] = {
    "rest-edit-op": lambda c, v: _rest(c, "PATCH", _OP, {"is_enabled": v}),
    "rest-enable": lambda c, v: _rest(
        c, "POST", f"/api/v1/connectors/{s.IMPORT}/{'enable' if v else 'disable'}"
    ),
    "rest-tenant-op": lambda c, v: _rest(c, "PUT", _TENANT_OP, {"enabled": v}),
    "rest-tenant-group": lambda c, v: _rest(c, "PUT", _TENANT_GROUP, {"enabled": v}),
    "mcp-edit-op": lambda c, v: s.mcp(
        c,
        "meho_connector_edit_op",
        {"connector_id": s.IMPORT, "op_id": "swon.vm.list", "is_enabled": v, "tenant_id": _TENANT},
    ),
    "mcp-enable": lambda c, v: s.mcp(
        c,
        "meho_connector_enable" if v else "meho_connector_disable",
        {"connector_id": s.IMPORT, "tenant_id": _TENANT},
    ),
}


async def _state() -> dict[str, Any]:
    """Everything a switch-on could change."""
    return {
        "import": await s.enabled("swon", tenant=s.TENANT),
        "builtin": await s.enabled("swbi", tenant=None),
        "groups": await s.group_states("swon"),
        "tenant_settings": await s.tenant_settings(),
        "writes": len(await s.switch_writes()),
        "requests": len(await s.requests()),
    }


def _assert_refused(answer: Any, *, exact: bool) -> None:
    """*answer* is a refusal; with *exact*, the switch-on refusal with its code and text."""
    if isinstance(answer, dict):
        assert "error" in answer, answer
        if exact:
            error = answer["error"]
            assert error["data"]["error_code"] == "switch_on_needs_person", error
            assert _TEXT in error["message"]
        return
    assert answer.status_code == 403, answer.text
    if exact:
        detail = answer.json()["detail"]
        assert detail.startswith("switch_on_needs_person: Only a person in the web console")
        assert _TEXT in detail


def _assert_ok(answer: Any) -> None:
    if isinstance(answer, dict):
        assert "error" not in answer, answer
        return
    assert answer.status_code in (200, 204), answer.text


async def _enable_all() -> None:
    """Every operation on and the tenant's group enabled."""
    await s.set_enabled(True)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.product == "swon")
            .values(review_status="enabled")
        )


async def _description() -> str | None:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(EndpointDescriptor.custom_description).where(
                    EndpointDescriptor.op_id == "swon.vm.list",
                    EndpointDescriptor.tenant_id == s.TENANT,
                )
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# Refused on every path, for every caller that is not a person
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_PATHS))
@pytest.mark.parametrize("kind", s.REFUSED_KINDS)
async def test_a_caller_that_is_not_a_person_is_refused_and_nothing_changes(
    client: TestClient,
    embedding: AsyncMock,
    as_caller: Callable[[Operator], None],
    kind: str,
    path: str,
) -> None:
    await s.setup(embedding)
    before = await _state()
    as_caller(s.caller(kind))
    answer = _PATHS[path](client, True)
    # A person's token and a service login get the switch-on refusal; an
    # agent and a runner are refused as on main (by role or by this rule).
    _assert_refused(answer, exact=kind in ("personal_agent", "service"))
    assert await _state() == before


# ---------------------------------------------------------------------------
# A person in the web console switches on at once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [p for p in sorted(_PATHS) if p.startswith("rest-")])
async def test_a_person_in_the_web_console_switches_on_at_once(
    client: TestClient, embedding: AsyncMock, as_caller: Callable[[Operator], None], path: str
) -> None:
    await s.setup(embedding)
    as_caller(s.caller("person"))
    _assert_ok(_PATHS[path](client, True))
    if path == "rest-edit-op":
        assert (await s.enabled("swon", tenant=s.TENANT))["swon.vm.list"] is True
    elif path == "rest-enable":
        assert set((await s.enabled("swon", tenant=s.TENANT)).values()) == {True}
        assert (await s.group_states("swon"))[s.TENANT] == "enabled"
    elif path == "rest-tenant-op":
        assert await s.tenant_settings() == {"swbi.vm.list": True}
    else:
        assert set((await s.tenant_settings()).values()) == {True}
        assert len(await s.tenant_settings()) == 3
    assert await s.requests() == []


# ---------------------------------------------------------------------------
# Switching off is not changed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_PATHS))
@pytest.mark.parametrize("kind", ["personal_agent", "service"])
async def test_switching_off_works_for_a_token_and_a_service_login(
    client: TestClient,
    embedding: AsyncMock,
    as_caller: Callable[[Operator], None],
    kind: str,
    path: str,
) -> None:
    await s.setup(embedding)
    await _enable_all()
    as_caller(s.caller(kind))
    _assert_ok(_PATHS[path](client, False))
    if path.endswith("edit-op"):
        assert (await s.enabled("swon", tenant=s.TENANT))["swon.vm.list"] is False
    elif path.endswith("enable"):
        assert set((await s.enabled("swon", tenant=s.TENANT)).values()) == {False}
        assert (await s.group_states("swon"))[s.TENANT] == "disabled"
    elif path == "rest-tenant-op":
        assert await s.tenant_settings() == {"swbi.vm.list": False}
    else:
        assert set((await s.tenant_settings()).values()) == {False}


# ---------------------------------------------------------------------------
# A call with other fields is refused as a whole
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["rest", "mcp"])
async def test_a_switch_on_with_other_fields_is_refused_as_a_whole(
    client: TestClient, embedding: AsyncMock, as_caller: Callable[[Operator], None], way: str
) -> None:
    await s.setup(embedding)
    before = await _state()
    as_caller(s.caller("personal_agent"))
    fields = {"is_enabled": True, "custom_description": "A new text."}
    if way == "rest":
        answer = client.patch(_OP, json=fields)
    else:
        answer = s.mcp(
            client,
            "meho_connector_edit_op",
            {"connector_id": s.IMPORT, "op_id": "swon.vm.list", "tenant_id": _TENANT, **fields},
        )
    _assert_refused(answer, exact=True)
    assert await _state() == before
    assert await _description() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["rest", "mcp"])
async def test_with_custom_policy_on_a_switch_on_with_a_level_makes_no_request(
    client: TestClient,
    embedding: AsyncMock,
    as_caller: Callable[[Operator], None],
    switch_on: None,
    way: str,
) -> None:
    await s.setup(embedding)
    await register_policy_op_edit_operations(embedding_service=embedding)
    before = await _state()
    as_caller(s.caller("personal_agent"))
    fields = {"is_enabled": True, "safety_level": "dangerous"}
    if way == "rest":
        answer = client.patch(_OP, json=fields)
    else:
        answer = s.mcp(
            client,
            "meho_connector_edit_op",
            {"connector_id": s.IMPORT, "op_id": "swon.vm.list", "tenant_id": _TENANT, **fields},
        )
    _assert_refused(answer, exact=True)
    assert await _state() == before


@pytest.mark.asyncio
async def test_with_custom_policy_on_policy_op_edit_with_a_switch_on_makes_no_request(
    client: TestClient,
    embedding: AsyncMock,
    as_caller: Callable[[Operator], None],
    switch_on: None,
) -> None:
    await s.setup(embedding)
    await register_policy_op_edit_operations(embedding_service=embedding)
    before = await _state()
    as_caller(s.caller("personal_agent"))
    answer = s.mcp(
        client,
        "call_operation",
        {
            "connector_id": "policy-registry-1.x",
            "op_id": "policy.op_edit",
            "params": {
                "connector_id": s.IMPORT,
                "op_id": "swon.vm.list",
                "tenant_id": _TENANT,
                "is_enabled": True,
                "safety_level": "dangerous",
            },
        },
    )
    assert "switch_on_needs_person" in str(answer), answer
    assert answer.get("status") != "awaiting_approval", answer
    assert await _state() == before


# ---------------------------------------------------------------------------
# A call that turns nothing on answers as before
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["rest-edit-op", "rest-enable", "mcp-edit-op", "mcp-enable"])
async def test_a_call_that_turns_nothing_on_answers_as_before(
    client: TestClient, embedding: AsyncMock, as_caller: Callable[[Operator], None], path: str
) -> None:
    await s.setup(embedding)
    await _enable_all()
    before = await _state()
    as_caller(s.caller("personal_agent"))
    _assert_ok(_PATHS[path](client, True))
    after = await _state()
    assert {k: v for k, v in after.items() if k != "writes"} == {
        k: v for k, v in before.items() if k != "writes"
    }
    # An enable of an enabled connector writes no audit row, as on main.
    if path.endswith("enable"):
        assert after["writes"] == before["writes"]


@pytest.mark.asyncio
async def test_a_tenant_setting_that_keeps_an_operation_on_is_stored(
    client: TestClient, embedding: AsyncMock, as_caller: Callable[[Operator], None]
) -> None:
    await s.setup(embedding)
    await s.set_enabled(True, tenant=None)
    as_caller(s.caller("personal_agent"))
    answer = client.put(_TENANT_OP, json={"enabled": True})
    assert answer.status_code == 200, answer.text
    assert await s.tenant_settings() == {"swbi.vm.list": True}


@pytest.mark.asyncio
async def test_back_to_the_install_default_that_turns_on_is_refused(
    client: TestClient, embedding: AsyncMock, as_caller: Callable[[Operator], None]
) -> None:
    await s.setup(embedding)
    await s.set_enabled(True, tenant=None)
    as_caller(s.caller("person"))
    assert client.put(_TENANT_OP, json={"enabled": False}).status_code == 200
    before = await _state()
    as_caller(s.caller("personal_agent"))
    _assert_refused(client.put(_TENANT_OP, json={"enabled": None}), exact=True)
    assert await _state() == before
    assert await s.tenant_settings() == {"swbi.vm.list": False}


# ---------------------------------------------------------------------------
# The write itself keeps the rule
# ---------------------------------------------------------------------------


async def _write(name: str, admin: Operator) -> None:
    """Call the write *name* to switch on, as a caller that is not a person in the web console."""
    if name == "edit_op":
        await ReviewService(admin).edit_op(
            s.IMPORT, "swon.vm.list", tenant_id=s.TENANT, is_enabled=True, may_switch_on=False
        )
    elif name == "enable_connector":
        await ReviewService(admin).enable_connector(
            s.IMPORT, tenant_id=s.TENANT, may_switch_on=False
        )
    elif name == "set_operation_setting":
        await set_operation_setting(
            admin,
            tenant_id=s.TENANT,
            connector_id=s.BUILTIN,
            op_id="swbi.vm.list",
            enabled=True,
            may_switch_on=False,
        )
    else:
        await set_group_setting(
            admin,
            tenant_id=s.TENANT,
            connector_id=s.BUILTIN,
            group_key="vm",
            enabled=True,
            may_switch_on=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["edit_op", "enable_connector", "set_operation_setting", "set_group_setting"]
)
async def test_a_write_with_no_person_in_the_web_console_leaves_the_operation_off(
    embedding: AsyncMock, name: str
) -> None:
    await s.setup(embedding)
    before = await _state()
    with pytest.raises(SwitchOnNeedsPersonError):
        await _write(name, s.caller("person"))
    assert await _state() == before
    assert set((await s.enabled("swon", tenant=s.TENANT)).values()) == {False}
