# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres check: a switch-on and another write of the same rows at the same moment.

The switch-on works out what it turns on inside the transaction of its
write, with those rows locked, and writes only when the result is what it
may turn on. Each test opens a second session that changes the rows and
holds its locks until the test commits it, so the switch-on waits for it
on purpose and then sees the change:

* an approved connector switch-on, while a person switches one of its
  operations on: the result differs from the approved card, nothing is written;
* a tenant setting that turns nothing on and runs at once, while a person
  turns the same operation off for the tenant: the write would turn it
  on, so it is refused and the person's choice stays.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.policy.switch_on import (
    SWITCH_ON_CHANGED,
    SWITCH_ON_NEEDS_APPROVAL,
    SWITCH_ON_OP_ID,
    SwitchOnChangedError,
    check_switch_on,
    nothing_turns_on,
    policy_switch_on,
    switch_on_card,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, TenantOperationSetting
from meho_backplane.operations._preview import approved_preview_var
from meho_backplane.operations.ingest.switch_plan import lock_rows
from meho_backplane.operations.tenant_operation_settings import set_operation_setting

from .. import _switch_on_helpers as s

pytestmark = pytest.mark.usefixtures("pg_engine")

#: Tenant A of the ``pg_engine`` seed.
_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    service.dimension = 384
    return service


def _login(sub: str, kind: PrincipalKind) -> Operator:
    return Operator(
        sub=sub,
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
        platform_admin=False,
        raw_jwt="header.payload.signature",
        token_checked=kind is PrincipalKind.USER,
        web_session=kind is PrincipalKind.USER,
        acr="1",
        auth_time=int(time.time()),
    )


async def _wait_until_a_request_waits_for_a_lock() -> None:
    async with get_sessionmaker()() as probe:
        for _ in range(200):
            waiting = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
            )
            # pg_stat_activity is read once per transaction: end it to see new waits.
            await probe.rollback()
            if waiting:
                return
            await asyncio.sleep(0.05)
    raise AssertionError("no request waits for a lock")


async def _approved_run(approver: Operator, params: dict[str, Any], card: dict[str, Any]) -> Any:
    """The run of ``policy.switch_on`` after an approval of *card*, as *approver*."""
    token = approved_preview_var.set((SWITCH_ON_OP_ID, card))
    try:
        return await policy_switch_on(approver, None, params)
    finally:
        approved_preview_var.reset(token)


async def _refused(work: Awaitable[Any]) -> str:
    with pytest.raises(SwitchOnChangedError) as refused:
        await work
    return str(refused.value)


async def test_an_approved_switch_on_refuses_when_a_person_changes_its_rows_meanwhile() -> None:
    await s.setup(_embedding(), tenant=_TENANT)
    params = {"what": "connector", "connector_id": s.IMPORT, "tenant_id": str(_TENANT)}
    card = await check_switch_on(_login("svc-a", PrincipalKind.SERVICE), params)
    assert card["ops_switched_on"] == 3

    async with get_sessionmaker()() as person:
        # A person switches one operation on and holds the row.
        await person.execute(
            update(EndpointDescriptor)
            .where(
                EndpointDescriptor.tenant_id == _TENANT,
                EndpointDescriptor.op_id == "swon.vm.list",
            )
            .values(is_enabled=True)
        )
        run = asyncio.create_task(
            _approved_run(_login("admin-b", PrincipalKind.USER), params, card)
        )
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await person.commit()
        finally:
            reason = await _refused(run)

    assert reason == SWITCH_ON_CHANGED
    enabled = await s.enabled("swon", tenant=_TENANT)
    assert (enabled["swon.vm.restart"], enabled["swon.vm.stop"]) == (False, False)
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(AuditLog).where(AuditLog.path == "meho_connector_enable")
        )
        assert list(rows.scalars()) == []


async def test_a_switch_on_that_runs_at_once_refuses_when_it_would_turn_something_on() -> None:
    await s.setup(_embedding(), tenant=_TENANT)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == "swbi.vm.list")
            .values(is_enabled=True)
        )
    service = _login("svc-a", PrincipalKind.SERVICE)
    params = {"what": "tenant_operation", "connector_id": s.BUILTIN, "op_id": "swbi.vm.list"}
    # On for the install and no tenant setting: the write turns nothing on.
    assert await switch_on_card(service, params) is None

    async def write() -> None:
        with nothing_turns_on(service, params):
            await set_operation_setting(
                service,
                tenant_id=_TENANT,
                connector_id=s.BUILTIN,
                op_id="swbi.vm.list",
                enabled=True,
            )

    async with get_sessionmaker()() as person:
        # A person turns the operation off for the tenant and holds the row.
        await lock_rows(
            person,
            EndpointDescriptor,
            EndpointDescriptor.tenant_id.is_(None),
            EndpointDescriptor.op_id == "swbi.vm.list",
        )
        person.add(
            TenantOperationSetting(
                tenant_id=_TENANT,
                product="swbi",
                version="1.x",
                impl_id="swbi",
                op_id="swbi.vm.list",
                enabled=False,
                set_by_sub="admin-b",
                set_at=datetime.now(UTC),
            )
        )
        await person.flush()
        run = asyncio.create_task(write())
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await person.commit()
        finally:
            reason = await _refused(run)

    assert reason == SWITCH_ON_NEEDS_APPROVAL
    assert await s.tenant_settings() == {"swbi.vm.list": False}
