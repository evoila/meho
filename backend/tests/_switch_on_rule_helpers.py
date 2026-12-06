# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared setup of the tests of "only a person in the web console switches on".

Two connectors with three operations each, all off: ``swon`` is imported by
the tenant (its own rows, a staged group), ``swbi`` is built in only (rows
of the install). Helpers read what is on, the tenant settings, the group
states, the audit rows of the switch writes and the stored approval
requests. :func:`caller` builds each kind of caller, and the ``as_caller``
fixture serves the REST and MCP calls of the app as that caller.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
    OperationGroup,
    TenantOperationSetting,
)
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations.typed_register import register_typed_operation

from ._install_limits_helpers import TENANT

__all__ = [
    "BUILTIN",
    "IMPORT",
    "REFUSED_KINDS",
    "TENANT",
    "as_caller_fixture",
    "caller",
    "enabled",
    "group_states",
    "mcp",
    "requests",
    "set_enabled",
    "setup",
    "switch_writes",
    "tenant_settings",
]

#: A connector the tenant imported: its own rows, staged and off.
IMPORT = "swon-1.x"
#: A built-in connector only: rows shared by the install, off.
BUILTIN = "swbi-1.x"
_OPS = (("vm.list", "safe"), ("vm.restart", "caution"), ("vm.stop", "dangerous"))

#: The audit op ids of the writes that switch on or off.
_SWITCH_WRITES = (
    "meho_connector_edit_op",
    "meho_connector_enable",
    "meho_connector_tenant_setting",
)

#: The kinds of caller that are refused: a person's token used by a tool,
#: a service login, an agent login and a runner.
REFUSED_KINDS = ("personal_agent", "service", "agent", "runner")


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ran": True}


async def _tenant_import(product: str) -> None:
    """Copy the built-in *product* rows into the tenant: a staged group, operations off."""
    async with get_sessionmaker()() as session, session.begin():
        group = (
            await session.execute(
                select(OperationGroup).where(
                    OperationGroup.product == product, OperationGroup.tenant_id.is_(None)
                )
            )
        ).scalar_one()
        copy = OperationGroup(
            tenant_id=TENANT,
            product=product,
            version="1.x",
            impl_id=product,
            group_key=group.group_key,
            name=group.name,
            when_to_use=group.when_to_use,
            review_status="staged",
        )
        session.add(copy)
        await session.flush()
        rows = (
            await session.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.product == product, EndpointDescriptor.tenant_id.is_(None)
                )
            )
        ).scalars()
        for row in list(rows):
            columns = {
                attr.key: getattr(row, attr.key)
                for attr in EndpointDescriptor.__mapper__.column_attrs
                if attr.key not in {"id", "tenant_id", "group_id", "is_enabled"}
            }
            session.add(
                EndpointDescriptor(**columns, tenant_id=TENANT, group_id=copy.id, is_enabled=False)
            )


async def setup(embedding: AsyncMock) -> None:
    """Register the two connectors, every operation off, and the tenant's import of ``swon``."""
    for product in ("swon", "swbi"):
        for name, level in _OPS:
            await register_typed_operation(
                product=product,
                version="1.x",
                impl_id=product,
                op_id=f"{product}.{name}",
                handler=_handler,
                summary="Fixture operation.",
                description="Fixture operation.",
                parameter_schema={"type": "object", "properties": {}},
                group_key="vm",
                when_to_use="Fixture group.",
                safety_level=level,
                embedding_service=embedding,
            )
    await set_enabled(False)
    await _tenant_import("swon")


async def set_enabled(value: bool, *, tenant: uuid.UUID | None = None) -> None:
    """Set every operation of both connectors in *tenant* (``None``: every row) to *value*."""
    stmt = update(EndpointDescriptor).where(EndpointDescriptor.product.in_(("swon", "swbi")))
    if tenant is not None:
        stmt = stmt.where(EndpointDescriptor.tenant_id == tenant)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(stmt.values(is_enabled=value))


async def enabled(product: str, *, tenant: uuid.UUID | None) -> dict[str, bool]:
    """``op_id -> is_enabled`` of *product*'s rows of *tenant* (``None``: the install)."""
    stmt = select(EndpointDescriptor.op_id, EndpointDescriptor.is_enabled).where(
        EndpointDescriptor.product == product,
        EndpointDescriptor.tenant_id.is_(None)
        if tenant is None
        else EndpointDescriptor.tenant_id == tenant,
    )
    async with get_sessionmaker()() as session:
        return dict((await session.execute(stmt)).tuples().all())


async def group_states(product: str) -> dict[uuid.UUID | None, str]:
    """``tenant -> review_status`` of *product*'s groups."""
    stmt = select(OperationGroup.tenant_id, OperationGroup.review_status).where(
        OperationGroup.product == product
    )
    async with get_sessionmaker()() as session:
        return dict((await session.execute(stmt)).tuples().all())


async def tenant_settings() -> dict[str, bool]:
    """``op_id -> enabled`` of every stored tenant setting."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(TenantOperationSetting.op_id, TenantOperationSetting.enabled)
        )
        return dict(rows.tuples().all())


async def switch_writes() -> list[AuditLog]:
    """The audit rows the switch writes themselves wrote."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(select(AuditLog).where(AuditLog.path.in_(_SWITCH_WRITES)))
        return list(rows.scalars())


async def requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars())


def caller(kind: str) -> Operator:
    """An Admin of the tenant: ``person`` (web console) or one of :data:`REFUSED_KINDS`."""
    principal = {
        "person": PrincipalKind.USER,
        "personal_agent": PrincipalKind.USER,
        "service": PrincipalKind.SERVICE,
        "agent": PrincipalKind.AGENT,
        "runner": PrincipalKind.RUNNER,
    }[kind]
    return Operator(
        sub=f"admin-{kind}",
        tenant_id=TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=principal,
        platform_admin=False,
        raw_jwt="header.payload.signature",
        runner_id=uuid.uuid4() if principal is PrincipalKind.RUNNER else None,
        web_session=kind == "person",
        token_checked=kind == "personal_agent",
        scopes=frozenset({MCP_ADMIN_SCOPE}),
        acr="1",
        auth_time=int(time.time()),
    )


@pytest.fixture(name="as_caller")
def as_caller_fixture() -> Iterator[Callable[[Operator], None]]:
    """Serve the next REST and MCP calls of the app as the given caller."""

    def _set(who: Operator) -> None:
        async def _verify() -> Operator:
            return who

        app.dependency_overrides[verify_jwt_and_bind] = _verify
        app.dependency_overrides[verify_mcp_jwt_and_bind] = _verify

    yield _set
    app.dependency_overrides.pop(verify_jwt_and_bind, None)
    app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


def mcp(client: TestClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call the MCP tool *name* through ``POST /mcp``; ``{"error": ...}`` on a refusal."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = client.post("/mcp", json=body)
    if response.status_code != 200:
        return {"error": {"status": response.status_code, "body": response.text}}
    answer = response.json()
    if "error" in answer:
        return {"error": answer["error"]}
    result = answer["result"]
    if result.get("isError"):
        return {"error": result}
    structured = result.get("structuredContent")
    return structured if structured is not None else json.loads(result["content"][0]["text"])
