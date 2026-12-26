# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""PostgreSQL test: a block and a grant create of the same person take turns.

The SQLite tests are in ``tests/test_grant_creator_at_call.py``; SQLite takes
no such lock. Here:

* a block waits for a create that has not committed, and revokes its grant;
* a create that waited for a block stores nothing.

Without Docker the ``async_pg_url`` fixture skips the test; CI runs it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import delete, select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.auth.principal_block import block_principal, reset_block_cache
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PrincipalBlock, ServicePrincipalGrant
from meho_backplane.operations import grant_creator
from meho_backplane.operations.grant_creator import BLOCKED_CREATOR_REASON
from meho_backplane.operations.service_grant_schemas import ServiceGrantCreate
from meho_backplane.operations.service_grants import (
    GrantCreatorBlockedError,
    ServicePrincipalGrantService,
)
from tests.integration.test_block_revokes_run_approvals_pg import (
    _TENANT_A,
    _admin,
    _waits_on_a_lock,
)

_CREATOR = "pg-grant-maker"
_SERVICE = "svc-pg-grant"


@pytest.fixture
async def _clean(pg_engine: None) -> AsyncIterator[None]:
    async def _delete() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(delete(PrincipalBlock).where(PrincipalBlock.sub == _CREATOR))
            await session.execute(
                delete(ServicePrincipalGrant).where(ServicePrincipalGrant.principal_sub == _SERVICE)
            )
        reset_block_cache()

    await _delete()
    yield
    await _delete()


async def _create() -> uuid.UUID:
    (entry,) = await ServicePrincipalGrantService().create(
        _TENANT_A,
        _CREATOR,
        ServiceGrantCreate(
            principal_sub=_SERVICE,
            op_id="vmware.composite.vm.create",
            connector_id="vmware-rest-9.0",
            reason="build",
        ),
        creator_role=TenantRole.TENANT_ADMIN,
    )
    return entry.id


async def _grants() -> list[ServicePrincipalGrant]:
    async with get_sessionmaker()() as session:
        query = select(ServicePrincipalGrant).where(ServicePrincipalGrant.principal_sub == _SERVICE)
        return list((await session.scalars(query)).all())


async def test_a_block_waits_for_a_create_of_the_same_person_and_revokes_the_grant(
    _clean: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    written, commit = asyncio.Event(), asyncio.Event()
    insert = ServicePrincipalGrantService._insert

    async def _held_open(self: Any, *args: Any) -> Any:
        entry = await insert(self, *args)
        written.set()
        await commit.wait()
        return entry

    monkeypatch.setattr(ServicePrincipalGrantService, "_insert", _held_open)
    creating = asyncio.create_task(_create())
    await asyncio.wait_for(written.wait(), 30)
    blocking = asyncio.create_task(block_principal(_admin(), _CREATOR, "left the team"))
    waited = await _waits_on_a_lock(blocking)
    commit.set()
    grant_id = await creating
    await blocking

    assert waited
    (row,) = await _grants()
    assert row.id == grant_id
    assert row.revoked_by_sub == "pg-admin"
    assert row.revoked_reason == BLOCKED_CREATOR_REASON


async def test_a_create_that_waited_for_a_block_of_the_same_person_stores_nothing(
    _clean: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    revoked, commit = asyncio.Event(), asyncio.Event()
    revoke_all = grant_creator.end_for_blocked_creator

    async def _held_open(*args: Any) -> int:
        ended = await revoke_all(*args)
        revoked.set()
        await commit.wait()
        return ended

    monkeypatch.setattr(grant_creator, "end_for_blocked_creator", _held_open)
    blocking = asyncio.create_task(block_principal(_admin(), _CREATOR, "left the team"))
    await asyncio.wait_for(revoked.wait(), 30)
    creating = asyncio.create_task(_create())
    waited = await _waits_on_a_lock(creating)
    commit.set()
    await blocking

    assert waited
    with pytest.raises(GrantCreatorBlockedError):
        await creating
    assert await _grants() == []
