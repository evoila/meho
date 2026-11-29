# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console page of the block list and agents: pick an agent, or type a login id.

What these tests check:

* The form offers the agents in the admin's reach to pick.
* A picked agent is blocked: the agent's real token is refused on REST, and
  the list names the agent. The unblock of the confirm page lets the token
  in again.
* A typed short name of an agent is stored as a login id.
* A typed agent name that MEHO does not know is refused with the sentence.
* A picked agent and a typed login id together are refused.
* A typed text with a space at its start or end gets the same answer and
  the same stored rows as on the REST route.
* The page answers 503 when MEHO cannot read the agents of the form.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError

from meho_backplane.auth import principal_block_agents
from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PrincipalBlock
from meho_backplane.main import app as main_app
from meho_backplane.operations import reset_dispatcher_caches
from tests import _agent_block_paths as agent_paths
from tests._oidc_jwt_helpers import mint_token
from tests.test_ui_agent_grants import _TENANT_A, _TENANT_B, _csrf_headers, _make_keypair_and_jwks
from tests.test_ui_principal_blocks import (
    _PAGE,
    _UNBLOCK,
    _block_rows,
    _client,
    _confirmed,
    _shown,
    _tenants,
)
from tests.test_ui_principal_blocks import (
    _blocks_bff_env as _blocks_bff_env,
)

_SHORT = f"page-{uuid.uuid4().hex[:8]}"
_AGENT = f"agent:{_SHORT}"
_OTHER_TENANT_AGENT = f"agent:far-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    clear_registry()
    reset_dispatcher_caches()
    yield
    clear_registry()
    reset_dispatcher_caches()


