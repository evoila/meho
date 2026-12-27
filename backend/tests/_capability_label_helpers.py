# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared helpers of the capability label tests."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.operations.typed_register import register_typed_operation

LABEL = "infra.vm.list"


def embedding_service() -> AsyncMock:
    """A service that gives every text the same vector, so meaning ranks nothing."""
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    service.dimension = 384
    return service


def operator(
    tenant_id: uuid.UUID,
    kind: PrincipalKind = PrincipalKind.USER,
    role: TenantRole = TenantRole.OPERATOR,
) -> Operator:
    return Operator(
        sub="svc:label-test",
        name="label test",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=kind,
    )


async def handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {}


async def register(product: str, op_id: str, *, level: str = "safe", **extra: Any) -> None:
    """Register one made-up operation of the connector ``<product>-1.x``."""
    await register_typed_operation(
        product=product,
        version="1.x",
        impl_id=product,
        op_id=op_id,
        handler=handler,
        summary="Fixture operation.",
        description="Fixture operation.",
        parameter_schema={"type": "object", "properties": {}},
        group_key="compute",
        when_to_use="Fixture group.",
        safety_level=level,  # type: ignore[arg-type]
        embedding_service=embedding_service(),
        **extra,
    )
