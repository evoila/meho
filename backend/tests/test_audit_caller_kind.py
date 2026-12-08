# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, every audit row of a call names the kind of caller.

Whole-path runs through the real gate, then the test reads the audit row:

* a person in the web console (``POST /ui/operations/call``): ``person``;
* a person's token over REST: ``personal_agent``, the person's ``sub`` and
  the login client in the payload block ``caller``;
* a person's token over MCP: ``personal_agent``, and the block names the
  tool name the MCP client sent in ``initialize``, also with
  ``AUDIT_CLIENT_IDENTITY`` off;
* an agent token and a service token: ``service_agent``;
* a runner token: ``runner``;
* a row under MEHO's own ``system`` name: ``system``
  (``test_audit_rows_are_orm_objects.py`` keeps every row on that path).

The row of an audit query has no ``caller`` block, over REST and over MCP
alike. The row of ``POST /api/v1/approvals/{id}/reveal`` keeps its block.

A waiting request stores the requester's kind in
``proposed_effect["caller_kind"]``, and the approval card names it. The
audit API sends ``caller_kind`` for a row that has one and leaves the field
out for an older row. With the switch off, nothing changes.

``CUSTOM_POLICY`` also turns on the compare of the policy evaluator, and a
page that asks "may this person approve?" starts a write of its result in
the background. The test client here closes its event loop at the end of
each request, and a write cut off in that close can keep the loop from
stopping. The shared test setup drops that write for every test
(``tests/conftest.py``); one test here shows that it reaches this file.

Fixture values are made up.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.caller_record import bind_request_caller, reset_request_caller
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditEventClass, AuditLog
from meho_backplane.main import app as main_app
from meho_backplane.memory.audit import write_internal_audit_row
from meho_backplane.settings import get_settings
from tests._compare_write_helpers import (
    TEST_LIMIT_SECONDS,
    approval_compares,
    slow_compare_write,
)
from tests._oidc_jwt_helpers import make_rsa_keypair, mint_token, public_jwks
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as mock_jwks
from tests.test_ui_operations import (
    _BACKPLANE_URL,
    _TENANT_A,
    _bff_env,
    _client_with_role_and_csrf,
    _csrf_headers,
    _register_recording_gh_connector,
    _seed_gh_target,
    _seed_ingested_op,
    _seed_tenant,
    _wait_for_the_answer,
)

# Both fixtures are autouse. ``_wait_for_the_answer`` lets a console Run end
# inside its own response: the console answers "running" when a run is not
# done after one second, which a busy CI machine can need.
__all__ = ["_bff_env", "_wait_for_the_answer"]

_CONNECTOR = "gh-rest-3"
_TARGET = "gh-prod"
_READ_OP = "GET:/repos/{owner}/{repo}/labels"
_CAUTION_OP = "POST:/repos/{owner}/{repo}/labels"
_PARAMS: dict[str, Any] = {"owner": "example-org", "repo": "example-repo", "body": {}}
_PERSON = "example-person"
_CONSOLE_PERSON = "example-console-person"
_TOOL = "Example Tool"


