# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only a console value page gets the values of ``reveal_secret``.

A call gets the values only with the mark ``console_value_page``, which the
Operations page, the Vault page and the value page pass, by a person signed
in to the console with no agent acting for them. These tests check:

* a hosted agent run started from the console, and its approval waiter,
  get the fixed sentence and the link, and each call writes one audit row;
* a person asks in the console, a second person approves, and the same
  person fetches with a token over REST (also the command line) or MCP:
  the sentence and the link to the value page, nothing is used up, and the
  try writes one audit row; the value page still gives the value;
* a copied or delegated caller has no way to carry the mark;
* a reveal call without the mark gets the link before every check that
  could refuse it, and writes its row;
* a fetch of a used or expired request gets that state first, with no link;
* the preview says the same as the call, at the same place, in a form the
  REST preview model and the MCP output schema accept.
"""

from __future__ import annotations

import contextvars
import types
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import jsonschema
import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.delegation import actor_delegation, delegated_operator
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.registry import get_tool
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import dispatch, dispatcher, reset_dispatcher_caches
from meho_backplane.operations._errors import result_denied
from meho_backplane.operations.approved_reveal import (
    RevealFetchRefusedError,
    fetch_approved_reveal,
)
from meho_backplane.operations.meta_tools import (
    call_operation,
    call_operation_with_approval,
    preview_operation,
)
from meho_backplane.operations.reveal_in_console import (
    REVEAL_IN_CONSOLE_TEXT,
    gets_console_link,
    value_page_link,
)
from meho_backplane.settings import get_settings
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    PLAIN_OP,
    READ_OP,
    SECRET_VALUE,
    approved_reveal,
    fetch_on_value_page,
    register_plain_read,
    register_vault_read,
)
from tests.mcp_test_fixtures import (
    build_operator,
    isolated_registry,
    post_mcp,
    required_settings_env,
)

#: The autouse fixtures of the MCP tests: a fresh registry and the settings.
_AUTOUSE_FIXTURES = (isolated_registry, required_settings_env)

#: The person, with a token; :data:`_IN_CONSOLE` is the same person in the console.
_PERSON = build_operator(TenantRole.OPERATOR, scopes=frozenset())
_IN_CONSOLE = _PERSON.model_copy(update={"web_session": True})


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The app, with every REST and MCP call made by :data:`_PERSON` with a token."""

    async def _person() -> Operator:
        structlog.contextvars.bind_contextvars(
            operator_sub=_PERSON.sub, tenant_id=str(_PERSON.tenant_id)
        )
        return _PERSON

    app.dependency_overrides[verify_jwt_and_bind] = _person
    app.dependency_overrides[verify_mcp_jwt_and_bind] = _person
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


@pytest.fixture
async def vault_ops(client: TestClient) -> AsyncIterator[None]:
    clear_registry()
    reset_dispatcher_caches()
    await register_vault_read()
    await register_plain_read()
    yield
    clear_registry()
    reset_dispatcher_caches()


def _params(op_id: str) -> dict[str, Any]:
    params: dict[str, Any] = {"path": "app/db"} if op_id == READ_OP else {}
    return {**params, "reveal_secret": True}


async def _dispatch_rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.method == "DISPATCH", AuditLog.path == op_id)
        return list((await session.execute(query)).scalars().all())


async def _all_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(AuditLog))).scalars().all())


async def _rows_since(before: list[AuditLog]) -> list[tuple[str, str]]:
    """``(method, path)`` of every audit row written after *before*."""
    known = {row.id for row in before}
    return sorted((row.method, row.path) for row in await _all_rows() if row.id not in known)


async def _fetch_rows(request_id: UUID) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.path == "approval.reveal")
        rows = (await session.execute(query)).scalars().all()
    return [row for row in rows if row.payload.get("approval_request_id") == str(request_id)]


async def _approval_count() -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(ApprovalRequest)) or 0)


def _assert_link(answer: dict[str, Any], op_id: str) -> None:
    assert answer["status"] == "denied", answer
    assert answer["result"] is None
    assert answer["extras"]["reveal"] == "console_only"
    base = get_settings().backplane_url.rstrip("/")
    assert answer["extras"]["console_link"] == (
        f"{base}/ui/operations?connector_id={CONNECTOR_ID}&op={op_id}"
    )
    assert answer["error"] == f"denied: {REVEAL_IN_CONSOLE_TEXT} {answer['extras']['console_link']}"
    assert SECRET_VALUE not in str(answer)


