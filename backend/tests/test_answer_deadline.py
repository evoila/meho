# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer deadline in the audit middleware (:mod:`meho_backplane.answer_deadline`).

The middleware sends each buffered answer through one function. An answer
with no deadline goes out unchanged. After the deadline the stand-in goes
out once. When the deadline passes after the headers went out, the body
stays in MEHO. Each request starts with its own empty deadline.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from meho_backplane.answer_deadline import (
    AnswerDeadline,
    AnswerDeadlinePassedError,
    answer_deadline,
    set_answer_deadline,
)
from meho_backplane.audit import AuditMiddleware

_START = {"type": "http.response.start", "status": 200, "headers": [(b"x-kind", b"value")]}
_STAND_IN = [
    {"type": "http.response.start", "status": 200, "headers": []},
    {"type": "http.response.body", "body": b"stand-in"},
]


def _scope() -> dict[str, Any]:
    return {"type": "http", "method": "GET", "path": "/x", "headers": [], "query_string": b""}


async def _receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


class _Server:
    """The server side of one request: what it got, and a clock for the deadline."""

    def __init__(self, *, late_after_headers: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self.late = False
        self.late_after_headers = late_after_headers

    async def send(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        if message["type"] == "http.response.start" and self.late_after_headers:
            self.late = True


def _app(server: _Server, rows: list[str], *, deadline: bool = True) -> Any:
    async def _instead() -> list[dict[str, Any]]:
        rows.append("refused")
        return [dict(message) for message in _STAND_IN]

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        if deadline:
            set_answer_deadline(AnswerDeadline(passed=lambda: server.late, instead=_instead))
        await send(dict(_START))
        await send({"type": "http.response.body", "body": b"the-value"})

    return AuditMiddleware(inner)


def test_an_answer_with_no_deadline_goes_out_unchanged() -> None:
    server, rows = _Server(), []
    asyncio.run(_app(server, rows, deadline=False)(_scope(), _receive, server.send))
    assert server.messages == [_START, {"type": "http.response.body", "body": b"the-value"}]
    assert rows == []


def test_after_the_deadline_the_stand_in_goes_out_once() -> None:
    server, rows = _Server(), []
    server.late = True
    asyncio.run(_app(server, rows)(_scope(), _receive, server.send))
    assert [m.get("body") for m in server.messages if "body" in m] == [b"stand-in"]
    assert rows == ["refused"]


def test_a_slow_header_send_keeps_the_body_in_meho() -> None:
    """The deadline passes while the headers go out: no body, one refusal, the request ends."""
    server, rows = _Server(late_after_headers=True), []
    with pytest.raises(AnswerDeadlinePassedError):
        asyncio.run(_app(server, rows)(_scope(), _receive, server.send))
    assert [m["type"] for m in server.messages] == ["http.response.start"]
    assert rows == ["refused"]


def test_each_request_in_one_connection_context_has_its_own_deadline() -> None:
    """A second request in the same context gets its own answer; no row for the first."""
    first, second, rows = _Server(), _Server(), []

    async def _both() -> None:
        await _app(first, rows)(_scope(), _receive, first.send)
        first.late = True
        await _app(second, rows, deadline=False)(_scope(), _receive, second.send)
        assert answer_deadline() is None

    asyncio.run(_both())
    assert [m.get("body") for m in second.messages if "body" in m] == [b"the-value"]
    assert rows == []
