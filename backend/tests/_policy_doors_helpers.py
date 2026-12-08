# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Logins and doors for the policy cells that go through every way in.

One made-up signing key per login signs its token; the switch's own token
helper makes it. The helpers make a login for each of the four roles of the
policy plan (Reader, Operator, Admin, Platform Admin) and each kind of
caller:

* ``person``: a person in the web console, with a real console session;
* ``personal_agent``: a person's own token, as the command line and an AI tool use it;
* ``agent_login``: an agent's own login;
* ``service_login``: a service account.

The doors are the real routes of the app: ``POST /api/v1/operations/call``
and ``/preview`` (what the command line sends), MCP ``call_operation`` and
``preview_operation`` over ``POST /mcp``, ``POST /api/v1/policy/explain``
(``meho policy explain``), and the console's ``POST /ui/operations/call`` and
``/ui/operations/preview``. Every door gives one plain answer: ``run``,
``wait`` or ``refuse``. The console preview page shows no run or wait
answer, so that door gives ``shown`` for a preview that is not refused.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Final

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import ApprovalRequest, AuditLog, Tenant
from meho_backplane.main import app as main_app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._hard_to_undo_helpers import TENANT, finish, start
from tests._oidc_jwt_helpers import make_rsa_keypair, mint_token, public_jwks
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as mock_jwks
from tests.test_policy_switch_cells import _SERVICE
from tests.test_policy_switch_cells_routes import _AGENT, _MCP_RESOURCE, _ROLE_CLAIMS, _token

#: The kind of caller the audit row names for each login.
CALLER_KIND: Final[dict[str, str]] = {
    "person": "person",
    "personal_agent": "personal_agent",
    "agent_login": "service_agent",
    "service_login": "service_agent",
}

#: The doors of each login. A person uses the console; explain is a REST route only.
DOORS: Final[dict[str, tuple[str, ...]]] = {
    "person": ("console_call", "console_preview", "rest_explain"),
    "personal_agent": ("rest_call", "rest_preview", "mcp_call", "mcp_preview", "rest_explain"),
    "agent_login": ("rest_call", "rest_preview", "mcp_call", "mcp_preview", "rest_explain"),
    "service_login": ("rest_call", "rest_preview", "mcp_call", "mcp_preview", "rest_explain"),
}

_CALL_STATUS: Final = {"ok": "run", "awaiting_approval": "wait", "denied": "refuse"}
_VERDICT: Final = {"auto-execute": "run", "needs-approval": "wait", "deny": "refuse"}
#: The ``sub`` of each machine login; the switch's token helper uses these.
_SUB: Final = {"agent_login": _AGENT, "service_login": _SERVICE}


def _reset() -> None:
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    reset_engine_for_testing()
    finish()


