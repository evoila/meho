# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test steps: the console's second sign-in, kept on a console session.

The web console shows a secret value only when the person's second
sign-in (the console's approval client) is at most 300 seconds old
(:mod:`meho_backplane.ui.routes.secret_values.sign_in`). These steps put
such a sign-in on a session row, as the sign-in callback does.
"""

from __future__ import annotations

import asyncio
import time
import types
import uuid
from typing import Any

import pytest
import structlog
from sqlalchemy import func, select
from starlette.responses import Response

from meho_backplane import audit as request_audit
from meho_backplane.auth import fresh_sign_in
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.ui.auth.approval_token_store import store_approval_token
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.routes.secret_values import audit
from tests._oidc_jwt_helpers import mint_token

#: The console's approval client (the default of ``UI_KEYCLOAK_APPROVE_CLIENT_ID``).
CONSOLE_APPROVAL_CLIENT = "meho-web-approve"


def second_sign_in_token(
    keypair: Any, *, sub: str, tenant_id: uuid.UUID, tenant_role: str, age_seconds: int = 0
) -> str:
    """A token of the console's second sign-in, made *age_seconds* ago."""
    return mint_token(
        keypair,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=tenant_role,
        extra_claims={
            "auth_time": int(time.time()) - age_seconds,
            "azp": CONSOLE_APPROVAL_CLIENT,
            "acr": "1",
            "sid": str(uuid.uuid4()),
        },
    )


def keep_second_sign_in(session_id: uuid.UUID, token: str) -> None:
    """Keep *token* on the console session *session_id*, as the sign-in callback does."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            assert await store_approval_token(session, session_id, token)

    asyncio.run(_do())


def time_passes_during(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, seconds: float
) -> dict[str, float]:
    """While ``owner.name`` runs, *seconds* pass for the sign-in check.

    Returns the shift; set ``["seconds"]`` back to ``0`` to stop it.
    """
    passed = {"seconds": 0.0}
    monkeypatch.setattr(
        fresh_sign_in,
        "time",
        types.SimpleNamespace(time=lambda: time.time() + passed["seconds"]),
    )
    run = getattr(owner, name)

    async def _slow(*args: Any, **kwargs: Any) -> Any:
        answer = await run(*args, **kwargs)
        passed["seconds"] = seconds
        return answer

    monkeypatch.setattr(owner, name, _slow)
    return passed


def sign_in_load_takes(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The audit middleware's load of the sign-in proof takes *seconds*: before the decision."""
    time_passes_during(monkeypatch, audit, "approval_operator", seconds)


def audit_write_takes(
    monkeypatch: pytest.MonkeyPatch, seconds: float, step: str = "commit"
) -> None:
    """The audit middleware's *step* (``commit``) takes *seconds*: after the decision.

    The middleware decides, then inserts both rows and commits them. The
    seconds pass for the sign-in check, once, from the first such step on.
    """
    passed = {"seconds": 0.0}
    monkeypatch.setattr(
        fresh_sign_in,
        "time",
        types.SimpleNamespace(time=lambda: time.time() + passed["seconds"]),
    )
    maker = request_audit.get_sessionmaker

    def _slow_maker() -> Any:
        make = maker()

        def _session() -> Any:
            session = make()
            run = getattr(session, step)

            async def _slow(*args: Any, **kwargs: Any) -> Any:
                answer = await run(*args, **kwargs)
                passed["seconds"] = seconds
                return answer

            monkeypatch.setattr(session, step, _slow)
            return session

        return _session

    monkeypatch.setattr(request_audit, "get_sessionmaker", _slow_maker)


async def write_one_shown_row(
    monkeypatch: pytest.MonkeyPatch, *, check_fails: bool = False
) -> list[dict[str, Any]]:
    """Run one try that shows a value through the audit middleware; return the stored rows.

    Each row is ``{"path": ..., "status_code": ..., **payload}``: the
    request's own row and the ``shown`` row, written in one commit. With
    *check_fails* the last check raises: the answer is the fixed 500, and
    the try's row says ``error``. Loading the sign-in reads the
    database, as the real load does; the check itself passes.
    """

    async def _load_sign_in(session_id: uuid.UUID) -> object:
        async with get_sessionmaker()() as db:
            await db.execute(select(func.count()).select_from(AuditLog))
        return object()

    monkeypatch.setattr(audit, "approval_operator", _load_sign_in)

    def _check(operator: Any, proof: Any) -> bool:
        if check_fails:
            raise RuntimeError("the last check failed")
        return True

    monkeypatch.setattr(audit, "is_fresh_secret_sign_in", _check)
    operator = Operator(
        sub="requester-7616",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )
    session = UISessionContext(
        session_id=uuid.uuid4(), operator_sub=operator.sub, tenant_id=operator.tenant_id
    )

    async def _route(scope: Any, receive: Any, send: Any) -> None:
        structlog.contextvars.bind_contextvars(operator_sub=operator.sub)
        attempt = audit.open_secret_value_try(session, op_id="vault.kv.read")
        attempt.operator, attempt.reason, attempt.fields = operator, None, ["x"]
        attempt.stand_in = Response
        await Response("the answer")(scope, receive, send)

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[Any] = []

    async def _send(message: Any) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/try", "headers": [], "query_string": b""}
    try:
        await request_audit.AuditMiddleware(_route)(scope, _receive, _send)
    finally:
        structlog.contextvars.clear_contextvars()
    bodies = [m.get("body") for m in sent if m["type"] == "http.response.body"]
    assert bodies == ([b'{"detail": "audit_write_failed"}'] if check_fails else [b"the answer"])
    async with get_sessionmaker()() as db:
        stored = await db.execute(select(AuditLog.path, AuditLog.status_code, AuditLog.payload))
        return [{"path": p, "status_code": c, **payload} for p, c, payload in stored.all()]
