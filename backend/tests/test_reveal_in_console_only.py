# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A token call with ``reveal_secret`` gets a link to the web console, never a value.

MEHO shows secret values only in the web console. These tests check, on
REST ``POST /api/v1/operations/call`` and on MCP ``call_operation``:

* a person's call with ``reveal_secret: true`` does not run and makes no
  approval request, at a level that would run at once and at one that
  would wait. The answer has no value, the fixed sentence and the link;
* the link opens the console's Operations page with the connector, the
  operation and the target filled in, and holds no parameter value;
* the answer does not say ``Cache-Control: no-store``: it holds no value;
* each such call writes one audit row, with no value, and no link leaves
  when that row cannot be written;
* a call that changes its target for this one call (a per-call ``fqdn``)
  gets the plain address of the Operations page, never a link to another
  system than the call named;
* at the per-minute limit, the preview and the call give the same link;
* the fixed sentence has one home, and no copy of the old text is left;
* no agent-facing text says "sees the value" outside the value-page texts;
* a call without ``reveal_secret`` returns the same body as before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, Target
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import _audit, dispatch_limits, dispatcher, reset_dispatcher_caches
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.operations.reveal_in_console import REVEAL_IN_CONSOLE_TEXT
from meho_backplane.settings import get_settings
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    PLAIN_OP,
    READ_OP,
    SECRET_VALUE,
    register_plain_read,
    register_vault_read,
)
from tests.mcp_test_fixtures import (
    build_operator,
    isolated_registry,  # noqa: F401 -- pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 -- pytest-discovered autouse fixture
)

#: A person with a token, on the default MCP working surface.
_PERSON = build_operator(TenantRole.OPERATOR, scopes=frozenset())