async def _assert_one_link_row(op_id: str) -> None:
    (row,) = await _dispatch_rows(op_id)
    assert row.payload["result_status"] == "denied"
    assert row.payload["reveal_secret"] is True
    assert row.raw_payload is None


# ---------------------------------------------------------------------------
# A hosted agent run started from the console
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
@pytest.mark.parametrize("op_id", [PLAIN_OP, READ_OP], ids=["at-once", "would-wait"])
async def test_a_hosted_agent_run_started_from_the_console_gets_the_link(op_id: str) -> None:
    """The run's tool call keeps the person's console sign-in, and gets the link."""
    with actor_delegation("agent:planner"):
        answer = await call_operation(
            delegated_operator(_IN_CONSOLE),
            {
                "connector_id": CONNECTOR_ID,
                "op_id": op_id,
                "target": None,
                "params": _params(op_id),
            },
        )

    _assert_link(answer, op_id)
    await _assert_one_link_row(op_id)
    assert await _approval_count() == 0


@pytest.mark.usefixtures("vault_ops")
async def test_the_approval_waiter_of_a_hosted_agent_run_gets_the_link() -> None:
    """The waiter runs the approved call of a run started from the console: the link."""
    with actor_delegation("agent:planner"):
        answer = await call_operation_with_approval(
            delegated_operator(_IN_CONSOLE),
            {
                "connector_id": CONNECTOR_ID,
                "op_id": READ_OP,
                "target": None,
                "params": _params(READ_OP),
            },
        )

    _assert_link(answer, READ_OP)
    await _assert_one_link_row(READ_OP)


# ---------------------------------------------------------------------------
# A request asked in the console and fetched with a token
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
async def test_a_token_fetch_of_a_console_request_gets_the_link_and_uses_up_nothing() -> None:
    """Asked in the console, approved by a second person, fetched with a token: the link."""
    request_id = await approved_reveal(_PERSON)
    before = await _all_rows()

    with pytest.raises(RevealFetchRefusedError) as refused:
        await fetch_approved_reveal(_PERSON, request_id)

    assert refused.value.code == "console_only"
    assert refused.value.message == f"{REVEAL_IN_CONSOLE_TEXT} {value_page_link(request_id)}"
    assert SECRET_VALUE not in str(refused.value)
    # One try, one row: the try row of the fetch, and no run row.
    assert await _rows_since(before) == [("APPROVAL", "approval.reveal")]
    (row,) = await _fetch_rows(request_id)
    assert row.payload["outcome"] == "console_only"
    assert await _dispatch_rows(READ_OP) == []

    # Nothing was used up: the value page still gives the value, once.
    shown = await fetch_on_value_page(_PERSON, request_id)
    assert shown.result is not None
    assert shown.result["data"]["password"] == SECRET_VALUE


@pytest.mark.usefixtures("vault_ops")
async def test_a_rest_fetch_of_a_console_request_writes_one_row_per_try(
    client: TestClient,
) -> None:
    """REST, which the command line calls too: one row per try, no value."""
    request_id = await approved_reveal(_PERSON)
    route = f"/api/v1/approvals/{request_id}/reveal"

    for _ in range(2):
        before = await _all_rows()
        answer = client.post(route)
        assert answer.status_code == 409, answer.text
        link = f"{REVEAL_IN_CONSOLE_TEXT} {value_page_link(request_id)}"
        assert answer.json()["detail"] == f"reveal_console_only: {link}"
        assert SECRET_VALUE not in answer.text
        # The try row, and the record that every REST request writes. No run row.
        assert await _rows_since(before) == [("APPROVAL", "approval.reveal"), ("POST", route)]

    assert [row.payload["outcome"] for row in await _fetch_rows(request_id)] == [
        "console_only",
        "console_only",
    ]


async def _decided_a_day_ago(request_id: UUID) -> None:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        row.decided_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()


@pytest.mark.usefixtures("vault_ops")
@pytest.mark.parametrize(
    ("state", "code"),
    [("used", "reveal_already_used"), ("expired", "reveal_window_passed")],
)
async def test_a_rest_fetch_gets_the_state_of_the_request_first(
    client: TestClient, state: str, code: str
) -> None:
    """A used or expired request: the answer says so, with no link, and claims nothing."""
    request_id = await approved_reveal(_PERSON)
    if state == "used":
        await fetch_on_value_page(_PERSON, request_id)
    else:
        await _decided_a_day_ago(request_id)
    before = await _all_rows()

    answer = client.post(f"/api/v1/approvals/{request_id}/reveal")

    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"].startswith(f"{code}: ")
    assert "/ui/secret-values/" not in answer.text
    assert SECRET_VALUE not in answer.text
    assert await _rows_since(before) == [
        ("APPROVAL", "approval.reveal"),
        ("POST", f"/api/v1/approvals/{request_id}/reveal"),
    ]


