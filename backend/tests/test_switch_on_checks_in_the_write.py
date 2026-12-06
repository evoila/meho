# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.switch_on`` asks only for a switch-on, and its write checks the card again.

* The preview of a call and the call give the same decision: something
  that is off waits for approval, something that is on is refused and
  makes no request. ``enabled=false`` is refused by the input check.
* A policy edit that raises a level while the request waits makes the
  approved run refuse.
* A start of MEHO keeps the ``policy.switch_on`` row as an Admin left it.
* From a token, ``is_enabled=true`` with another field is refused first,
  also when the operation is on, and nothing is saved.
* When a person switches the operation on while a tool asks, the tool and
  the REST route answer that it is on.

Drives the production ``meho_backplane.main:app``. DB is the autouse
per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

import meho_backplane.api.v1._switch_on as rest_mod
import meho_backplane.mcp.tools._connector_switch_on as tool_mod
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.policy.switch_on import (
    SWITCH_ON_CHANGED,
    SWITCH_ON_OP_ID,
    ask_switch_on,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools.connector_admin import _edit_op_handler, _enable_handler
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.meta_tools import preview_operation
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings

from . import _install_limits_helpers as h
from . import _switch_on_helpers as s
from ._install_limits_helpers import client_fixture, embedding_fixture
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import _empty_connector_registry, _isolated_jwks_cache, _settings_env

#: The shared fixtures this module uses; pytest finds them by these names.
__all__ = [
    "_empty_connector_registry",
    "_isolated_jwks_cache",
    "_settings_env",
    "client_fixture",
    "embedding_fixture",
]

_POLICY = "policy-registry-1.x"


def _op(op_id: str, **fields: Any) -> dict[str, Any]:
    return {"connector_id": s.IMPORT, "op_id": op_id, "tenant_id": str(h.TENANT), **fields}


def _switch_on(op_id: str, **fields: Any) -> dict[str, Any]:
    return {"what": "operation", **_op(op_id), **fields}


async def _person_switches_on(op_id: str) -> None:
    await ReviewService(h.person("admin-c")).edit_op(
        s.IMPORT, op_id, tenant_id=h.TENANT, is_enabled=True
    )


async def _row(op_id: str, *, tenant: uuid.UUID | None) -> EndpointDescriptor:
    async with get_sessionmaker()() as session:
        stmt = select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
        stmt = stmt.where(
            EndpointDescriptor.tenant_id.is_(None)
            if tenant is None
            else EndpointDescriptor.tenant_id == tenant
        )
        return (await session.execute(stmt)).scalar_one()


# ---------------------------------------------------------------------------
# Only a switch-on; the preview and the call agree
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_preview_and_the_call_give_the_same_decision(embedding: AsyncMock) -> None:
    await s.setup(embedding)
    await _person_switches_on("swon.vm.list")
    service = s.login("svc-a", PrincipalKind.SERVICE)
    for op_id, waits in (("swon.vm.stop", True), ("swon.vm.list", False)):
        arguments = {
            "connector_id": _POLICY,
            "op_id": SWITCH_ON_OP_ID,
            "target": None,
            "params": _switch_on(op_id),
        }
        preview = await preview_operation(service, arguments)
        called = await ask_switch_on(service, _switch_on(op_id))
        if waits:
            assert preview.get("policy_verdict") == "needs-approval", preview
            assert called["status"] == "awaiting_approval", called
        else:
            assert "Everything this call names is on" in str(preview), preview
            assert called["status"] == "denied", called
            assert "Everything this call names is on" in str(called["error"])
    assert len(await h.requests()) == 1


@pytest.mark.asyncio
async def test_a_switch_on_that_switches_off_is_refused_and_makes_no_request(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    service = s.login("svc-a", PrincipalKind.SERVICE)
    off = await ask_switch_on(
        service,
        {
            "what": "tenant_operation",
            "connector_id": s.BUILTIN,
            "op_id": "swbi.vm.list",
            "enabled": False,
        },
    )
    assert off["status"] != "awaiting_approval", off
    assert await h.requests() == []
    assert await s.tenant_settings() == {}


# ---------------------------------------------------------------------------
# The level in force is checked again in the write
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_level_raised_while_the_request_waits_makes_the_write_refuse(
    embedding: AsyncMock,
) -> None:
    await s.setup(embedding)
    answer = await _edit_op_handler(
        s.login("svc-a", PrincipalKind.SERVICE), _op("swon.vm.list", is_enabled=True)
    )
    request_id = uuid.UUID(answer["approval_request_id"])
    card = (await s.request(request_id)).proposed_effect["preview"]
    assert card["highest_risk_level"] == "safe"
    # The tenant's policy raises the operation to destructive while the request waits.
    await ReviewService(h.person("admin-c")).edit_op(
        s.IMPORT, "swon.vm.list", tenant_id=h.TENANT, safety_level="destructive"
    )
    ran = await h.approve(request_id, h.person("admin-b", platform_admin=False))
    assert SWITCH_ON_CHANGED in str(ran)
    assert (await s.enabled("swon", tenant=h.TENANT))["swon.vm.list"] is False


# ---------------------------------------------------------------------------
# A start keeps the policy.switch_on row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_start_keeps_the_switch_on_row_an_admin_turned_off(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    monkeypatch.setenv("MEHO_TEST_AMORTIZE_TYPED_OP_REGISTRARS", "0")
    monkeypatch.delenv("POLICY_CLASSIFICATION", raising=False)
    monkeypatch.delenv("CUSTOM_POLICY", raising=False)
    get_settings.cache_clear()
    await run_typed_op_registrars(embedding_service=embedding)
    assert (await _row(SWITCH_ON_OP_ID, tenant=None)).is_enabled is True
    await ReviewService(h.person("root")).edit_op(
        _POLICY,
        SWITCH_ON_OP_ID,
        tenant_id=None,
        is_enabled=False,
        custom_description="Off for this install.",
    )
    await run_typed_op_registrars(embedding_service=embedding)
    row = await _row(SWITCH_ON_OP_ID, tenant=None)
    assert (row.is_enabled, row.custom_description) == (False, "Off for this install.")


# ---------------------------------------------------------------------------
# Mixed fields come first; a person switches on meanwhile
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_enabled_with_another_field_is_refused_also_when_the_operation_is_on(
    client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    await _person_switches_on("swon.vm.list")
    key = make_rsa_keypair("kid-swon-mixed-on")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        rest = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.list",
            json={"is_enabled": True, "custom_description": "Lists the VMs."},
            headers=s.headers(s.token(key)),
        )
    assert rest.status_code == 400, rest.text
    assert "switch_on_alone" in rest.text
    with pytest.raises(McpInvalidParamsError, match="switch_on_alone"):
        await _edit_op_handler(
            s.login("admin-a", PrincipalKind.USER),
            _op("swon.vm.list", is_enabled=True, custom_description="Lists the VMs."),
        )
    assert (await _row("swon.vm.list", tenant=h.TENANT)).custom_description is None
    assert await h.requests() == []


@pytest.mark.asyncio
async def test_the_tools_and_rest_answer_that_it_is_on_when_a_person_switched_it_on_meanwhile(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, embedding: AsyncMock
) -> None:
    await s.setup(embedding)
    real_ask = ask_switch_on

    def person_first(op_id: str | None) -> Any:
        async def ask(operator: Any, params: dict[str, Any]) -> dict[str, Any]:
            # A person switches it on in the web console just before the request is made.
            if op_id is None:
                await ReviewService(h.person("admin-c")).enable_connector(
                    s.IMPORT, tenant_id=h.TENANT
                )
            else:
                await _person_switches_on(op_id)
            return await real_ask(operator, params)

        return ask

    service = s.login("svc-a", PrincipalKind.SERVICE)
    monkeypatch.setattr(tool_mod, "ask_switch_on", person_first("swon.vm.stop"))
    edited = await _edit_op_handler(service, _op("swon.vm.stop", is_enabled=True))
    assert edited["ok"] is True, edited
    assert "approval_request_id" not in edited

    monkeypatch.setattr(rest_mod, "ask_switch_on", person_first("swon.vm.restart"))
    key = make_rsa_keypair("kid-swon-meanwhile")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        rest = client.patch(
            f"/api/v1/connectors/{s.IMPORT}/operations/swon.vm.restart",
            json={"is_enabled": True},
            headers=s.headers(s.token(key, kind="service", sub="svc-a")),
        )
    assert rest.status_code == 200, rest.text
    assert "approval_request_id" not in rest.json()

    monkeypatch.setattr(tool_mod, "ask_switch_on", person_first(None))
    enabled = await _enable_handler(service, {"connector_id": s.IMPORT, "tenant_id": str(h.TENANT)})
    assert "approval_request_id" not in enabled, enabled
    assert set((await s.enabled("swon", tenant=h.TENANT)).values()) == {True}
    assert await h.pending_requests() == []
