# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A connector package's check before the wait, through public kit names only.

The made-up check reads the target first. When that read finds the session
expired, the check renews it with the kit's ``refresh_rejected_session`` and
reads once more, as a connector package does. Only the core's
``run_park_check`` (which the dispatcher calls) is imported from the core.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import meho_connector_kit as kit
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._park_check import run_park_check


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://target.test/api/thing")
    return httpx.HTTPStatusError(
        "rejected", request=request, response=httpx.Response(status, request=request)
    )


class _SessionConnector:
    def __init__(self) -> None:
        self.invalidate_session = AsyncMock(return_value=None)


def _ctx(op_id: str, connector: Any) -> kit.PreviewContext:
    return kit.PreviewContext(
        descriptor=EndpointDescriptor(op_id=op_id),
        connector_instance=connector,
        operator=Operator(
            sub="kit-test",
            name="Kit Test",
            email=None,
            raw_jwt="header.payload.signature",
            tenant_id=uuid.uuid4(),
            tenant_role=TenantRole.OPERATOR,
            principal_kind=PrincipalKind.USER,
        ),
        target=object(),
        params={"name": "thing-1"},
    )


def _check_that_reads(statuses: list[int], reads: list[int]) -> kit.ParkCheck:
    """A check that reads the target; each status in *statuses* answers one read."""

    async def _read() -> None:
        reads.append(1)
        if statuses:
            raise _status_error(statuses.pop(0))

    async def _check(ctx: kit.PreviewContext) -> str | None:
        try:
            await _read()
        except httpx.HTTPStatusError as exc:
            if not await kit.refresh_rejected_session(ctx, exc):
                return "the read before the wait failed; nothing was stored"
            await _read()
        return None

    return _check


@pytest.mark.asyncio
async def test_a_check_renews_an_expired_session_and_reads_again() -> None:
    reads: list[int] = []
    kit.register_park_check("kitdemo.thing.change", _check_that_reads([401], reads))
    connector = _SessionConnector()
    ctx = _ctx("kitdemo.thing.change", connector)

    assert await run_park_check(ctx) is None
    assert len(reads) == 2
    connector.invalidate_session.assert_awaited_once()
    assert connector.invalidate_session.await_args.args == (ctx.target,)


@pytest.mark.asyncio
async def test_a_status_that_is_not_a_login_failure_is_not_renewed() -> None:
    reads: list[int] = []
    kit.register_park_check("kitdemo.thing.missing", _check_that_reads([404], reads))
    connector = _SessionConnector()

    reason = await run_park_check(_ctx("kitdemo.thing.missing", connector))

    assert reason == "the read before the wait failed; nothing was stored"
    assert len(reads) == 1
    connector.invalidate_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_without_the_session_hook_is_not_renewed() -> None:
    reads: list[int] = []
    kit.register_park_check("kitdemo.thing.nohook", _check_that_reads([401], reads))

    reason = await run_park_check(_ctx("kitdemo.thing.nohook", object()))

    assert reason is not None
    assert len(reads) == 1


def test_the_old_private_name_still_works_for_one_release() -> None:
    from meho_backplane.operations import _park_check

    assert _park_check._refresh_rejected_session is kit.refresh_rejected_session


def test_the_wrong_input_error_is_a_kit_name() -> None:
    from meho_backplane.connectors.base import ConnectorInvalidParamsError

    assert kit.ConnectorInvalidParamsError is ConnectorInvalidParamsError
    assert kit.ConnectorInvalidParamsError("x", param="zone").param == "zone"
