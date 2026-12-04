# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A REST answer says ``Cache-Control: no-store`` only when it carries a value (#6273).

``POST /api/v1/approvals/{id}/reveal`` runs nothing: it answers ``409
reveal_console_only`` with the fixed sentence and the link to the value page
in the web console, and uses up nothing. The answers that carry no value
(a refused fetch, the stored run
result, every ``POST /api/v1/operations/call``: with ``reveal_secret`` it
gets a link to the web console) keep their usual headers. A reveal call cannot
run in the background: ``reveal_secret: true`` with ``async: true`` is
refused, and no run starts.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationRun
from meho_backplane.main import app
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.no_store import NO_STORE_HEADERS, answer_scope, mark_answer_holds_secret
from meho_backplane.operations import _validate, reset_dispatcher_caches
from meho_backplane.operations.reveal_in_console import REVEAL_IN_CONSOLE_TEXT, value_page_link
from meho_backplane.settings import get_settings
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    MINT_OP,
    PLAIN_OP,
    SECRET_VALUE,
    approved_reveal,
    fetch_on_value_page,
    register_mint_op,
    register_plain_read,
    register_vault_read,
    run_without_value,
)
from tests.mcp_test_fixtures import OPERATOR_TENANT_ID

_REQUESTER = Operator(
    sub="requester-6273",
    name="Requester",
    email=None,
    raw_jwt="fixture-jwt-not-real",
    tenant_id=OPERATOR_TENANT_ID,
    tenant_role=TenantRole.OPERATOR,
    principal_kind=PrincipalKind.USER,
)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The app, with every REST call made by the person who asked."""

    async def _requester() -> Operator:
        return _REQUESTER

    app.dependency_overrides[verify_jwt_and_bind] = _requester
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)


@pytest.fixture
async def vault_read(client: TestClient) -> AsyncIterator[None]:
    """The ``vault.kv.read`` stand-in, registered after the app started."""
    clear_registry()
    reset_dispatcher_caches()
    await register_vault_read()
    await register_plain_read()
    await register_mint_op()
    yield
    clear_registry()
    reset_dispatcher_caches()


def _says_no_store(response: Any) -> bool:
    return all(response.headers.get(name) == value for name, value in NO_STORE_HEADERS.items())


@pytest.mark.usefixtures("vault_read")
async def test_rest_reveal_gets_the_link_and_uses_up_nothing(client: TestClient) -> None:
    """Each REST fetch gets the link and no value; the value page still gives the value."""
    request_id = await approved_reveal(_REQUESTER)
    link = f"{REVEAL_IN_CONSOLE_TEXT} {value_page_link(request_id)}"

    for _ in range(2):
        answer = client.post(f"/api/v1/approvals/{request_id}/reveal")
        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"] == f"reveal_console_only: {link}"
        assert SECRET_VALUE not in answer.text
        assert not _says_no_store(answer)

    shown = await fetch_on_value_page(_REQUESTER, request_id)
    assert shown.result is not None
    assert shown.result["data"]["password"] == SECRET_VALUE

    stored = client.get(f"/api/v1/approvals/{request_id}/result")
    assert stored.status_code == 200, stored.text
    assert SECRET_VALUE not in stored.text
    assert not _says_no_store(stored)


@pytest.mark.usefixtures("vault_read")
async def test_rest_reveal_of_a_new_credential_shows_no_value(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approved reveal of an operation that makes a new credential gets the link too."""
    # The stand-in takes no store place: the real operation's params check is not under test.
    monkeypatch.delitem(_validate._PARAMS_CHECKS, MINT_OP, raising=False)
    request_id = await approved_reveal(_REQUESTER, None)

    shown = client.post(f"/api/v1/approvals/{request_id}/reveal")
    assert shown.status_code == 409, shown.text
    assert shown.json()["detail"].startswith("reveal_console_only: ")
    assert SECRET_VALUE not in shown.text


@pytest.mark.usefixtures("vault_read")
async def test_rest_reveal_refused_before_approval_keeps_usual_headers(
    client: TestClient,
) -> None:
    """A fetch of an unknown request is refused with no value and no no-store."""
    missing = client.post("/api/v1/approvals/00000000-0000-0000-0000-000000006273/reveal")
    assert missing.status_code == 404, missing.text
    assert not _says_no_store(missing)


@pytest.mark.usefixtures("vault_read")
@pytest.mark.parametrize("how", ["failed", "refused"])
async def test_rest_reveal_run_without_a_value_keeps_usual_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A request whose run would give no value: the REST fetch gets the link, no no-store."""
    request_id = await run_without_value(monkeypatch, _REQUESTER, how)

    answer = client.post(f"/api/v1/approvals/{request_id}/reveal")
    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"].startswith("reveal_console_only: ")
    assert SECRET_VALUE not in answer.text
    assert not _says_no_store(answer)
    assert "pragma" not in answer.headers


@pytest.mark.usefixtures("vault_read")
@pytest.mark.parametrize("reveal", [True, False], ids=["reveal", "no-reveal"])
async def test_rest_call_never_says_no_store(client: TestClient, reveal: bool) -> None:
    """A token call holds no value, so it never says no-store.

    With ``reveal_secret: true`` the call does not run: it gets the link to
    the web console.
    """
    params: dict[str, Any] = {"reveal_secret": True} if reveal else {}
    answer = client.post(
        "/api/v1/operations/call",
        json={"connector_id": CONNECTOR_ID, "op_id": PLAIN_OP, "params": params},
    )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["status"] == ("denied" if reveal else "ok"), answer.text
    assert (body["extras"].get("reveal") == "console_only") is reveal
    assert SECRET_VALUE not in answer.text
    assert not _says_no_store(answer)
    assert "pragma" not in answer.headers


async def _run_count() -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(OperationRun)) or 0)


@pytest.mark.usefixtures("vault_read")
async def test_rest_reveal_call_cannot_run_in_the_background(client: TestClient) -> None:
    """``reveal_secret: true`` with ``async: true`` is refused with a 422; no run starts."""
    before = await _run_count()
    answer = client.post(
        "/api/v1/operations/call",
        json={
            "connector_id": CONNECTOR_ID,
            "op_id": PLAIN_OP,
            "params": {"reveal_secret": True},
            "async": True,
        },
    )
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert detail["error_code"] == "reveal_secret_with_async"
    assert "without `async`" in detail["message"]
    assert SECRET_VALUE not in answer.text
    assert await _run_count() == before


def test_answer_scope_marks_only_inside_and_starts_unset() -> None:
    """A mark outside a scope does nothing; each scope starts unset."""
    mark_answer_holds_secret()
    with answer_scope() as first:
        assert first.holds_secret is False
        mark_answer_holds_secret()
    assert first.holds_secret is True
    with answer_scope() as second:
        assert second.holds_secret is False
