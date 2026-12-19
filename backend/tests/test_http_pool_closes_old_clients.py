# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The HTTP client pool closes a client that a target change left behind.

A change of a target's TLS trust or URL gives it a new pool key. Before,
the client built under the old key stayed open for the life of the
process. Now it is set aside and closes once it has been set aside for
``_SET_ASIDE_CLOSE_S`` and has no request in flight. A call that still
holds the old client is never cut off.

The clock of the adapter is replaced, so no test waits. The test with a
request in flight sends a real request to a local server that holds the
answer open.
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.adapters import http as http_adapter
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult

_TENANT_A = "aaaaaaaa-0000-0000-0000-000000000000"
_TENANT_B = "bbbbbbbb-0000-0000-0000-000000000000"
_TARGET_ID = "11111111-1111-1111-1111-111111111111"


class _Connector(HttpConnector):
    product = "test-http"

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


def _target(
    *,
    host: str = "app.example.com",
    tenant_id: str = _TENANT_A,
    verify_tls: bool = True,
    tls_ca_pin: str | None = None,
) -> Any:
    return types.SimpleNamespace(
        name="app",
        host=host,
        port=443,
        id=_TARGET_ID,
        tenant_id=tenant_id,
        auth_model="impersonation",
        verify_tls=verify_tls,
        tls_ca_pin=tls_ca_pin,
        tls_server_name=None,
        extras={},
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    fake = _Clock()
    monkeypatch.setattr(http_adapter, "time", types.SimpleNamespace(monotonic=fake.monotonic))
    yield fake


_LATER = http_adapter._SET_ASIDE_CLOSE_S + 1


@pytest.mark.asyncio
async def test_old_client_is_set_aside_then_closed_after_a_target_change(clock: _Clock) -> None:
    conn = _Connector()
    old = await conn._http_client(_target(verify_tls=True))
    new = await conn._http_client(_target(verify_tls=False))

    assert new is not old
    # Just set aside: a call that fetched it a moment ago may still send.
    assert not old.is_closed
    assert list(conn._clients.values()) == [new]

    clock.now += _LATER
    assert await conn._http_client(_target(verify_tls=False)) is new
    assert old.is_closed
    assert conn._set_aside == []
    assert not new.is_closed
    await conn.aclose()


@pytest.mark.asyncio
async def test_same_values_reuse_the_client_and_close_nothing(clock: _Clock) -> None:
    conn = _Connector()
    first = await conn._http_client(_target())
    clock.now += _LATER
    assert await conn._http_client(_target()) is first
    assert not first.is_closed
    assert conn._set_aside == []
    await conn.aclose()


@pytest.mark.asyncio
async def test_old_values_back_build_a_new_client_and_both_old_ones_close(clock: _Clock) -> None:
    """A set-aside client is never handed out again, also when the old values come back."""
    conn = _Connector()
    first = await conn._http_client(_target(verify_tls=True))
    second = await conn._http_client(_target(verify_tls=False))
    third = await conn._http_client(_target(verify_tls=True))
    fourth = await conn._http_client(_target(verify_tls=False))

    assert len({id(first), id(second), id(third), id(fourth)}) == 4
    assert list(conn._clients.values()) == [fourth]
    assert [old for old, _ in conn._set_aside] == [first, second, third]

    clock.now += _LATER
    assert await conn._http_client(_target(verify_tls=False)) is fourth
    assert first.is_closed and second.is_closed and third.is_closed
    assert not fourth.is_closed
    assert conn._set_aside == []
    await conn.aclose()


@pytest.mark.asyncio
async def test_failed_build_keeps_the_working_client(clock: _Clock) -> None:
    """A new CA pin that does not parse fails the call and changes nothing."""
    conn = _Connector()
    working = await conn._http_client(_target())

    with pytest.raises(Exception):  # noqa: B017 - the ssl/PEM error type is not ours
        await conn._http_client(_target(tls_ca_pin="not a certificate"))

    assert list(conn._clients.values()) == [working]
    assert conn._set_aside == []
    clock.now += _LATER
    assert await conn._http_client(_target()) is working
    assert not working.is_closed
    await conn.aclose()


@pytest.mark.asyncio
async def test_second_tenant_with_the_same_target_id_keeps_its_own_client(clock: _Clock) -> None:
    """A change in one tenant never sets aside or closes another tenant's client."""
    conn = _Connector()
    tenant_a = await conn._http_client(_target(tenant_id=_TENANT_A, host="a.example.com"))
    tenant_b = await conn._http_client(_target(tenant_id=_TENANT_B, host="b.example.com"))
    await conn._http_client(_target(tenant_id=_TENANT_B, host="b.example.com", verify_tls=False))

    clock.now += _LATER
    await conn._http_client(_target(tenant_id=_TENANT_B, host="b.example.com", verify_tls=False))

    assert tenant_b.is_closed
    assert not tenant_a.is_closed
    assert await conn._http_client(_target(tenant_id=_TENANT_A, host="a.example.com")) is tenant_a
    await conn.aclose()


@pytest.mark.asyncio
async def test_client_without_a_known_pool_is_never_closed(clock: _Clock) -> None:
    """When MEHO cannot tell whether a request is in flight, the client stays open."""
    conn = _Connector()
    odd = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    conn._build_http_client = lambda _target: odd  # type: ignore[method-assign]
    await conn._http_client(_target(verify_tls=True))
    del conn._build_http_client
    await conn._http_client(_target(verify_tls=False))

    clock.now += _LATER
    await conn._http_client(_target(verify_tls=False))
    assert not odd.is_closed
    assert len(conn._set_aside) == 1
    await conn.aclose()
    assert odd.is_closed


@pytest.fixture
async def held_answer() -> AsyncIterator[tuple[str, asyncio.Event]]:
    """A local server that sends the headers, then holds the body until released."""
    release = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n")
        await writer.drain()
        await release.wait()
        writer.write(b"done")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/", release
    finally:
        release.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_old_client_with_a_request_in_flight_stays_open_until_it_ends(
    clock: _Clock, held_answer: tuple[str, asyncio.Event]
) -> None:
    url, release = held_answer
    conn = _Connector()
    old = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport())
    conn._build_http_client = lambda _target: old  # type: ignore[method-assign]
    assert await conn._http_client(_target(verify_tls=True)) is old
    del conn._build_http_client

    async with old.stream("GET", url) as answer:
        await conn._http_client(_target(verify_tls=False))
        clock.now += _LATER
        await conn._http_client(_target(verify_tls=False))
        # The answer is still being read: the old client must stay open.
        assert not old.is_closed
        release.set()
        assert await answer.aread() == b"done"

    await conn._http_client(_target(verify_tls=False))
    assert old.is_closed
    assert conn._set_aside == []
    await conn.aclose()


class _FailingClose(httpx.AsyncClient):
    async def aclose(self) -> None:
        raise RuntimeError("close failed")


@pytest.mark.asyncio
async def test_aclose_closes_pooled_and_set_aside_clients_past_a_failed_close(
    clock: _Clock,
) -> None:
    conn = _Connector()
    failing = _FailingClose()
    conn._build_http_client = lambda _target: failing  # type: ignore[method-assign]
    await conn._http_client(_target(verify_tls=True))
    del conn._build_http_client
    set_aside_ok = await conn._http_client(_target(verify_tls=False))
    pooled = await conn._http_client(_target(tenant_id=_TENANT_B))
    await conn._http_client(_target(verify_tls=True))  # sets aside set_aside_ok
    assert len(conn._set_aside) == 2

    await conn.aclose()

    assert set_aside_ok.is_closed
    assert pooled.is_closed
    assert conn._clients == {}
    assert conn._set_aside == []
