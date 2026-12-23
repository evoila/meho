# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a block text names: an agent name (``agent:<name>``) or a login id.

Each test uses the real app, the real block routes and signed stand-in
tokens. What these tests check:

* An admin blocks ``agent:<name>``. Every token of the agent is refused on
  REST and on MCP: the token in use, a new one, one MEHO never saw, and one
  of a client made again with the same name. An unblock by the name lets
  the token in again.
* A person's token whose client id looks like the agent name is not refused.
* A text that starts with ``agent:`` and names no agent in the admin's
  reach is refused with ``unknown_login``, and no block is stored.
* Every other text is a login id: it is stored, and it is compared with the
  login id only, never with a client id.
* Who may block and unblock.
* The ``unknown_login`` answer matches the published 422 schema.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import jsonschema
import pytest
import respx
from fastapi import HTTPException
from httpx import ASGITransport
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.auth.principal_block import (
    BLOCK_SCOPE_ALL,
    PRINCIPAL_BLOCKED_MESSAGE,
    reset_block_cache,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PrincipalBlock
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt
from meho_backplane.settings import get_settings

from . import _agent_block_paths as p
from ._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mock_discovery_and_jwks,
    public_jwks,
)

pytestmark = pytest.mark.asyncio

_MCP_AUDIENCE = "https://meho.test/mcp"
_ADMIN = "admin-person"
_LOGIN_STORED = (
    "The block is stored. MEHO refuses this login within a few seconds on every MEHO process."
)
_AGENT_STORED = (
    "The block is stored. MEHO refuses this agent within a few seconds on every MEHO process."
)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_block_cache()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_block_cache()


@pytest.fixture
async def world() -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    key = make_rsa_keypair("kid-agent-block")
    await p.seed()
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="https://testserver"
        ) as ac:
            yield ac, key


async def _block_rows() -> list[str]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(PrincipalBlock.sub))).scalars())


async def _on_mcp(token: str) -> int:
    """The status of the MCP token check: 200 when it passes."""
    try:
        await verify_mcp_jwt(f"Bearer {token}", None)
    except HTTPException as exc:
        assert exc.status_code != 403 or PRINCIPAL_BLOCKED_MESSAGE in str(exc.detail)
        return exc.status_code
    return 200


def _admin(key: Any, sub: str = _ADMIN, **kwargs: Any) -> str:
    return p.person_token(key, sub, **kwargs)


# ---------------------------------------------------------------------------
# Every token of the agent
# ---------------------------------------------------------------------------


async def test_block_by_agent_name_refuses_old_and_new_tokens_on_rest_and_mcp(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Rows 1, 4, 5, 6, 18 and 20."""
    ac, key = world
    old = p.agent_token(key)
    old_mcp = p.agent_token(key, audience=_MCP_AUDIENCE)
    assert (await p.read(ac, old)).status_code == 200
    assert await _on_mcp(old_mcp) == 200

    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text
    assert created.json()["agent"] == p.AGENT
    assert created.json()["message"] == _AGENT_STORED

    refused = await p.read(ac, old)
    assert p.is_blocked(refused)
    assert refused.json()["detail"] == (
        "principal_blocked: This login is blocked in MEHO. Ask an admin."
    )
    assert p.is_blocked(await p.read(ac, p.agent_token(key)))
    assert await _on_mcp(old_mcp) == 403
    assert await _on_mcp(p.agent_token(key, audience=_MCP_AUDIENCE)) == 403

    removed = await p.unblock(ac, _admin(key))
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"sub": p.AGENT, "removed": 1}
    assert (await p.read(ac, old)).status_code == 200
    assert await _on_mcp(old_mcp) == 200


@pytest.mark.parametrize(
    "token_kwargs",
    [
        pytest.param({"sub": str(uuid.uuid4())}, id="row-7-token-meho-never-saw"),
        pytest.param({"sub": str(uuid.uuid4())}, id="row-8-client-made-again-new-login-id"),
        pytest.param({"kind": None}, id="row-9-no-principal-kind-claim"),
    ],
)
async def test_block_by_agent_name_refuses_every_token_of_the_agent(
    world: tuple[httpx.AsyncClient, Any], token_kwargs: dict[str, Any]
) -> None:
    ac, key = world
    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text

    refused = await p.read(ac, p.agent_token(key, **token_kwargs))

    assert p.is_blocked(refused)


async def test_block_in_tenant_a_lets_the_agent_work_in_tenant_b(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 16: a tenant admin's block holds in that tenant only."""
    ac, key = world
    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text
    assert created.json()["scope"] == str(p.TENANT_A)

    in_b = await p.read(ac, p.agent_token(key, tenant=p.TENANT_B))

    assert in_b.status_code == 200, in_b.text


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"azp": p.AGENT}, id="row-17-azp-is-the-agent-name"),
        pytest.param(
            {"principal_kind": "user", "preferred_username": f"service-account-{p.AGENT}"},
            id="p7b-user-name-claim-gives-the-agent-name",
        ),
    ],
)
async def test_person_whose_token_carries_the_agent_name_as_client_id_is_let_in(
    world: tuple[httpx.AsyncClient, Any], extra: dict[str, Any]
) -> None:
    ac, key = world
    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text

    person = p.person_token(key, "some-person", role=TenantRole.OPERATOR, extra=extra)
    answer = await p.read(ac, person)

    assert answer.status_code == 200, answer.text