def _seed_agents() -> None:
    """The agent of tenant A, an agent of tenant B, and the stand-in operations."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(agent_paths.agent_row(_TENANT_A, _SHORT))
            session.add(agent_paths.agent_row(_TENANT_B, _OTHER_TENANT_AGENT.split(":", 1)[1]))
        await agent_paths.register_ops()

    _tenants()
    asyncio.run(_do())


def _agent_token(keys: Any) -> dict[str, str]:
    """The real signed token of the agent, as an Authorization header."""
    token = mint_token(
        keys[0],
        sub=str(uuid.uuid4()),
        name=None,
        email=None,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
        principal_kind="agent",
        extra_claims={"azp": _AGENT, "jti": str(uuid.uuid4())},
    )
    return {"Authorization": f"Bearer {token}"}


def _person_token(keys: Any, sub: str) -> dict[str, str]:
    token = mint_token(
        keys[0], sub=sub, tenant_id=str(_TENANT_A), tenant_role=TenantRole.OPERATOR.value
    )
    return {"Authorization": f"Bearer {token}"}


def test_page_offers_the_agents_in_reach_to_pick() -> None:
    """Row 43."""
    _seed_agents()
    client, mock, _csrf = _client()
    try:
        page = client.get(_PAGE)
    finally:
        mock.stop()
    assert page.status_code == 200, page.text
    assert f'<option value="{_AGENT}">{_AGENT}</option>' in page.text
    assert _OTHER_TENANT_AGENT not in page.text


def test_picked_agent_is_blocked_listed_and_unblocked_on_the_confirm_page() -> None:
    """Rows 21, 22 and 23."""
    _seed_agents()
    keys = _make_keypair_and_jwks()
    client, mock, csrf = _client(keys=keys)
    rest = TestClient(main_app)
    agent = _agent_token(keys)
    try:
        blocked = client.post(
            _PAGE, data={"agent": _AGENT, "reason": "agent revoked"}, headers=_csrf_headers(csrf)
        )
        rows_after_block = _block_rows()
        refused = rest.get(agent_paths.READ_ROUTE, headers=agent)
        listed = client.get(_PAGE)
        confirm = client.post(_UNBLOCK, data={"sub": _AGENT}, headers=_csrf_headers(csrf))
        unblocked = client.post(
            _UNBLOCK, data=_confirmed(_AGENT, _shown(confirm)), headers=_csrf_headers(csrf)
        )
        read_again = rest.get(agent_paths.READ_ROUTE, headers=agent)
    finally:
        mock.stop()
    assert blocked.status_code == 303, blocked.text
    assert [sub for sub, _scope, _reason in rows_after_block] == [_AGENT]
    assert refused.status_code == 403, refused.text
    assert "principal_blocked" in refused.text
    assert f"data-blocked-agent>{_AGENT}</td>" in listed.text
    assert confirm.status_code == 200
    assert unblocked.status_code == 303
    assert read_again.status_code == 200, read_again.text
    assert _block_rows() == []


def test_page_stores_the_typed_short_name_of_an_agent_as_a_login_id() -> None:
    """Row 42."""
    _seed_agents()
    keys = _make_keypair_and_jwks()
    client, mock, csrf = _client(keys=keys)
    rest = TestClient(main_app)
    try:
        blocked = client.post(
            _PAGE, data={"sub": _SHORT, "reason": "left the team"}, headers=_csrf_headers(csrf)
        )
        person = rest.get(agent_paths.READ_ROUTE, headers=_person_token(keys, _SHORT))
        agent = rest.get(agent_paths.READ_ROUTE, headers=_agent_token(keys))
    finally:
        mock.stop()
    assert blocked.status_code == 303, blocked.text
    assert [sub for sub, _scope, _reason in _block_rows()] == [_SHORT]
    assert person.status_code == 403, person.text
    assert agent.status_code == 200, agent.text


@pytest.mark.parametrize(
    ("form", "sentence"),
    [
        pytest.param(
            {"sub": "agent:nobody"},
            "MEHO knows no agent with the login name agent:nobody.",
            id="typed-unknown-agent",
        ),
        pytest.param(
            {"agent": _OTHER_TENANT_AGENT},
            f"MEHO knows no agent with the login name {_OTHER_TENANT_AGENT}.",
            id="picked-agent-of-another-tenant",
        ),
        pytest.param(
            {"agent": _AGENT, "sub": "someone"},
            "Pick an agent or type a login id, not both.",
            id="both",
        ),
        pytest.param({"agent": "someone"}, "Pick an agent from the list.", id="not-an-agent"),
    ],
)
def test_page_refuses_a_form_that_names_no_agent_in_reach(
    form: dict[str, str], sentence: str
) -> None:
    _seed_agents()
    client, mock, csrf = _client()
    try:
        response = client.post(_PAGE, data={**form, "reason": "check"}, headers=_csrf_headers(csrf))
    finally:
        mock.stop()
    assert response.status_code == 422
    assert sentence in response.text
    assert _block_rows() == []


def _clear_blocks() -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(delete(PrincipalBlock))

    asyncio.run(_do())


@pytest.mark.parametrize(
    ("typed", "refused"),
    [
        pytest.param(f"{_AGENT} ", True, id="agent-name-space-at-end"),
        pytest.param(f" {_AGENT}", False, id="agent-name-space-at-start"),
        pytest.param("left-team ", False, id="login-id-space-at-end"),
        pytest.param(" left-team", False, id="login-id-space-at-start"),
    ],
)
def test_page_takes_the_typed_text_as_typed_like_the_rest_route(typed: str, refused: bool) -> None:
    _seed_agents()
    client, mock, csrf = _client()
    rest = {"Authorization": f"Bearer {client.token}"}
    try:
        console = client.post(
            _PAGE, data={"sub": typed, "reason": "check"}, headers=_csrf_headers(csrf)
        )
        console_rows = _block_rows()
        _clear_blocks()
        api = client.post(
            "/api/v1/principals/blocked", json={"sub": typed, "reason": "check"}, headers=rest
        )
        api_rows = _block_rows()
    finally:
        mock.stop()
    if refused:
        assert console.status_code == 422, console.text
        assert api.status_code == 422, api.text
        assert api.json()["detail"][0]["type"] == "unknown_login"
        assert f"MEHO knows no agent with the login name {typed}." in console.text
        assert console_rows == api_rows == []
    else:
        assert console.status_code == 303, console.text
        assert api.status_code == 201, api.text
        assert console_rows == api_rows == [(typed, str(_TENANT_A), "check")]


def test_page_answers_503_when_the_agents_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_agents()

    class _DatabaseDown:
        async def __aenter__(self) -> Any:
            raise OperationalError("SELECT", {}, Exception("database is down"))

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    client, mock, _csrf = _client()
    monkeypatch.setattr(principal_block_agents, "get_sessionmaker", lambda: _DatabaseDown)
    try:
        page = client.get(_PAGE)
    finally:
        mock.stop()
    assert page.status_code == 503, page.text
    assert page.json()["detail"] == "principal_block_check_unavailable"
