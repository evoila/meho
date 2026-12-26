# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared parts of the tests of a block of an agent by its name, through the real routes.

A made-up agent in tenant A (its name is built at run time), signed
stand-in tokens (the Keycloak stand-in answers discovery and keys), and a
typed connector stand-in with a safe read and a caution update. Each
handler call is noted in :data:`ran`.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentPrincipal, Tenant
from meho_backplane.operations import register_typed_operation
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION

from ._oidc_jwt_helpers import mint_token

TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000b6e1")
TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b6e2")
AGENT_SHORT = f"relay-{uuid.uuid4().hex[:8]}"
AGENT = f"agent:{AGENT_SHORT}"
AGENT_SUB = str(uuid.uuid4())
CONNECTOR_ID = "vault-1.x"
READ_OP = "vault.sample.read"
UPDATE_OP = "vault.sample.update"
BLOCK_ROUTE = "/api/v1/principals/blocked"
READ_ROUTE = "/api/v1/connectors"
CALL_ROUTE = "/api/v1/operations/call"

#: Each handler call, as ``(op_id, params)``.
ran: list[tuple[str, dict[str, Any]]] = []


class _Stub(Connector):
    product = "vault"
    version = "1.x"
    impl_id = "vault"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


async def _read(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    ran.append((READ_OP, dict(params)))
    return {"value": "read"}


async def _update(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    ran.append((UPDATE_OP, dict(params)))
    return {"value": "updated"}


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.0] * EMBEDDING_DIMENSION
    service.encode.return_value = [[0.0] * EMBEDDING_DIMENSION]
    service.dimension = EMBEDDING_DIMENSION
    return service


async def register_ops() -> None:
    """Register the connector stand-in with :data:`READ_OP` (safe) and :data:`UPDATE_OP`."""
    register_connector_v2(product="vault", version="", impl_id="", cls=_Stub)
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    for op_id, handler, level in ((READ_OP, _read, "safe"), (UPDATE_OP, _update, "caution")):
        await register_typed_operation(
            product="vault",
            version="1.x",
            impl_id="vault",
            op_id=op_id,
            handler=handler,
            summary=f"Sample {op_id}.",
            description=f"Sample {op_id}.",
            parameter_schema=schema,
            when_to_use=None,
            safety_level=level,  # type: ignore[arg-type]
            embedding_service=_embedding(),
        )


def agent_row(tenant: uuid.UUID, short: str, *, revoked: bool = False) -> AgentPrincipal:
    """The agent ``agent:<short>`` in *tenant*."""
    return AgentPrincipal(
        tenant_id=tenant,
        name=short,
        keycloak_client_id=f"agent:{short}",
        keycloak_internal_id=f"{short}-internal-id",
        owner_sub="owner-person",
        created_by_sub="owner-person",
        revoked=revoked,
    )


async def seed(*, revoked: bool = False) -> None:
    """Both tenants and the agent :data:`AGENT` in tenant A."""
    async with get_sessionmaker()() as session:
        for tenant, slug in ((TENANT_A, "sample-a"), (TENANT_B, "sample-b")):
            if await session.get(Tenant, tenant) is None:
                session.add(Tenant(id=tenant, slug=slug, name=slug))
        await session.flush()
        session.add(agent_row(TENANT_A, AGENT_SHORT, revoked=revoked))
        await session.commit()


def agent_token(
    key: Any,
    *,
    sub: str = AGENT_SUB,
    azp: str = AGENT,
    tenant: uuid.UUID = TENANT_A,
    kind: str | None = "agent",
    audience: str | None = None,
) -> str:
    """A client-credentials token of the agent: the client id is in ``azp`` only."""
    return mint_token(
        key,
        sub=sub,
        name=None,
        email=None,
        tenant_id=str(tenant),
        tenant_role=TenantRole.OPERATOR.value,
        principal_kind=kind,
        audience=audience,
        extra_claims={"azp": azp, "jti": str(uuid.uuid4())},
    )


def person_token(
    key: Any,
    sub: str,
    *,
    tenant: uuid.UUID = TENANT_A,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    platform_admin: bool | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """A person's token with a fresh sign-in."""
    return mint_token(
        key,
        sub=sub,
        tenant_id=str(tenant),
        tenant_role=role.value,
        platform_admin=platform_admin,
        fresh_sign_in=True,
        extra_claims={"azp": "meho-cli", **(extra or {})},
    )


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def is_blocked(response: httpx.Response) -> bool:
    return response.status_code == 403 and "principal_blocked" in response.text


async def block(ac: httpx.AsyncClient, admin: str, sub: str = AGENT) -> httpx.Response:
    return await ac.post(BLOCK_ROUTE, json={"sub": sub, "reason": "stop it"}, headers=auth(admin))


async def unblock(ac: httpx.AsyncClient, admin: str, sub: str = AGENT) -> httpx.Response:
    return await ac.delete(f"{BLOCK_ROUTE}/{sub}", headers=auth(admin))


async def read(ac: httpx.AsyncClient, token: str) -> httpx.Response:
    return await ac.get(READ_ROUTE, headers=auth(token))


async def call(ac: httpx.AsyncClient, token: str, op_id: str = READ_OP) -> httpx.Response:
    body = {"connector_id": CONNECTOR_ID, "op_id": op_id, "params": {"name": "one"}}
    return await ac.post(CALL_ROUTE, json=body, headers=auth(token))