# ---------------------------------------------------------------------------
# Texts that name no agent in reach, and login ids
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("agent:nobody", id="row-26"),
        pytest.param("agent:", id="row-27"),
        pytest.param(f"{p.AGENT} ", id="row-28-trailing-space"),
    ],
)
async def test_agent_name_meho_does_not_know_is_refused_and_not_stored(
    world: tuple[httpx.AsyncClient, Any], text: str
) -> None:
    ac, key = world

    refused = await p.block(ac, _admin(key), text)

    assert refused.status_code == 422
    assert refused.json()["detail"] == [
        {
            "type": "unknown_login",
            "loc": ["body", "sub"],
            "msg": f"MEHO knows no agent with the login name {text}.",
        }
    ]
    assert await _block_rows() == []


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(p.AGENT_SHORT, id="row-29-short-name"),
        pytest.param("nobody-at-all", id="row-30"),
        pytest.param(p.AGENT.upper(), id="row-31-upper-case"),
        pytest.param(f" {p.AGENT}", id="row-32-leading-space"),
        pytest.param("runner:nobody", id="row-33"),
    ],
)
async def test_text_without_the_agent_prefix_is_stored_as_a_login_id(
    world: tuple[httpx.AsyncClient, Any], text: str
) -> None:
    ac, key = world

    created = await p.block(ac, _admin(key), text)

    assert created.status_code == 201, created.text
    assert created.json()["message"] == _LOGIN_STORED
    assert created.json()["agent"] is None
    assert await _block_rows() == [text]


