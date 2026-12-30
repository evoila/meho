# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Made-up imported operations for the visual check of the operation lists.

One connector with long OpenAPI operation ids at each of the four risk levels, one
target that uses it, and one connector with no operations (it shows the import hint).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.db.models import EndpointDescriptor, OperationGroup, Target
from tests._confirmed_facts import confirmed_facts

TARGET = "inventory-of-the-northern-region-01"
WITH_OPERATIONS = "example-rest-1.0"
WITHOUT_OPERATIONS = "customvendor-rest-1.0"
_KEY = {"product": "example", "version": "1.0", "impl_id": "example-rest"}
#: Method, stored level, whether a person confirmed the facts. The last one shows as dangerous.
_OPERATIONS = (
    ("GET", "safe", True),
    ("POST", "caution", True),
    ("PUT", "dangerous", True),
    ("DELETE", "destructive", True),
    ("GET", "safe", False),
)


class _WithOperations(Connector):
    product = "example"
    version = "1.0"
    impl_id = "example-rest"

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:
        raise NotImplementedError


class _WithoutOperations(_WithOperations):
    product = "customvendor"
    impl_id = "customvendor-rest"


def register_connectors() -> None:
    """Register both connectors. The test setup takes them out again."""
    for cls in (_WithOperations, _WithoutOperations):
        register_connector_v2(
            product=cls.product, version=cls.version, impl_id=cls.impl_id, cls=cls
        )


def groups_and_target(tenant_id: uuid.UUID) -> list[OperationGroup | Target]:
    """Three groups, and the target whose page lists their operations."""
    groups = [
        OperationGroup(
            id=uuid.uuid4(),
            tenant_id=None,
            group_key=f"items-{number}",
            name=f"Items of the inventory, part {number}",
            when_to_use="Use this group to read and change the items of the inventory.",
            review_status="enabled",
            **_KEY,
        )
        for number in range(3)
    ]
    target = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=TARGET,
        product="example",
        host="inventory.example.test",
        fingerprint={"version": "1.0"},
    )
    return [*groups, target]


def operations(rows: list[OperationGroup | Target]) -> Iterator[EndpointDescriptor]:
    """Each level in each group. Every second id is longer than a line."""
    for number, group in enumerate(row for row in rows if isinstance(row, OperationGroup)):
        for index, (method, level, confirmed) in enumerate(_OPERATIONS):
            path = f"/api/v1/inventory/{number}/items/{index}/{{item_id}}"
            if index % 2:
                path += "/network-interfaces/{interface_id}/address-ranges/{range_id}" * 2
            yield EndpointDescriptor(
                op_id=f"{method}:{path}",
                source_kind="ingested",
                method=method,
                path=path,
                summary=f"{method} the items of the inventory with all of their network "
                "interfaces, address ranges, owners and the date of the last change",
                description="Items of the inventory.",
                group_id=group.id,
                tags=[],
                parameter_schema={"type": "object"},
                safety_level=level,
                requires_approval=False,
                is_enabled=True,
                **_KEY,
                **(confirmed_facts(method) if confirmed else {}),
            )