@pytest.mark.usefixtures("vault_ops")
async def test_an_mcp_fetch_of_a_console_request_writes_one_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_REVEAL_FETCH", "true")
    get_settings.cache_clear()
    request_id = await approved_reveal(_PERSON)
    before = await _all_rows()

    response = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "call_operation",
                "arguments": {
                    "connector_id": CONNECTOR_ID,
                    "op_id": READ_OP,
                    "approval_request_id": str(request_id),
                },
            },
        },
    )

    body = response.json()["result"]["structuredContent"]
    assert body["extras"]["error_code"] == "reveal_console_only", body
    assert value_page_link(request_id) in body["error"]
    assert SECRET_VALUE not in response.text
    (row,) = await _fetch_rows(request_id)
    assert row.payload["outcome"] == "console_only"
    # The try row, and the record that every MCP tool call writes. No run row.
    assert await _rows_since(before) == [
        ("APPROVAL", "approval.reveal"),
        ("MCP", "/mcp/tools/call/call_operation"),
    ]


# ---------------------------------------------------------------------------
# The mark is never part of a caller
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
async def test_a_copied_or_delegated_caller_has_no_way_to_carry_the_mark() -> None:
    """The mark is an argument of one call: not a field, not a context variable."""
    assert not any("console_value_page" in name for name in Operator.model_fields)
    assert not any("console_value_page" in var.name for var in contextvars.copy_context())

    # A copy of the console caller, without the mark, gets the link.
    copy = _IN_CONSOLE.model_copy(deep=True)
    answer = await dispatch(
        operator=copy,
        connector_id=CONNECTOR_ID,
        op_id=PLAIN_OP,
        target=None,
        params=_params(PLAIN_OP),
    )
    _assert_link(answer.model_dump(mode="json"), PLAIN_OP)

    # An agent that acts for the person gets the link even with the mark.
    with actor_delegation("agent:planner"):
        assert gets_console_link(
            delegated_operator(_IN_CONSOLE), reveal_secret=True, console_value_page=True
        )
    assert gets_console_link(_PERSON, reveal_secret=True, console_value_page=True)
    assert not gets_console_link(_IN_CONSOLE, reveal_secret=True, console_value_page=True)

    # The console caller with the mark gets the value.
    shown = await dispatch(
        operator=_IN_CONSOLE,
        connector_id=CONNECTOR_ID,
        op_id=PLAIN_OP,
        target=None,
        params=_params(PLAIN_OP),
        console_value_page=True,
    )
    assert shown.status == "ok", shown.error
    assert shown.result is not None
    assert shown.result["password"] == SECRET_VALUE


# ---------------------------------------------------------------------------
# The link comes before every check that could refuse the call
# ---------------------------------------------------------------------------


def _refusal(*_args: Any, **kwargs: Any) -> Any:
    return result_denied(READ_OP, "refused by this check", 0.0)


async def _async_refusal(*args: Any, **kwargs: Any) -> Any:
    return _refusal()


def _ingested_licence_read(monkeypatch: pytest.MonkeyPatch) -> None:
    real_lookup = dispatcher.lookup_descriptor

    async def _as_ingested(**kwargs: Any) -> Any:
        descriptor = await real_lookup(**kwargs)
        if descriptor is not None:
            descriptor.source_kind = "ingested"
        return descriptor

    monkeypatch.setattr(dispatcher, "lookup_descriptor", _as_ingested)
    monkeypatch.setattr(dispatcher, "is_license_read", lambda *_args: True)


async def _rate_limited(*_args: Any) -> int:
    return 30


#: Each check that comes after the link, made to refuse the call.
_CHECKS: dict[str, Any] = {
    "licence-read": _ingested_licence_read,
    "target-required": ("descriptor_requires_target", lambda *_args: True),
    "connector-not-allowed": ("refuse_target_connector_not_allowed", _async_refusal),
    "connector-mismatch": ("refuse_target_connector_mismatch", _async_refusal),
    "version-outside-range": ("refuse_version_outside_range", _async_refusal),
    "catalog-choice": ("select_catalog_for_target", _async_refusal),
    "params": None,
    "audit-row": (
        "audit_row_problem",
        lambda **_kwargs: types.SimpleNamespace(field="path", reason="too long"),
    ),
    "rate-limit": ("check_dispatch_rate_limit", _rate_limited),
}