def _switch(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> None:
    monkeypatch.setenv("CUSTOM_POLICY", "true" if on else "false")
    monkeypatch.delenv("AUDIT_CLIENT_IDENTITY", raising=False)
    get_settings.cache_clear()


def _seed() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_recording_gh_connector()
    _seed_ingested_op(
        tenant_id=None,
        op_id=_READ_OP,
        method="GET",
        path=_READ_OP.split(":", 1)[1],
        safety_level="safe",
    )
    _seed_ingested_op(
        tenant_id=None,
        op_id=_CAUTION_OP,
        method="POST",
        path=_CAUTION_OP.split(":", 1)[1],
        safety_level="caution",
    )
    _seed_gh_target(tenant_id=_TENANT_A)


def _rows(path: str | None = None) -> list[AuditLog]:
    async def _read() -> list[AuditLog]:
        query = select(AuditLog).order_by(AuditLog.occurred_at)
        if path is not None:
            query = query.where(AuditLog.path == path)
        async with get_sessionmaker()() as session:
            return list((await session.execute(query)).scalars().all())

    return asyncio.run(_read())


def _one_row(path: str) -> AuditLog:
    rows = _rows(path)
    assert len(rows) == 1, [(row.path, row.caller_kind) for row in rows]
    return rows[0]


def _requests() -> list[ApprovalRequest]:
    async def _read() -> list[ApprovalRequest]:
        async with get_sessionmaker()() as session:
            return list((await session.execute(select(ApprovalRequest))).scalars().all())

    return asyncio.run(_read())


class _Tokens:
    """Signed tokens for one made-up key, and the calls that send them."""

    def __init__(self) -> None:
        self.key = make_rsa_keypair("kid-audit-caller-kind")
        self.client = TestClient(main_app)

    def token(
        self,
        sub: str,
        *,
        kind: str | None = None,
        azp: str | None = "meho-cli",
        audience: str | None = None,
        runner_id: str | None = None,
        client_id: str | None = None,
    ) -> str:
        claims: dict[str, Any] = {}
        if azp is not None:
            claims["azp"] = azp
        if kind in ("agent", "service"):
            claims["client_id"] = client_id or sub
        elif kind is None:
            # A person's token comes from an interactive sign-in.
            claims["sid"] = "made-up-sign-in-session"
        return mint_token(
            self.key,
            sub=sub,
            tenant_id=str(_TENANT_A),
            tenant_role=TenantRole.OPERATOR.value,
            principal_kind=kind,
            runner_id=runner_id,
            audience=audience,
            extra_claims=claims,
        )

    def send(self, method: str, path: str, token: str, **kwargs: Any) -> Any:
        clear_jwks_cache()  # a console run of the same test signs with another key
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        with respx.mock(assert_all_called=False) as mock:
            mock_jwks(mock, public_jwks(self.key))
            return self.client.request(method, path, headers=headers, **kwargs)

    def call(self, op_id: str, token: str) -> dict[str, Any]:
        body = {"connector_id": _CONNECTOR, "op_id": op_id, "target": _TARGET, "params": _PARAMS}
        response = self.send("POST", "/api/v1/operations/call", token, json=body)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result


@pytest.fixture
def tokens() -> _Tokens:
    return _Tokens()


def _console_run(op_id: str) -> str:
    """Run *op_id* in the web console as a person; return the run status."""
    clear_jwks_cache()
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_CONSOLE_PERSON, role=TenantRole.OPERATOR
    )
    form = {"connector_id": _CONNECTOR, "op_id": op_id, "target": _TARGET, "params": "{}"}
    form["params"] = '{"owner": "example-org", "repo": "example-repo", "body": {}}'
    with mock:
        response = client.post("/ui/operations/call", headers=_csrf_headers(csrf), data=form)
    assert response.status_code == 200, response.text
    status = re.search(r'data-run-status="([a-z_]+)"', response.text)
    assert status is not None, response.text
    return status.group(1)


# ------------------------------------------------------------ the switch on


def test_a_console_call_writes_person(monkeypatch: pytest.MonkeyPatch) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    assert _console_run(_READ_OP) == "ok"

    row = _one_row(_READ_OP)
    assert (row.operator_sub, row.caller_kind) == (_CONSOLE_PERSON, "person")
    assert "caller" not in row.payload


def test_a_person_token_writes_personal_agent_and_the_login_client(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    token = tokens.token(_PERSON, azp="meho-cli")
    assert tokens.call(_READ_OP, token)["status"] == "ok"

    row = _one_row(_READ_OP)
    assert (row.operator_sub, row.caller_kind) == (_PERSON, "personal_agent")
    assert row.payload["caller"] == {"azp": "meho-cli", "tool": None}
    # AUDIT_CLIENT_IDENTITY is off: its own block is not written.
    assert "client" not in row.payload

    # The audit API names the person and the kind.
    answer = tokens.send("GET", f"/api/v1/audit/show/{row.id}", token)
    assert answer.status_code == 200, answer.text
    assert answer.json()["principal_sub"] == _PERSON
    assert answer.json()["caller_kind"] == "personal_agent"


def _mcp(tokens: _Tokens, token: str, body: dict[str, Any], session: str | None = None) -> Any:
    headers = {"Accept": "application/json, text/event-stream"}
    if session is not None:
        headers["Mcp-Session-Id"] = session
    response = tokens.send("POST", "/mcp", token, json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response


def test_an_mcp_call_writes_the_tool_name_the_client_sent(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    monkeypatch.setenv("MCP_RESOURCE_URI", "")
    get_settings.cache_clear()
    _seed()
    token = tokens.token(_PERSON, azp="meho-mcp-code", audience=f"{_BACKPLANE_URL}/mcp")

    opened = _mcp(
        tokens,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": _TOOL + "\u2028", "version": "1.0"},
            },
        },
    )
    session = opened.headers["Mcp-Session-Id"]
    arguments = {"connector_id": _CONNECTOR, "op_id": _READ_OP, "target": _TARGET}
    _mcp(
        tokens,
        token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "call_operation", "arguments": {**arguments, "params": _PARAMS}},
        },
        session=session,
    )

    # The session's first row keeps the name, cleaned like every client text.
    opened_row = _one_row("/mcp/initialize")
    assert opened_row.caller_kind == "personal_agent"
    assert opened_row.payload["caller"] == {"azp": "meho-mcp-code", "tool": _TOOL}
    row = _one_row(_READ_OP)
    assert (row.caller_kind, str(row.agent_session_id)) == ("personal_agent", session)
    assert row.payload["caller"] == {"azp": "meho-mcp-code", "tool": _TOOL}
    assert "client" not in row.payload


