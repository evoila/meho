# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A revoked runner claims no queued command, also not in a poll that is open.

Each claim attempt reads the runner row again. The lock that makes a claim
and a revoke take turns needs a real PostgreSQL:
``tests/integration/test_gateway_claim_revoke_turns_pg.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import update

import meho_backplane.api.v1.gateway as gateway_route
import meho_backplane.gateway.queue as queue
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GatewayCommand, GatewayCommandStatus, RunnerPrincipal
from meho_backplane.gateway.queue import claim_next_command, enqueue_command

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from .test_api_v1_gateway import (
    _RUNNER_A_ID,
    _RUNNER_A_NAME,
    _RUNNER_B_NAME,
    _TENANT_A,
    _TENANT_B,
    _get_row,
    _runner_token,
    _seed,
    _settings_env,  # noqa: F401  (autouse)
    client,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.asyncio


async def _enqueue(
    safety_level: str, *, tenant_id: uuid.UUID = _TENANT_A, runner_id: str = _RUNNER_A_NAME
) -> uuid.UUID:
    async with get_sessionmaker()() as session:
        command = await enqueue_command(
            session,
            tenant_id=tenant_id,
            runner_id=runner_id,
            op_id="net.ping",
            params={"host": "192.0.2.1"},
            enqueued_by_sub="enqueuer-sub",
            safety_level=safety_level,
        )
        await session.commit()
        return command.id


async def _revoke(tenant_id: uuid.UUID = _TENANT_A) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(RunnerPrincipal)
            .where(RunnerPrincipal.tenant_id == tenant_id, RunnerPrincipal.name == _RUNNER_A_NAME)
            .values(revoked=True)
        )
        await session.commit()


async def _seed_same_name_in_tenant_b() -> None:
    """A live runner of tenant B with the name of runner A."""
    async with get_sessionmaker()() as session:
        session.add(
            RunnerPrincipal(
                id=uuid.uuid4(),
                tenant_id=_TENANT_B,
                name=_RUNNER_A_NAME,
                keycloak_client_id="runner:tenant-b-runner-a",
                keycloak_internal_id="kc-tenant-b-runner-a",
                owner_sub="op-admin",
                revoked=False,
                created_by_sub="op-admin",
            )
        )
        await session.commit()


async def _claim(
    *, tenant_id: uuid.UUID = _TENANT_A, runner_id: str = _RUNNER_A_NAME
) -> GatewayCommand | None:
    async with get_sessionmaker()() as session:
        row = await claim_next_command(session, tenant_id=tenant_id, runner_id=runner_id)
        await session.commit()
        return row


async def _assert_pending(command_id: uuid.UUID) -> None:
    row = await _get_row(command_id)
    assert row is not None
    assert row.status == GatewayCommandStatus.PENDING.value
    assert row.delivered_at is None


@pytest.mark.parametrize("safety_level", ["safe", "caution"])
async def test_a_revoke_during_an_open_poll_stops_the_claim(
    client: httpx.AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    safety_level: str,
) -> None:
    """The poll starts with a live runner; the revoke and the command come later."""
    await _seed()
    monkeypatch.setattr(gateway_route, "_CLAIM_POLL_INTERVAL_SECONDS", 0.02)
    attempts = 0
    after_command = asyncio.Event()
    command_there = False
    real_claim = gateway_route.claim_next_command

    async def _counted(*args: Any, **kwargs: Any) -> GatewayCommand | None:
        nonlocal attempts
        attempts += 1
        seen = command_there
        row = await real_claim(*args, **kwargs)
        if seen:
            after_command.set()
        return row

    monkeypatch.setattr(gateway_route, "claim_next_command", _counted)
    key = make_rsa_keypair("kid-A")
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        poll = asyncio.create_task(
            client.get(
                f"/api/v1/gateway/{_RUNNER_A_NAME}/next?wait=2",
                headers={"Authorization": f"Bearer {_runner_token(key, runner_id=_RUNNER_A_ID)}"},
            )
        )
        while attempts == 0:
            assert not poll.done()
            await asyncio.sleep(0.01)
        await _revoke()
        command_id = await _enqueue(safety_level)
        command_there = True
        response = await poll

    assert response.status_code == 204
    assert response.content == b""
    await _assert_pending(command_id)
    assert after_command.is_set()  # the open poll tried again with the command there


@pytest.mark.parametrize("safety_level", ["safe", "caution"])
async def test_a_command_queued_before_the_revoke_stays_pending(safety_level: str) -> None:
    await _seed()
    command_id = await _enqueue(safety_level)
    await _revoke()

    assert await _claim() is None
    await _assert_pending(command_id)


@pytest.mark.parametrize("safety_level", ["safe", "caution"])
async def test_a_revoke_between_the_check_and_the_delivery_stops_the_delivery(
    monkeypatch: pytest.MonkeyPatch, safety_level: str
) -> None:
    """The claim finds a live runner; the revoke is committed before the delivery.

    SQLite has no row lock that holds the revoke back, so the delivery itself
    must look at the runner row. A live runner of the same name in another
    tenant does not count.
    """
    await _seed()
    await _seed_same_name_in_tenant_b()
    command_id = await _enqueue(safety_level)
    answers: list[bool] = []
    real_check = queue._lock_live_runner

    async def _check_then_revoke(*args: Any, **kwargs: Any) -> bool:
        live = await real_check(*args, **kwargs)
        answers.append(live)
        await _revoke()  # on its own connection, committed
        return live

    monkeypatch.setattr(queue, "_lock_live_runner", _check_then_revoke)

    assert await _claim() is None
    assert answers == [True]
    await _assert_pending(command_id)


async def test_an_unknown_runner_claims_nothing() -> None:
    await _seed()
    command_id = await _enqueue("safe", runner_id="no-such-runner")

    assert await _claim(runner_id="no-such-runner") is None
    await _assert_pending(command_id)


async def test_a_revoke_counts_only_for_that_runner_and_tenant() -> None:
    """Another runner, and a runner of the same name in another tenant, go on."""
    await _seed()
    await _seed_same_name_in_tenant_b()
    revoked_one = await _enqueue("safe")
    other_runner = await _enqueue("safe", runner_id=_RUNNER_B_NAME)
    other_tenant = await _enqueue("safe", tenant_id=_TENANT_B)
    await _revoke()

    assert await _claim() is None
    await _assert_pending(revoked_one)
    row_b = await _claim(runner_id=_RUNNER_B_NAME)
    row_t = await _claim(tenant_id=_TENANT_B)
    assert row_b is not None and row_b.id == other_runner
    assert row_t is not None and row_t.id == other_tenant


async def test_a_live_runner_of_another_tenant_does_not_help_a_revoked_one() -> None:
    await _seed()
    command_id = await _enqueue("safe", tenant_id=_TENANT_B)

    # The name is live in tenant A only.
    assert await _claim(tenant_id=_TENANT_B) is None
    await _assert_pending(command_id)
