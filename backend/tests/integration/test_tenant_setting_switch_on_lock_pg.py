# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check that a tenant setting's check and write are one step.

A write of a tenant's setting for an operation locks the built-in row of
the operation before it reads the tenant's settings, in the transaction
that writes. So two writes of the same setting run one after the other,
and a change of the install default waits for the write. The decision
"does this call switch something on" is made on the state that the write
then changes.

Each test uses two database sessions:

* a person's ``enabled=false`` and a token's ``enabled=true`` that overlap,
  in both orders: the setting ends as the person wrote it, or the token's
  call is refused;
* a change of the install default from on to off and a token's
  ``enabled=true`` that overlap, in both orders: the token's call is
  refused, or the change waits until the token's write is committed.

SQLite has no row locks, so this check needs a real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, TenantOperationSetting
from meho_backplane.operations import tenant_operation_settings
from meho_backplane.operations.switch_on_rule import SwitchOnNeedsPersonError
from meho_backplane.operations.tenant_operation_settings import set_operation_setting

_OP_ID = "lockset.vm.list"


def _operator(sub: str, tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub=sub,
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
        platform_admin=False,
        raw_jwt="header.payload.signature",
        acr="1",
        auth_time=int(time.time()),
    )


async def _seed(product: str) -> None:
    """One built-in operation, on for the whole install."""
    await _remove(product)
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                tenant_id=None,
                product=product,
                version="1.x",
                impl_id=product,
                op_id=_OP_ID,
                source_kind="ingested",
                method="GET",
                path="/v1/vms",
                handler_ref=None,
                summary="Fixture operation.",
                description="Fixture operation.",
                tags=[],
                parameter_schema={"type": "object"},
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                created_at=now,
                updated_at=now,
            )
        )


async def _remove(product: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            delete(TenantOperationSetting).where(TenantOperationSetting.product == product)
        )
        await session.execute(
            delete(EndpointDescriptor).where(EndpointDescriptor.product == product)
        )


async def _settings(product: str, tenant_id: uuid.UUID) -> list[tuple[bool, str]]:
    """``(enabled, set_by_sub)`` of every stored setting of *tenant_id* on *product*."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(TenantOperationSetting.enabled, TenantOperationSetting.set_by_sub).where(
                TenantOperationSetting.product == product,
                TenantOperationSetting.tenant_id == tenant_id,
            )
        )
        return [(enabled, sub) for enabled, sub in rows.all()]


async def _default_off(product: str) -> None:
    """A person switches the operation off for the whole install, in its own transaction."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product == product, EndpointDescriptor.tenant_id.is_(None))
            .values(is_enabled=False)
        )


class _PauseAfterLock:
    """Hold the first tenant setting write after it locked the row and read the settings."""

    def __init__(self) -> None:
        self.paused = asyncio.Event()
        self.release = asyncio.Event()
        self._real = tenant_operation_settings.load_tenant_settings
        self._first = True

    async def __call__(self, *args: Any, **kwargs: Any) -> dict[str, bool]:
        result = await self._real(*args, **kwargs)
        if self._first:
            self._first = False
            self.paused.set()
            await self.release.wait()
        return result


@pytest.fixture(name="pause")
def pause_fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[_PauseAfterLock]:
    pause = _PauseAfterLock()
    monkeypatch.setattr(tenant_operation_settings, "load_tenant_settings", pause)
    yield pause
    pause.release.set()


async def _still_waiting(task: asyncio.Task[Any]) -> bool:
    await asyncio.sleep(0.5)
    return not task.done()


def _write(
    product: str, operator: Operator, enabled: bool, *, may_switch_on: bool
) -> Callable[[], Coroutine[Any, Any, Any]]:
    return lambda: set_operation_setting(
        operator,
        tenant_id=operator.tenant_id,
        connector_id=f"{product}-1.x",
        op_id=_OP_ID,
        enabled=enabled,
        may_switch_on=may_switch_on,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["person", "token"])
async def test_a_tokens_switch_on_never_overwrites_a_persons_switch_off(
    pg_engine: None, pause: _PauseAfterLock, first: str
) -> None:
    product = f"lockset{first}"
    tenant_id = uuid.uuid4()
    person = _write(product, _operator("person-a", tenant_id), False, may_switch_on=True)
    token = _write(product, _operator("token-b", tenant_id), True, may_switch_on=False)
    await _seed(product)
    try:
        first_task = asyncio.create_task((person if first == "person" else token)())
        await asyncio.wait_for(pause.paused.wait(), timeout=10)
        second_task = asyncio.create_task((token if first == "person" else person)())
        assert await _still_waiting(second_task)
        pause.release.set()
        await first_task
        if first == "person":
            with pytest.raises(SwitchOnNeedsPersonError):
                await second_task
        else:
            await second_task
        assert await _settings(product, tenant_id) == [(False, "person-a")]
    finally:
        await _remove(product)


@pytest.mark.asyncio
async def test_a_tokens_switch_on_waits_for_a_change_of_the_install_default_and_is_refused(
    pg_engine: None,
) -> None:
    product = "locksetdefaultfirst"
    tenant_id = uuid.uuid4()
    token = _write(product, _operator("token-b", tenant_id), True, may_switch_on=False)
    await _seed(product)
    try:
        async with get_sessionmaker()() as other, other.begin():
            await other.execute(
                update(EndpointDescriptor)
                .where(EndpointDescriptor.product == product)
                .values(is_enabled=False)
            )
            token_task = asyncio.create_task(token())
            assert await _still_waiting(token_task)
        with pytest.raises(SwitchOnNeedsPersonError):
            await token_task
        assert await _settings(product, tenant_id) == []
    finally:
        await _remove(product)


@pytest.mark.asyncio
async def test_a_change_of_the_install_default_waits_until_the_tokens_write_is_committed(
    pg_engine: None, pause: _PauseAfterLock
) -> None:
    product = "locksettokenfirst"
    tenant_id = uuid.uuid4()
    token = _write(product, _operator("token-b", tenant_id), True, may_switch_on=False)
    await _seed(product)
    try:
        token_task = asyncio.create_task(token())
        await asyncio.wait_for(pause.paused.wait(), timeout=10)
        change = asyncio.create_task(_default_off(product))
        assert await _still_waiting(change)
        pause.release.set()
        await token_task
        await change
    finally:
        await _remove(product)
