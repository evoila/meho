# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres check: a claim and a revoke of one runner take turns.

The claim holds a ``FOR SHARE`` lock on the runner row until it commits. So
no command is handed out after a revoke is committed. SQLite (the unit-suite
driver) has no row locks, so only a real Postgres can show this.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GatewayCommand, GatewayCommandStatus, RunnerPrincipal
from meho_backplane.gateway.queue import claim_next_command, enqueue_command

from .conftest import pg_engine  # noqa: F401 — pytest-discovered fixture

#: One of the two tenants ``pg_engine`` seeds on entry.
_TENANT: uuid.UUID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_NAME = "edge-claim-turns"
#: Long enough for the second transaction to finish if nothing held it back.
_OVERLAP_SECONDS = 0.5

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (Path("/var/run/docker.sock").exists() or os.environ.get("DOCKER_HOST")),
        reason="Docker socket unavailable in this sandbox; runs in CI.",
    ),
]


async def _seed() -> uuid.UUID:
    async with get_sessionmaker()() as session:
        session.add(
            RunnerPrincipal(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                name=_NAME,
                keycloak_client_id=f"runner:{_NAME}",
                keycloak_internal_id="kc-edge-claim-turns",
                owner_sub="op-admin",
                created_by_sub="op-admin",
            )
        )
        command = await enqueue_command(
            session,
            tenant_id=_TENANT,
            runner_id=_NAME,
            op_id="net.ping",
            params={"host": "192.0.2.1"},
            enqueued_by_sub="enqueuer-sub",
        )
        await session.commit()
        return command.id


async def _revoke_without_commit(session: AsyncSession) -> None:
    await session.execute(
        update(RunnerPrincipal)
        .where(RunnerPrincipal.tenant_id == _TENANT, RunnerPrincipal.name == _NAME)
        .values(revoked=True)
    )


async def _status(command_id: uuid.UUID) -> str:
    async with get_sessionmaker()() as session:
        row = await session.get(GatewayCommand, command_id)
        assert row is not None
        return row.status


async def test_a_claim_waits_for_a_revoke_that_is_not_committed_and_then_gets_nothing(
    pg_engine: None,  # noqa: F811
) -> None:
    command_id = await _seed()

    async def _claim() -> GatewayCommand | None:
        async with get_sessionmaker()() as session:
            row = await claim_next_command(session, tenant_id=_TENANT, runner_id=_NAME)
            await session.commit()
            return row

    async with get_sessionmaker()() as revoking:
        await _revoke_without_commit(revoking)
        claim = asyncio.create_task(_claim())
        await asyncio.sleep(_OVERLAP_SECONDS)
        assert not claim.done()
        await revoking.commit()

    assert await asyncio.wait_for(claim, timeout=10) is None
    assert await _status(command_id) == GatewayCommandStatus.PENDING.value


async def test_a_revoke_waits_for_a_claim_that_came_first(
    pg_engine: None,  # noqa: F811
) -> None:
    command_id = await _seed()

    async def _revoke() -> None:
        async with get_sessionmaker()() as session:
            await _revoke_without_commit(session)
            await session.commit()

    async with get_sessionmaker()() as claiming:
        row = await claim_next_command(claiming, tenant_id=_TENANT, runner_id=_NAME)
        assert row is not None and row.id == command_id
        revoke = asyncio.create_task(_revoke())
        await asyncio.sleep(_OVERLAP_SECONDS)
        assert not revoke.done()
        await claiming.commit()

    await asyncio.wait_for(revoke, timeout=10)
    assert await _status(command_id) == GatewayCommandStatus.DELIVERED.value