@pytest.mark.parametrize("kind", ["agent", "service"])
def test_an_agent_and_a_service_token_write_service_agent(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens, kind: str
) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    tokens.call(_READ_OP, tokens.token(f"{kind}:example", kind=kind))

    rows = [row for row in _rows() if row.operator_sub == f"{kind}:example"]
    assert rows
    assert {row.caller_kind for row in rows} == {"service_agent"}
    assert all("caller" not in row.payload for row in rows)


def test_an_audit_query_row_has_no_caller_block_over_rest_and_mcp(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    monkeypatch.setenv("MCP_RESOURCE_URI", "")
    get_settings.cache_clear()
    _seed()

    answer = tokens.send("POST", "/api/v1/audit/query", tokens.token(_PERSON), json={})
    assert answer.status_code == 200, answer.text
    token = tokens.token(_PERSON, azp="meho-mcp-code", audience=f"{_BACKPLANE_URL}/mcp")
    call = {"name": "query_audit", "arguments": {}}
    _mcp(tokens, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})

    for path in ("/api/v1/audit/query", "/mcp/tools/call/query_audit"):
        row = _one_row(path)
        assert (row.operator_sub, row.caller_kind) == (_PERSON, "personal_agent")
        assert "caller" not in row.payload, path


def test_the_row_of_a_reveal_request_keeps_its_caller_block(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    path = f"/api/v1/approvals/{uuid.uuid4()}/reveal"
    answer = tokens.send("POST", path, tokens.token(_PERSON, azp="meho-cli"))
    assert answer.status_code == 404, answer.text

    row = _one_row(path)
    assert (row.caller_kind, row.payload["op_id"]) == ("personal_agent", "approval.reveal")
    assert row.payload["caller"] == {"azp": "meho-cli", "tool": None}


def test_a_runner_writes_runner(monkeypatch: pytest.MonkeyPatch, tokens: _Tokens) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    token = tokens.token("runner:example", kind="runner", azp=None, runner_id=str(uuid.uuid4()))
    response = tokens.send("GET", "/api/v1/targets", token)
    assert response.status_code == 403, response.text

    rows = [row for row in _rows() if row.operator_sub == "runner:example"]
    assert rows
    assert {row.caller_kind for row in rows} == {"runner"}


def test_a_waiting_request_stores_the_kind_and_the_card_names_it(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()

    result = tokens.call(_CAUTION_OP, tokens.token(_PERSON))
    assert result["status"] == "awaiting_approval"

    (request,) = _requests()
    assert request.proposed_effect["caller_kind"] == "personal_agent"
    assert _one_row("approval.request").caller_kind == "personal_agent"

    # Another approver sees the person named; the person sees "your".
    for approver, line in (
        (_CONSOLE_PERSON, "The personal agent of Alice asked."),
        (_PERSON, "Your personal agent asked."),
    ):
        clear_jwks_cache()
        client, mock, _ = _client_with_role_and_csrf(
            tenant_id=_TENANT_A, operator_sub=approver, role=TenantRole.TENANT_ADMIN
        )
        with mock:
            modal = client.get(f"/ui/approvals/{request.id}")
        assert modal.status_code == 200, modal.text
        assert "data-approval-caller-kind" in modal.text
        assert line in modal.text


def test_the_approvals_list_names_the_kind(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()
    agent = "agent:example"
    tokens.call(_CAUTION_OP, tokens.token(agent, kind="agent", azp=agent))
    assert _requests(), "the agent's call did not wait"

    clear_jwks_cache()
    client, mock, _ = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_CONSOLE_PERSON, role=TenantRole.TENANT_ADMIN
    )
    with mock:
        page = client.get("/ui/approvals", headers={"HX-Request": "true"})
    assert page.status_code == 200, page.text
    assert f"The service agent {agent} asked." in page.text


def test_the_card_names_a_service_agent_by_its_client_id(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()
    # A client-credentials token: the account id as ``sub``, the client as ``azp``.
    account = str(uuid.uuid4())
    token = tokens.token(account, kind="agent", azp="agent:reporter", client_id="agent:reporter")
    result = tokens.call(_CAUTION_OP, token)
    assert result["status"] == "awaiting_approval"

    (request,) = _requests()
    clear_jwks_cache()
    client, mock, _ = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_CONSOLE_PERSON, role=TenantRole.TENANT_ADMIN
    )
    with mock:
        modal = client.get(f"/ui/approvals/{request.id}")
    assert modal.status_code == 200, modal.text
    assert "The service agent agent:reporter asked." in modal.text
    assert f"The service agent {account} asked." not in modal.text


def test_the_card_names_a_service_login_by_its_stored_name(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()
    # A service token: an account id as ``sub``, the client id ``svc-reporter``,
    # and the helper's name claim, which the stored name keeps.
    account = str(uuid.uuid4())
    token = tokens.token(account, kind="service", azp="svc-reporter", client_id="svc-reporter")
    result = tokens.call(_CAUTION_OP, token)
    assert result["status"] == "awaiting_approval"

    (request,) = _requests()
    assert request.principal_act is None
    assert request.principal_name == "Alice"
    assert request.proposed_effect["caller_kind"] == "service_agent"
    clear_jwks_cache()
    client, mock, _ = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_CONSOLE_PERSON, role=TenantRole.TENANT_ADMIN
    )
    with mock:
        modal = client.get(f"/ui/approvals/{request.id}")
    assert modal.status_code == 200, modal.text
    assert "The service agent Alice asked." in modal.text
    assert f"The service agent {account} asked." not in modal.text


@pytest.mark.timeout(TEST_LIMIT_SECONDS, func_only=True)
def test_opening_a_card_without_a_client_block_starts_no_write(
    monkeypatch: pytest.MonkeyPatch, tokens: _Tokens
) -> None:
    _switch(monkeypatch, on=True)
    _seed()
    assert tokens.call(_CAUTION_OP, tokens.token(_PERSON))["status"] == "awaiting_approval"
    (request,) = _requests()
    started = slow_compare_write(monkeypatch)
    compares = approval_compares()

    clear_jwks_cache()
    client, mock, _ = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_CONSOLE_PERSON, role=TenantRole.TENANT_ADMIN
    )
    with mock:
        modal = client.get(f"/ui/approvals/{request.id}")
    assert modal.status_code == 200, modal.text

    # The compare ran, but its write did not start on the request's event
    # loop, which the test client closes right after. Had it started, the
    # slow write would hold that close open past the time limit.
    assert approval_compares() > compares
    assert started == []


# ----------------------------------------------------------- the switch off


# ------------------------------------------------------- MEHO's own rows


async def _system_row(sub: str) -> AuditLog:
    audit_id = await write_internal_audit_row(
        event_class=AuditEventClass.OPERATION_EXECUTION,
        operator_sub=sub,
        tenant_id=_TENANT_A,
        method="INTERNAL",
        path="example.prune",
        status_code=200,
        duration_ms=1.0,
        payload={},
    )
    async with get_sessionmaker()() as session:
        row = await session.get(AuditLog, audit_id)
    assert row is not None
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("sub", ["system", "system:example-retention"])
async def test_a_row_under_a_system_name_writes_system(
    monkeypatch: pytest.MonkeyPatch, sub: str
) -> None:
    _switch(monkeypatch, on=True)
    assert (await _system_row(sub)).caller_kind == "system"
    # A name that only looks like it gets nothing.
    assert (await _system_row("systemic-person")).caller_kind is None


def test_a_row_builds_without_meho_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUSTOM_POLICY", raising=False)
    monkeypatch.delenv("KEYCLOAK_ISSUER_URL", raising=False)
    get_settings.cache_clear()
    try:
        row = AuditLog(operator_sub="op-smoke", method="POST", path="/mcp", status_code=200)
    finally:
        get_settings.cache_clear()
    assert row.caller_kind is None


def test_a_setting_change_of_an_audit_query_keeps_its_caller_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row's action is the setting change; the audit query it names does not decide."""
    _switch(monkeypatch, on=True)
    person = Operator(
        sub="person-token",
        raw_jwt="<test-raw-jwt>",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
        token_checked=True,
        azp="meho-cli",
    )
    bind_request_caller(person)
    try:
        row = AuditLog(
            operator_sub=person.sub,
            method="POST",
            path="meho_connector_tenant_setting",
            status_code=200,
            payload={"op_id": "audit.loose_rows", "tenant_enabled": False},
        )
    finally:
        reset_request_caller()
    assert row.caller_kind == "personal_agent"
    assert row.payload["caller"] == {"azp": "meho-cli", "tool": None}
