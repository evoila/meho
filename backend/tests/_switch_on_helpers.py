# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared setup of the switch-on tests.

Two connectors with three operations each (``safe``, ``caution``,
``dangerous``), all off: ``swon`` is imported by the tenant (its own rows,
a staged group), ``swbi`` is built in only (rows of the install). Helpers
read what is on, the tenant settings, the switch audit rows and the
stored approval requests, and sign in the kinds of caller.
"""

from __future__ import annotations

import time
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.policy.switch_on import register_switch_on_operation
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
    OperationGroup,
    TenantOperationSetting,
)
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, mint_csrf_token

from . import _install_limits_helpers as h

__all__ = [
    "BUILTIN",
    "IMPORT",
    "console_post",
    "enabled",
    "headers",
    "login",
    "request",
    "setup",
    "switch_rows",
    "tenant_settings",
    "token",
    "waits",
]

#: A connector the tenant imported: its own rows, staged and off.
IMPORT = "swon-1.x"
#: A built-in connector only: rows shared by the install, off.
BUILTIN = "swbi-1.x"
_OPS = (("vm.list", "safe"), ("vm.restart", "caution"), ("vm.stop", "dangerous"))


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ran": True}


async def _tenant_import(extra_ops: int, tenant: uuid.UUID, product: str) -> None:
    """Copy the built-in *product* rows into the tenant: staged group, operations off.

    *extra_ops* more copies of ``<product>.vm.list`` (``<product>.vm.list.<n>``)
    make a large import.
    """
    async with get_sessionmaker()() as session, session.begin():
        group = (
            await session.execute(
                select(OperationGroup).where(
                    OperationGroup.product == product, OperationGroup.tenant_id.is_(None)
                )
            )
        ).scalar_one()
        copy = OperationGroup(
            tenant_id=tenant,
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
                if attr.key not in {"id", "tenant_id", "group_id", "is_enabled", "op_id"}
            }
            names = [row.op_id]
            if row.op_id == f"{product}.vm.list":
                names += [f"{product}.vm.list.{n:03d}" for n in range(extra_ops)]
            for name in names:
                session.add(
                    EndpointDescriptor(
                        **columns,
                        op_id=name,
                        tenant_id=tenant,
                        group_id=copy.id,
                        is_enabled=False,
                    )
                )


async def setup(
    embedding: AsyncMock,
    *,
    extra_ops: int = 0,
    tenant: uuid.UUID = h.TENANT,
    products: tuple[str, str] = ("swon", "swbi"),
) -> None:
    """Register ``policy.switch_on`` and the two connectors, every operation off.

    *products* names the imported and the built-in connector; *tenant*
    holds the import of the first one. A test with its own names has its
    own connector, group and operation rows.
    """
    await register_switch_on_operation(embedding_service=embedding)
    for product in products:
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
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product.in_(products))
            .values(is_enabled=False)
        )
    await _tenant_import(extra_ops, tenant, products[0])


async def enabled(product: str, *, tenant: uuid.UUID | None) -> dict[str, bool]:
    """``op_id -> is_enabled`` of *product*'s rows of *tenant* (``None``: the install)."""
    async with get_sessionmaker()() as session:
        stmt = select(EndpointDescriptor.op_id, EndpointDescriptor.is_enabled).where(
            EndpointDescriptor.product == product
        )
        stmt = stmt.where(
            EndpointDescriptor.tenant_id.is_(None)
            if tenant is None
            else EndpointDescriptor.tenant_id == tenant
        )
        return dict((await session.execute(stmt)).tuples().all())


async def tenant_settings() -> dict[str, bool]:
    """``op_id -> enabled`` of every stored tenant setting."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(TenantOperationSetting.op_id, TenantOperationSetting.enabled)
        )
        return dict(rows.tuples().all())


async def switch_rows(path: str) -> list[AuditLog]:
    """The audit rows of the switch write *path*, oldest first."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(AuditLog).where(AuditLog.path == path).order_by(AuditLog.occurred_at)
        )
        return list(rows.scalars())


def token(key: Any, *, kind: str = "user", sub: str = "admin-a", **claims: Any) -> str:
    """A token of the tenant with the Admin role; *kind* is the principal kind."""
    claims.setdefault("platform_admin", False)
    return h.token(key, sub=sub, principal_kind=kind, **claims)


def headers(bearer: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bearer}"}


def waits(response: Any, *, ops: int) -> uuid.UUID:
    """The request id of a ``202`` answer that waits for *ops* operations."""
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "awaiting_approval"
    assert body["matched_operations"] == ops
    assert body["changed_operations"] == 0
    request_id = uuid.UUID(body["approval_request_id"])
    assert str(request_id) in body["message"]
    return request_id


def login(sub: str, kind: PrincipalKind, *, role: TenantRole = TenantRole.TENANT_ADMIN) -> Operator:
    """A login of the tenant that is not a person in the web console."""
    return Operator(
        sub=sub,
        tenant_id=h.TENANT,
        tenant_role=role,
        principal_kind=kind,
        platform_admin=False,
        raw_jwt="header.payload.signature",
        runner_id=uuid.uuid4() if kind is PrincipalKind.RUNNER else None,
        token_checked=kind is PrincipalKind.USER,
        acr="1",
        auth_time=int(time.time()),
    )


async def request(request_id: uuid.UUID) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id))
        ).scalar_one()


async def console_post(client: TestClient, key: Any, path: str, *, sub: str) -> Any:
    """POST *path* in the web console as the tenant Admin *sub*, after a fresh sign-in."""
    signed_in = h.token(
        key,
        sub=sub,
        platform_admin=False,
        extra_claims={
            "auth_time": int(time.time()),
            "acr": "1",
            "sid": str(uuid.uuid4()),
            "azp": "meho-web",
        },
    )
    async with get_sessionmaker()() as session, session.begin():
        web = await create_session(
            session,
            operator_sub=sub,
            tenant_id=h.TENANT,
            access_token=signed_in,
            refresh_token="refresh-token",
            lifetime=timedelta(hours=1),
        )
    csrf = mint_csrf_token(str(web.id))
    client.cookies.set(SESSION_COOKIE_NAME, str(web.id))
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    try:
        return client.post(path, headers={CSRF_HEADER_NAME: csrf}, follow_redirects=False)
    finally:
        client.cookies.clear()
