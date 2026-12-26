# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shared client that follows no redirect: one request goes out, and no second one."""

from __future__ import annotations

import httpx
import pytest

from meho_backplane.connectors._shared.no_redirect_client import NoRedirectClient

_BASE = "https://vendor.example.com"
_TOKEN = "Bearer made-up-token-value"


def _client(status: int, headers: dict[str, str], sent: list[httpx.Request]) -> NoRedirectClient:
    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, headers=headers)

    return NoRedirectClient(base_url=_BASE, transport=httpx.MockTransport(answer))


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "headers",
    [
        {"Location": "/other"},
        {"Location": "/items/"},
        {"Location": "https://attacker.example.net/items"},
        {"Location": ""},
        {},
    ],
    ids=["same-host", "trailing-slash", "other-host", "empty", "none"],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.asyncio
async def test_a_redirect_answer_comes_back_and_nothing_else_is_sent(
    status: int, headers: dict[str, str], method: str
) -> None:
    sent: list[httpx.Request] = []
    async with _client(status, headers, sent) as client:
        response = await client.request(method, "/items", headers={"Authorization": _TOKEN})

    assert response.status_code == status
    assert [str(request.url) for request in sent] == [f"{_BASE}/items"]


@pytest.mark.asyncio
async def test_a_call_cannot_switch_redirects_on() -> None:
    sent: list[httpx.Request] = []
    async with _client(302, {"Location": "/other"}, sent) as client:
        response = await client.get("/items", follow_redirects=True)

    assert response.status_code == 302
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_streamed_call_follows_no_redirect_either() -> None:
    sent: list[httpx.Request] = []
    async with (
        _client(302, {"Location": "/other"}, sent) as client,
        client.stream("GET", "/items") as response,
    ):
        assert response.status_code == 302

    assert len(sent) == 1
