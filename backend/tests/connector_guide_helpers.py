# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Made-up connectors, targets and guides for the connector guide tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.guides import AppliesTo, Guide
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    EndpointDescriptor,
    OperationGroup,
    ServicePrincipalReadScope,
    Target,
)


async def guide_op_handler(operator: Operator, target: Any, params: dict[str, Any]) -> None:
    """The seeded operations point at this function; it never runs here."""


def guide(
    guide_id: str = "acme.one",
    *applies_to: tuple[str, str],
    body: str = "Do this first.",
    **kw: str,
) -> Guide:
    return Guide(
        id=guide_id,
        title=kw.get("title", f"Title of {guide_id}"),
        when_to_use=kw.get("when_to_use", "Before a change."),
        applies_to=tuple(AppliesTo(c, v) for c, v in applies_to or (("acme", "*"),)),
        operations=("acme.thing.list",),
        body=body,
        source=f"/made-up/{guide_id}.md",
    )


def operator(
    tenant_id: uuid.UUID,
    *,
    profile: str | None = None,
    kind: PrincipalKind = PrincipalKind.USER,
) -> Operator:
    return Operator(
        sub="op-guide",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        mcp_tool_profile=profile,
        principal_kind=kind,
    )


async def set_read_scope(tenant_id: uuid.UUID, entries: list[dict[str, Any]]) -> None:
    """Limit the reads of the service login :func:`operator` makes."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=tenant_id,
                principal_sub="op-guide",
                entries=entries,
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )


def register_class(product: str, version: str, version_range: str | None) -> None:
    """Register a connector class ``<product>-rest-<version>`` with *version_range*."""
    cls = type(
        f"Guide{product.title()}{version.replace('.', '')}",
        (Connector,),
        {
            "product": product,
            "version": version,
            "impl_id": f"{product}-rest",
            "supported_version_range": version_range,
            "__abstractmethods__": frozenset(),
        },
    )
    register_connector_v2(product=product, version=version, impl_id=f"{product}-rest", cls=cls)


async def seed_connector(
    product: str = "acme",
    version: str = "9.0",
    *,
    tenant_id: uuid.UUID | None = None,
    groups: int = 1,
    owner_package: str | None = None,
    handler_ref: str = "tests.connector_guide_helpers.guide_op_handler",
) -> str:
    """Store a connector with one typed operation per group; return its ID."""
    triple = {"product": product, "version": version, "impl_id": f"{product}-rest"}
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        for number in range(groups):
            group_id = uuid.uuid4()
            session.add(
                OperationGroup(
                    id=group_id,
                    tenant_id=tenant_id,
                    group_key=f"group{number:02d}",
                    name=f"Group {number}",
                    when_to_use="Use it. " * 100 if groups > 1 else "Use it.",
                    review_status="enabled",
                    **triple,
                )
            )
            await session.flush()
            session.add(
                EndpointDescriptor(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    op_id=f"{product}.thing{number:02d}.list",
                    source_kind="typed",
                    handler_ref=handler_ref,
                    owner_package=owner_package,
                    summary="List things.",
                    description="List things.",
                    group_id=group_id,
                    tags=[],
                    parameter_schema={"type": "object"},
                    safety_level="safe",
                    requires_approval=False,
                    is_enabled=True,
                    created_at=now,
                    updated_at=now,
                    **triple,
                )
            )
    return f"{product}-rest-{version}"


async def seed_target(
    tenant_id: uuid.UUID,
    version: str | None,
    *,
    product: str = "acme",
    asserted: str | None = None,
    deleted: bool = False,
    probed_product: str | None = None,
) -> uuid.UUID:
    """Store a target whose last probe found *version* (``None``: not known).

    With *probed_product* the probe ran and named that product, even when it
    found no version.
    """
    probed = {"version": version, "product": probed_product or product}
    target_id = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name=f"{product}-{uuid.uuid4().hex[:8]}",
                product=product,
                host="system.example.test",
                version=asserted,
                fingerprint=probed if version or probed_product else None,
                deleted_at=datetime.now(UTC) if deleted else None,
            )
        )
    return target_id