#: ``vault.kv.read`` with ``reveal_secret`` would wait for approval; the
#: plain read would run at once.
_LEVELS = pytest.mark.parametrize("op_id", [READ_OP, PLAIN_OP], ids=["would-wait", "at-once"])


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The app, with every REST and MCP call made by :data:`_PERSON`."""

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


def _params(op_id: str, *, reveal: bool) -> dict[str, Any]:
    params: dict[str, Any] = {"path": "app/db"} if op_id == READ_OP else {}
    if reveal:
        params["reveal_secret"] = True
    return params


def _rest_call(client: TestClient, op_id: str, *, reveal: bool) -> Any:
    return client.post(
        "/api/v1/operations/call",
        json={
            "connector_id": CONNECTOR_ID,
            "op_id": op_id,
            "params": _params(op_id, reveal=reveal),
        },
    )


def _mcp_call(client: TestClient, op_id: str, *, reveal: bool, target: Any = None) -> Any:
    arguments: dict[str, Any] = {
        "connector_id": CONNECTOR_ID,
        "op_id": op_id,
        "params": _params(op_id, reveal=reveal),
    }
    if target is not None:
        arguments["target"] = target
    return post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "call_operation", "arguments": arguments},
        },
    )


async def _count(model: type[Any]) -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _audit_rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.method == "DISPATCH", AuditLog.path == op_id)
        return list((await session.execute(query)).scalars().all())


def _assert_link_answer(response: Any, body: dict[str, Any], op_id: str) -> None:
    assert body["status"] == "denied", body
    assert body["result"] is None
    link = body["extras"]["console_link"]
    base = get_settings().backplane_url.rstrip("/")
    assert link == f"{base}/ui/operations?connector_id={CONNECTOR_ID}&op={op_id}"
    assert body["extras"]["reveal"] == "console_only"
    assert body["error"] == f"denied: {REVEAL_IN_CONSOLE_TEXT} {link}"
    assert "app/db" not in link
    assert SECRET_VALUE not in response.text
    assert response.headers.get("cache-control") != "no-store"
    assert "pragma" not in response.headers


async def _assert_ran_nothing(op_id: str) -> None:
    assert await _count(ApprovalRequest) == 0
    (row,) = await _audit_rows(op_id)
    assert row.payload["result_status"] == "denied"
    assert row.payload["reveal_secret"] is True
    assert row.raw_payload is None


@_LEVELS
@pytest.mark.usefixtures("vault_ops")
async def test_rest_reveal_gets_the_link_and_runs_nothing(client: TestClient, op_id: str) -> None:
    response = _rest_call(client, op_id, reveal=True)

    assert response.status_code == 200, response.text
    _assert_link_answer(response, response.json(), op_id)
    await _assert_ran_nothing(op_id)


@_LEVELS
@pytest.mark.usefixtures("vault_ops")
async def test_mcp_reveal_gets_the_same_answer(client: TestClient, op_id: str) -> None:
    rest = _rest_call(client, op_id, reveal=True).json()
    response = _mcp_call(client, op_id, reveal=True)

    assert response.status_code == 200, response.text
    body = response.json()["result"]["structuredContent"]
    _assert_link_answer(response, body, op_id)
    for key in ("status", "result", "error"):
        assert body[key] == rest[key]
    for key in ("reveal", "console_link", "reason_code", "error_code"):
        assert body["extras"][key] == rest["extras"][key]
    # One row per call: the REST call and the MCP call.
    assert len(await _audit_rows(op_id)) == 2


@pytest.mark.usefixtures("vault_ops")
async def test_a_call_without_reveal_returns_the_same_body_as_before(client: TestClient) -> None:
    """The same fields, the placeholder for each value, no link and no sentence."""
    rest = _rest_call(client, READ_OP, reveal=False)
    mcp = _mcp_call(client, READ_OP, reveal=False)

    assert rest.status_code == 200, rest.text
    body = rest.json()
    assert body["status"] == "ok", body
    hidden = "[REDACTED:secret_value]"
    assert body["result"] == {"data": {"password": hidden, "username": hidden}, "version": 1}
    assert "console_link" not in body["extras"]
    assert "reveal" not in body["extras"]
    assert REVEAL_IN_CONSOLE_TEXT not in rest.text
    assert mcp.json()["result"]["structuredContent"]["result"] == body["result"]
    assert await _count(ApprovalRequest) == 0


# ---------------------------------------------------------------------------
# No link leaves before its audit row is committed
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
async def test_no_link_leaves_when_its_audit_row_cannot_be_written(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _insert_fails(**_kwargs: Any) -> None:
        raise RuntimeError("the audit insert failed")

    monkeypatch.setattr(_audit, "write_audit_row", _insert_fails)
    response = _rest_call(client, READ_OP, reveal=True)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "error", body
    assert body["audit_id"] is None
    assert body["error"] == (
        "audit_commit_failed: MEHO could not save the audit record of this call. "
        "The operation did not run. Call again later."
    )
    extras = body["extras"]
    assert extras["error_code"] == "audit_commit_failed"
    assert extras["execution_outcome"] == "not_started"
    assert extras["retry"] is True
    assert "console_link" not in extras
    assert "/ui/operations" not in response.text
    assert REVEAL_IN_CONSOLE_TEXT not in response.text
    assert SECRET_VALUE not in response.text
    assert await _count(ApprovalRequest) == 0


# ---------------------------------------------------------------------------
# The link never leads to another system than the call named
# ---------------------------------------------------------------------------

_TARGET_NAME = "vault-reveal-link"
_STORED_FQDN = "vault-a.reveal.test"
_OTHER_FQDN = "vault-b.reveal.test"


async def _seed_target() -> None:
    async with get_sessionmaker()() as session:
        session.add(
            Target(
                tenant_id=_PERSON.tenant_id,
                name=_TARGET_NAME,
                aliases=[],
                product="vault",
                host="vault.test",
                port=8200,
                fqdn=_STORED_FQDN,
                secret_ref=None,
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": "1.15"},
                notes="seeded by test_reveal_in_console_only",
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    ("target", "full_link"),
    [
        (_TARGET_NAME, True),
        ({"name": _TARGET_NAME, "fqdn": _STORED_FQDN}, True),
        ({"name": _TARGET_NAME, "fqdn": _OTHER_FQDN}, False),
    ],
    ids=["name-only", "override-equal-to-stored", "override-differs"],
)
@pytest.mark.usefixtures("vault_ops")
async def test_a_target_override_gets_the_plain_operations_address(
    client: TestClient, target: Any, full_link: bool
) -> None:
    """The console form carries only the name: a changed target gets no operation and no target."""
    await _seed_target()

    response = _mcp_call(client, READ_OP, reveal=True, target=target)

    assert response.status_code == 200, response.text
    body = response.json()["result"]["structuredContent"]
    assert body["status"] == "denied", body
    base = get_settings().backplane_url.rstrip("/")
    if full_link:
        expected = (
            f"{base}/ui/operations?connector_id={CONNECTOR_ID}&op={READ_OP}&target={_TARGET_NAME}"
        )
    else:
        expected = f"{base}/ui/operations"
    assert body["extras"]["console_link"] == expected
    assert body["error"] == f"denied: {REVEAL_IN_CONSOLE_TEXT} {expected}"
    assert _OTHER_FQDN not in body["extras"]["console_link"]


# ---------------------------------------------------------------------------
# At the per-minute limit, the preview and the call give the same answer
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("vault_ops")
async def test_at_the_rate_limit_preview_and_call_give_the_same_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _over_the_limit(*_args: Any) -> int:
        return 30

    monkeypatch.setattr(dispatch_limits, "check_dispatch_rate_limit", _over_the_limit)
    monkeypatch.setattr(dispatcher, "check_dispatch_rate_limit", _over_the_limit)
    arguments = {"connector_id": CONNECTOR_ID, "op_id": READ_OP, "target": None}
    reveal = {**arguments, "params": _params(READ_OP, reveal=True)}
    plain = {**arguments, "params": _params(READ_OP, reveal=False)}

    call = await call_operation(_PERSON, reveal)
    preview = await preview_operation(_PERSON, reveal)

    assert call["extras"]["reveal"] == "console_only"
    assert preview["extras"]["reveal"] == "console_only"
    assert preview["error"] == call["error"]
    assert preview["extras"]["console_link"] == call["extras"]["console_link"]
    # Without ``reveal_secret`` both still stop at the limit.
    assert (await preview_operation(_PERSON, plain))["status"] == "rate_limited"
    assert (await call_operation(_PERSON, plain))["status"] == "rate_limited"


# ---------------------------------------------------------------------------
# One fixed sentence, true for every operation
# ---------------------------------------------------------------------------

#: The old sentence, which named a read. Built from parts so this file does
#: not hold a copy of it.
_OLD_TEXT = " ".join(["runs the read there", "and sees the value"])
_REPO = Path(__file__).resolve().parents[2]


def _words(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8", errors="ignore").split())


def test_the_fixed_sentence_is_true_for_every_operation_and_has_one_home() -> None:
    assert REVEAL_IN_CONSOLE_TEXT == (
        "MEHO shows secret values only in the web console. "
        "A person opens this link and goes on there:"
    )
    #: A piece of the sentence that fits on one source line.
    sentence_tail = "goes on there"
    old_copies: list[str] = []
    code_copies: list[str] = []
    for folder in ("backend/src", "backend/tests", "docs", "docs-site", "cli"):
        for path in sorted((_REPO / folder).rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".md", ".go", ".json", ".html"}:
                continue
            text = _words(path)
            if _OLD_TEXT in text:
                old_copies.append(str(path.relative_to(_REPO)))
            if folder == "backend/src" and sentence_tail in text:
                code_copies.append(str(path.relative_to(_REPO)))
    assert old_copies == []
    assert code_copies == ["backend/src/meho_backplane/operations/reveal_in_console.py"]


#: The value-page texts: an approved request's value page shows the value, so
#: "sees the value" is true there. No other agent-facing text may say it.
_VALUE_PAGE_TEXTS = [
    "backend/src/meho_backplane/api/v1/approval_reveal.py",
    "backend/src/meho_backplane/mcp/tools/_call_operation_reveal.py",
]


def test_no_agent_facing_text_says_sees_the_value_outside_the_value_page_texts() -> None:
    """A link answer is true for every operation, also a write that shows no value."""
    found = sorted(
        str(path.relative_to(_REPO))
        for path in (_REPO / "backend/src/meho_backplane").rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".html", ".md", ".json", ".txt"}
        and "sees the value" in _words(path)
    )
    assert found == _VALUE_PAGE_TEXTS