@contextmanager
def doors_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The sign-in, console and MCP settings of every door; every cache cleared before and after.

    A console run answers in its own response, however slow the machine is.
    """
    start(monkeypatch)
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "-".join(("made", "up")))
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MCP_RESOURCE_URI", _MCP_RESOURCE)
    monkeypatch.setattr("meho_backplane.ui.routes.operations.routes.ANSWER_WAIT_SECONDS", 120.0)
    _reset()
    yield
    _reset()


def seed_tenant() -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            if await session.get(Tenant, TENANT) is None:
                session.add(Tenant(id=TENANT, slug="cells", name="Tenant cells"))

    asyncio.run(_do())


class Doors:
    """One signing key, one app client, and every door for one login."""

    def __init__(self, column: str, role: str) -> None:
        self.column = column
        self.role = role
        self.sub = _SUB.get(column, f"person-{role.lower().replace(' ', '-')}")
        self.key = make_rsa_keypair(f"kid-doors-{uuid.uuid4().hex[:8]}")
        self.client = TestClient(main_app, follow_redirects=False)
        self._csrf: str | None = None

    # -- tokens ----------------------------------------------------------

    def token(self, *, mcp: bool = False) -> str:
        """The login's token, made by the switch's own token helper."""
        machine = self.column in ("agent_login", "service_login")
        return _token(
            self.key,
            "service_agent" if machine else "person",
            self.role,
            mcp=mcp,
            agent=self.column == "agent_login",
        )

    @contextmanager
    def signed_in(self) -> Iterator[None]:
        """The login system's keys answer while the block runs."""
        clear_jwks_cache()
        with respx.mock(assert_all_called=False) as mock:
            mock_jwks(mock, public_jwks(self.key))
            yield

    def _console(self) -> str:
        """A console session of the person; returns the CSRF token."""
        if self._csrf is not None:
            return self._csrf
        access = self.token()

        async def _do() -> uuid.UUID:
            async with get_sessionmaker()() as session, session.begin():
                made = await create_session(
                    session,
                    operator_sub=self.sub,
                    tenant_id=TENANT,
                    access_token=access,
                    refresh_token="-".join(("refresh", "value")),
                    lifetime=timedelta(hours=1),
                )
                return made.id

        session_id = asyncio.run(_do())
        self.client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
        self._csrf = mint_csrf_token(str(session_id))
        self.client.cookies.set(CSRF_COOKIE_NAME, self._csrf)
        return self._csrf

    # -- doors -----------------------------------------------------------

    def _post(self, path: str, body: dict[str, Any], *, mcp: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self.token(mcp=mcp)}"}
        return self.client.post(path, json=body, headers=headers)

    def _mcp(self, tool: str, arguments: dict[str, Any]) -> tuple[int, Any]:
        response = self._post(
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            mcp=True,
        )
        if response.status_code != 200:
            return response.status_code, response.text
        answer = response.json()
        if "error" in answer:
            message = str(answer["error"].get("message", ""))
            # A role refusal of the tool itself: the same as a 403 on REST.
            refused = message.startswith("forbidden") or "Reader" in message
            return (403 if refused else 200), answer
        return 200, answer["result"].get("structuredContent", answer["result"])

    def approve(self, request_id: str) -> int:
        """This login approves the stored request over REST, as an approver; gives the HTTP code."""

        async def _params() -> Any:
            async with get_sessionmaker()() as session:
                request = await session.get(ApprovalRequest, uuid.UUID(request_id))
                assert request is not None
                return request.params

        params = asyncio.run(_params())
        token = mint_token(
            self.key,
            sub=f"approver-{self.role.lower().replace(' ', '-')}",
            tenant_id=str(TENANT),
            fresh_sign_in=True,
            approver=True,
            **_ROLE_CLAIMS[self.role],
        )
        with self.signed_in():
            response = self.client.post(
                f"/api/v1/approvals/{request_id}/approve",
                json={"params": params},
                headers={"Authorization": f"Bearer {token}"},
            )
        return int(response.status_code)

    def ask(self, door: str, body: dict[str, Any], *, extra: dict[str, Any] | None = None) -> str:
        """The plain answer of *door* for the call in *body*; the raw answer on a surprise."""
        with self.signed_in():
            return self._ask(door, body, extra or {})

    def _ask(self, door: str, body: dict[str, Any], extra: dict[str, Any]) -> str:
        if door == "rest_call":
            response = self._post("/api/v1/operations/call", {**body, **extra})
            return _from_call(response.status_code, _json(response))
        if door == "rest_preview":
            response = self._post("/api/v1/operations/preview", body)
            return _from_preview(response.status_code, _json(response))
        if door == "mcp_call":
            return _from_call(*self._mcp("call_operation", {**body, **extra}))
        if door == "mcp_preview":
            return _from_preview(*self._mcp("preview_operation", body))
        if door == "rest_explain":
            question: dict[str, Any] = {
                "connector_id": body["connector_id"],
                "op_id": body["op_id"],
                "me": True,
            }
            if body.get("target") is not None:
                question["target"] = body["target"]
            if self.column == "person":
                question["via"] = "web"
            response = self._post("/api/v1/policy/explain", question)
            return _from_explain(response.status_code, _json(response))
        return self._console_door(door, body, extra)

    def _console_door(self, door: str, body: dict[str, Any], extra: dict[str, Any]) -> str:
        csrf = self._console()
        form = {
            "connector_id": body["connector_id"],
            "op_id": body["op_id"],
            "target": body.get("target") or "",
            "params": json.dumps(body.get("params") or {}),
            **extra,
        }
        headers = {"X-CSRF-Token": csrf, "HX-Request": "true"}
        path = "/ui/operations/call" if door == "console_call" else "/ui/operations/preview"
        response = self.client.post(path, data=form, headers=headers)
        if response.status_code == 403:
            return "refuse"
        if response.status_code != 200:
            return f"http {response.status_code}: {response.text[:300]}"
        if door == "console_call":
            found = re.search(r'data-run-status="([a-z_]+)"', response.text)
            if found is None:
                return f"no status: {response.text[:300]}"
            return _CALL_STATUS.get(found.group(1), found.group(1))
        found = re.search(r'data-preview-status="([a-z_]+)"', response.text)
        status = found.group(1) if found is not None else "none"
        if status in ("ok", "unavailable"):
            # "unavailable": the operation has no literal request to show; nothing is refused.
            return "shown"
        if "insufficient_role" in response.text or status == "denied":
            return "refuse"
        return f"preview {status}: {response.text[:300]}"


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


def _from_call(code: int, answer: Any) -> str:
    if code == 403:
        return "refuse"
    if code != 200 or not isinstance(answer, dict):
        return f"http {code}: {str(answer)[:300]}"
    status = answer.get("status")
    if isinstance(status, str) and status in _CALL_STATUS:
        return _CALL_STATUS[status]
    if status == "error" and (answer.get("extras") or {}).get("error_code") == "connector_error":
        # The gate let the call run; the operation itself failed.
        return "run"
    return f"status {status}: {str(answer)[:300]}"


def _from_preview(code: int, answer: Any) -> str:
    if code == 403:
        return "refuse"
    if code != 200 or not isinstance(answer, dict):
        return f"http {code}: {str(answer)[:300]}"
    verdict = answer.get("policy_verdict")
    if isinstance(verdict, str) and verdict in _VERDICT:
        return _VERDICT[verdict]
    if answer.get("status") == "denied":
        return "refuse"
    return f"preview {answer.get('status')}: {str(answer)[:300]}"


def _from_explain(code: int, answer: Any) -> str:
    if code == 403:
        return "refuse"
    if code != 200 or not isinstance(answer, dict):
        return f"http {code}: {str(answer)[:300]}"
    return str(answer.get("answer"))


def audit_rows(op_id: str) -> list[AuditLog]:
    """The audit rows about *op_id*: a run, a request, a refusal or a preview."""

    async def _read() -> list[AuditLog]:
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(select(AuditLog).order_by(AuditLog.occurred_at))).all()
        return list(rows)

    return [
        row
        for row in asyncio.run(_read())
        if row.path == op_id or (row.payload or {}).get("op_id") == op_id
    ]


def preview_rows() -> list[AuditLog]:
    """The audit rows of preview requests."""

    async def _read() -> list[AuditLog]:
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(select(AuditLog).order_by(AuditLog.occurred_at))).all()
        return [row for row in rows if "preview" in (row.path or "")]

    return asyncio.run(_read())