@pytest.mark.usefixtures("vault_ops")
@pytest.mark.parametrize("check", list(_CHECKS))
async def test_the_link_comes_before_the_check_and_writes_its_row(
    check: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    how = _CHECKS[check]
    params: dict[str, Any] = {"path": "app/db"}
    if how is None:
        params["unknown"] = 1
    elif callable(how):
        how(monkeypatch)
    else:
        monkeypatch.setattr(dispatcher, *how)

    # Without reveal_secret the check refuses the call.
    refused = await dispatch(
        operator=_PERSON, connector_id=CONNECTOR_ID, op_id=READ_OP, target=None, params=params
    )
    assert refused.status != "ok", check
    assert "console_link" not in refused.extras
    already = len(await _dispatch_rows(READ_OP))

    # With it, the answer is the link, with its one row.
    answer = await dispatch(
        operator=_PERSON,
        connector_id=CONNECTOR_ID,
        op_id=READ_OP,
        target=None,
        params={**params, "reveal_secret": True},
    )
    _assert_link(answer.model_dump(mode="json"), READ_OP)
    rows = await _dispatch_rows(READ_OP)
    assert len(rows) == already + 1
    newest = max(rows, key=lambda row: row.occurred_at)
    assert newest.payload["reveal_secret"] is True
    assert newest.payload["result_status"] == "denied"


# ---------------------------------------------------------------------------
# The preview says the same as the call
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
@pytest.mark.parametrize("op_id", [READ_OP, PLAIN_OP], ids=["would-wait", "at-once"])
async def test_the_preview_of_a_reveal_without_the_mark_says_the_link(op_id: str) -> None:
    arguments = {"connector_id": CONNECTOR_ID, "op_id": op_id, "target": None}
    preview = await preview_operation(_PERSON, {**arguments, "params": _params(op_id)})
    call = await call_operation(_PERSON, {**arguments, "params": _params(op_id)})

    # The preview answers in the form of a refusal before the wait: an error
    # with the same text and the same extras as the call.
    assert call["status"] == "denied"
    assert preview["status"] == "error"
    assert preview["error"] == call["error"]
    for key in ("reveal", "console_link", "reason_code", "error_code"):
        assert preview["extras"][key] == call["extras"][key]

    # With the mark, the console's preview of the same call says what the call does.
    marked = await preview_operation(
        _IN_CONSOLE, {**arguments, "params": _params(op_id)}, console_value_page=True
    )
    assert "console_link" not in marked.get("extras", {}), marked


@pytest.mark.usefixtures("vault_ops")
async def test_the_preview_link_passes_the_rest_model_and_the_mcp_output_schema(
    client: TestClient,
) -> None:
    arguments = {"connector_id": CONNECTOR_ID, "op_id": READ_OP, "params": _params(READ_OP)}

    rest = client.post("/api/v1/operations/preview", json=arguments)
    mcp = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "preview_operation", "arguments": arguments},
        },
    )

    assert rest.status_code == 200, rest.text
    assert rest.json()["status"] == "error"
    assert rest.json()["extras"]["reveal"] == "console_only"
    structured = mcp.json()["result"]["structuredContent"]
    tool = get_tool("preview_operation")
    assert tool is not None
    jsonschema.validate(structured, tool[0].outputSchema)
    assert structured["extras"]["console_link"] == rest.json()["extras"]["console_link"]


@pytest.mark.usefixtures("vault_ops")
async def test_with_the_target_left_out_preview_and_call_both_give_the_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operation that needs a target: the link comes before ``target_required``."""
    monkeypatch.setattr(dispatcher, "descriptor_requires_target", lambda *_args: True)
    arguments = {"connector_id": CONNECTOR_ID, "op_id": READ_OP, "target": None}

    call = await call_operation(_PERSON, {**arguments, "params": _params(READ_OP)})
    preview = await preview_operation(_PERSON, {**arguments, "params": _params(READ_OP)})
    without_reveal = await preview_operation(_PERSON, {**arguments, "params": {"path": "app/db"}})

    assert call["extras"]["reveal"] == "console_only"
    assert preview["extras"]["reveal"] == "console_only"
    assert preview["error"] == call["error"]
    assert without_reveal["extras"]["error_code"] == "target_required"