async def test_login_id_block_does_not_match_a_service_with_that_client_id(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 34."""
    ac, key = world
    created = await p.block(ac, _admin(key), "service-x")
    assert created.status_code == 201, created.text

    service = p.agent_token(key, sub=str(uuid.uuid4()), azp="service-x", kind="service")

    assert (await p.read(ac, service)).status_code == 200


async def test_person_login_id_block_refuses_the_person_but_not_a_service_with_that_client_id(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Rows 35 and 36."""
    ac, key = world
    created = await p.block(ac, _admin(key), "svc-y")
    assert created.status_code == 201, created.text

    person = await p.read(ac, p.person_token(key, "svc-y", role=TenantRole.OPERATOR))
    service = await p.read(
        ac, p.agent_token(key, sub=str(uuid.uuid4()), azp="svc-y", kind="service")
    )

    assert p.is_blocked(person)
    assert service.status_code == 200, service.text


@pytest.mark.parametrize(
    "admin",
    [
        pytest.param({"tenant": p.TENANT_A, "platform_admin": True}, id="row-38-39-platform"),
        pytest.param({"tenant": p.TENANT_B}, id="row-40-tenant-admin-b"),
        pytest.param({"tenant": p.TENANT_A}, id="row-41-tenant-admin-a"),
    ],
)
async def test_login_id_equal_to_the_short_name_of_a_revoked_agent_of_tenant_b_is_stored(
    world: tuple[httpx.AsyncClient, Any], admin: dict[str, Any]
) -> None:
    ac, key = world
    shared = f"shared-{uuid.uuid4().hex[:8]}"
    async with get_sessionmaker()() as session:
        session.add(p.agent_row(p.TENANT_B, shared, revoked=True))
        await session.commit()

    created = await p.block(ac, _admin(key, **admin), shared)
    person = p.person_token(key, shared, tenant=admin["tenant"], role=TenantRole.OPERATOR)

    assert created.status_code == 201, created.text
    assert created.json()["agent"] is None
    assert await _block_rows() == [shared]
    assert p.is_blocked(await p.read(ac, person))


# ---------------------------------------------------------------------------
# Who may block
# ---------------------------------------------------------------------------


async def test_tenant_admin_of_b_gets_the_unknown_sentence_for_the_agent_of_a(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 44."""
    ac, key = world

    refused = await p.block(ac, _admin(key, "admin-b", tenant=p.TENANT_B))

    assert refused.status_code == 422
    assert refused.json()["detail"][0]["msg"] == (
        f"MEHO knows no agent with the login name {p.AGENT}."
    )
    assert await _block_rows() == []


async def test_operator_and_agent_cannot_block(world: tuple[httpx.AsyncClient, Any]) -> None:
    """Rows 45 and 46."""
    ac, key = world

    operator = await p.block(ac, p.person_token(key, "op-person", role=TenantRole.OPERATOR))
    agent = await p.block(ac, p.agent_token(key), "someone")

    assert operator.status_code == 403
    assert "insufficient_role" in operator.text
    assert agent.status_code == 403
    assert await _block_rows() == []


async def test_platform_admin_in_tenant_b_blocks_the_agent_of_a_in_every_tenant(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 47."""
    ac, key = world

    created = await p.block(
        ac, _admin(key, "platform-person", tenant=p.TENANT_B, platform_admin=True)
    )

    assert created.status_code == 201, created.text
    assert created.json()["scope"] == BLOCK_SCOPE_ALL
    assert p.is_blocked(await p.read(ac, p.agent_token(key)))


async def test_revoked_agent_can_be_blocked_by_its_name(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 48."""
    ac, key = world
    short = f"gone-{uuid.uuid4().hex[:8]}"
    async with get_sessionmaker()() as session:
        session.add(p.agent_row(p.TENANT_A, short, revoked=True))
        await session.commit()

    created = await p.block(ac, _admin(key), f"agent:{short}")

    assert created.status_code == 201, created.text
    assert created.json()["agent"] == f"agent:{short}"


async def test_blocked_tenant_admin_cannot_block(world: tuple[httpx.AsyncClient, Any]) -> None:
    """Row 49."""
    ac, key = world
    created = await p.block(ac, _admin(key), "second-admin")
    assert created.status_code == 201, created.text

    refused = await p.block(ac, _admin(key, "second-admin"))

    assert p.is_blocked(refused)
    assert await _block_rows() == ["second-admin"]


async def test_admin_cannot_block_the_own_login(world: tuple[httpx.AsyncClient, Any]) -> None:
    """Row 50."""
    ac, key = world

    refused = await p.block(ac, _admin(key), _ADMIN)

    assert refused.status_code == 422
    assert "cannot_block_self" in refused.text


# ---------------------------------------------------------------------------
# Who may unblock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unblocker", "expected"),
    [
        pytest.param({"role": TenantRole.OPERATOR}, 403, id="row-52-operator"),
        pytest.param({"tenant": p.TENANT_B}, 404, id="row-53-tenant-admin-b"),
        pytest.param({}, 200, id="row-56-second-tenant-admin-a"),
        pytest.param({"platform_admin": True}, 200, id="row-58-platform-admin"),
    ],
)
async def test_unblock_of_the_agent_block_by_another_login(
    world: tuple[httpx.AsyncClient, Any], unblocker: dict[str, Any], expected: int
) -> None:
    ac, key = world
    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text

    answer = await p.unblock(ac, _admin(key, "other-person", **unblocker))

    assert answer.status_code == expected, answer.text
    assert await _block_rows() == ([] if expected == 200 else [p.AGENT])


async def test_agent_cannot_unblock(world: tuple[httpx.AsyncClient, Any]) -> None:
    """Row 54."""
    ac, key = world
    created = await p.block(ac, _admin(key))
    assert created.status_code == 201, created.text

    answer = await p.unblock(ac, p.agent_token(key))

    assert answer.status_code == 403
    assert await _block_rows() == [p.AGENT]


async def test_tenant_admin_cannot_unblock_a_block_in_every_tenant(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    """Row 57."""
    ac, key = world
    created = await p.block(ac, _admin(key, "platform-person", platform_admin=True))
    assert created.status_code == 201, created.text

    answer = await p.unblock(ac, _admin(key))

    assert answer.status_code == 404, answer.text
    assert await _block_rows() == [p.AGENT]


# ---------------------------------------------------------------------------
# The answer shapes
# ---------------------------------------------------------------------------


async def test_unknown_login_answer_matches_the_published_422_schema(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    ac, key = world
    spec = app.openapi()
    answer = spec["paths"][p.BLOCK_ROUTE]["post"]["responses"]["422"]
    schema = {**answer["content"]["application/json"]["schema"], "components": spec["components"]}

    unknown = await p.block(ac, _admin(key), "agent:nobody")

    assert unknown.status_code == 422
    assert schema["$ref"] == "#/components/schemas/HTTPValidationError"
    jsonschema.validate(unknown.json(), schema)


async def test_block_list_names_the_agent_of_a_block_by_name(
    world: tuple[httpx.AsyncClient, Any],
) -> None:
    ac, key = world
    for text in (p.AGENT, "person-to-block"):
        created = await p.block(ac, _admin(key), text)
        assert created.status_code == 201, created.text

    listed = await ac.get(p.BLOCK_ROUTE, headers=p.auth(_admin(key)))

    assert listed.status_code == 200, listed.text
    agents = {row["sub"]: row["agent"] for row in listed.json()["blocked"]}
    assert agents == {p.AGENT: p.AGENT, "person-to-block": None}
