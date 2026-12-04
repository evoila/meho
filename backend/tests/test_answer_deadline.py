# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The last step of an answer in the audit middleware (:mod:`meho_backplane.answer_deadline`).

An answer with no last step goes out unchanged. A last step decides once,
right before the commit, and its row commits. After the commit the answer
goes out with no more checks: the route's answer, or the stand-in. Each
request starts with its own empty slot, and a step set in a copied context
still reaches the middleware.
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.answer_deadline import Settled, last_step, set_last_step
from meho_backplane.audit import AuditMiddleware
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.settings import get_settings
from tests._oidc_jwt_helpers import AUDIENCE, ISSUER

_START = {"type": "http.response.start", "status": 200, "headers": [(b"x-kind", b"value")]}
_BODY = {"type": "http.response.body", "body": b"the-value"}
_STAND_IN = [
    {"type": "http.response.start", "status": 200, "headers": []},
    {"type": "http.response.body", "body": b"stand-in"},
]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_engine_for_testing()
    yield
    get_settings.cache_clear()
    reset_engine_for_testing()


def _scope() -> dict[str, Any]:
    return {"type": "http", "method": "GET", "path": "/x", "headers": [], "query_string": b""}


async def _receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


class _Step:
    """A last step that counts its decisions and says ``late`` or not."""

    def __init__(self, *, late: bool) -> None:
        self.late = late
        self.decisions = 0

    async def prepare(self) -> None:
        return None

    def settle(self, status_code: int, *, failed: bool) -> Settled:
        self.decisions += 1
        row = AuditLog(
            id=uuid.uuid4(),
            occurred_at=datetime.now(UTC),
            operator_sub="person-7700",
            event_class=AuditEventClass.SECURITY_EVENT,
            method="UI",
            path="step.row",
            status_code=status_code,
            duration_ms=Decimal("0"),
            payload={"late": self.late},
        )
        instead = [dict(message) for message in _STAND_IN] if self.late else None
        return Settled(row=row, instead=instead, no_store=not self.late)


def _app(step: _Step | None, *, copied: bool = False) -> Any:
    async def inner(scope: Any, receive: Any, send: Any) -> None:
        if step is not None:
            if copied:
                contextvars.copy_context().run(set_last_step, step)
            else:
                set_last_step(step)
        await send(dict(_START))
        await send(dict(_BODY))

    return AuditMiddleware(inner)


def _run(app: Any) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def _send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(_scope(), _receive, _send))
    return sent


def _step_rows() -> list[dict[str, Any]]:
    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog.payload).where(AuditLog.path == "step.row")
            )
            return [dict(row) for row in rows.scalars()]

    return asyncio.run(_do())


def test_an_answer_with_no_last_step_goes_out_unchanged() -> None:
    assert _run(_app(None)) == [_START, _BODY]
    assert _step_rows() == []


def test_the_step_decides_once_and_its_answer_goes_out_with_no_more_checks() -> None:
    """The route's answer goes out after one decision; it says ``no-store``."""
    step = _Step(late=False)
    sent = _run(_app(step))
    assert [m.get("body") for m in sent if "body" in m] == [b"the-value"]
    assert (b"cache-control", b"no-store") in sent[0]["headers"]
    assert (b"pragma", b"no-cache") in sent[0]["headers"]
    assert step.decisions == 1
    assert _step_rows() == [{"late": False}]


def test_a_late_step_sends_the_stand_in_once() -> None:
    step = _Step(late=True)
    sent = _run(_app(step))
    assert [m.get("body") for m in sent if "body" in m] == [b"stand-in"]
    assert step.decisions == 1
    assert _step_rows() == [{"late": True}]


def test_a_step_set_in_a_copied_context_reaches_the_middleware() -> None:
    step = _Step(late=True)
    sent = _run(_app(step, copied=True))
    assert [m.get("body") for m in sent if "body" in m] == [b"stand-in"]


def test_each_request_in_one_connection_context_has_its_own_slot() -> None:
    """A second request in the same context gets its own answer; no step of the first."""
    first = _Step(late=True)

    async def _both() -> list[dict[str, Any]]:
        second: list[dict[str, Any]] = []

        async def _send_first(message: dict[str, Any]) -> None:
            return None

        async def _send_second(message: dict[str, Any]) -> None:
            second.append(message)

        await _app(first)(_scope(), _receive, _send_first)
        await _app(None)(_scope(), _receive, _send_second)
        assert last_step() is None
        return second

    second = asyncio.run(_both())
    assert [m.get("body") for m in second if "body" in m] == [b"the-value"]
    assert first.decisions == 1
