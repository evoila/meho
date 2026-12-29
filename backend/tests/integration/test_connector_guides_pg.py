# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""PostgreSQL proof that each tenant gets the guide for its own versions.

The unit suite (``tests/test_connector_guide_surface.py``) runs on SQLite.
This test runs the same reads on a real cluster: the versions out of the
``jsonb`` fingerprint, the second connector a guide names, and the tenant scope.
PostgreSQL also refuses a NUL character in a text, which SQLite takes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup, Target, Tenant
from meho_backplane.mcp.resources.connector_guide import _connector_guide_handler
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations import _connector_guides as surface
from meho_backplane.operations.meta_tools import list_operation_groups
from tests.connector_guide_helpers import (
    guide,
    operator,
    register_class,
    seed_connector,
    seed_target,
)

from .conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_PRODUCTS = ("guidea", "guideb")


@pytest.fixture
async def tenants(pg_engine: None) -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    """Two tenants; everything the test stores is removed after."""
    first, second = uuid.uuid4(), uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        for tenant_id in (first, second):
            session.add(Tenant(id=tenant_id, slug=f"guide-{tenant_id.hex[:8]}", name="Guide"))
    yield first, second
    async with get_sessionmaker()() as session, session.begin():
        for model in (Target, EndpointDescriptor, OperationGroup):
            await session.execute(delete(model).where(model.product.in_(_PRODUCTS)))
        await session.execute(delete(Tenant).where(Tenant.id.in_((first, second))))


async def test_each_tenant_gets_the_guide_for_its_own_versions(
    tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tenants
    shipped = (
        guide("guidea.both", ("guidea", "*"), ("guideb", ">=2.0")),
        guide("guidea.new", ("guidea", ">=9.1")),
        guide("guidea.old", ("guidea", "<9.1")),
    )
    monkeypatch.setattr(surface, "shipped_guides", lambda: shipped)
    register_class("guidea", "9.x", ">=9.0,<10.0")
    connector_id = await seed_connector("guidea", "9.x")
    await seed_connector("guideb", "2.1", tenant_id=second)
    await seed_target(first, "9.0", product="guidea")
    await seed_target(second, "9.5", product="guidea")

    expected = {first: ["guidea.old"], second: ["guidea.both", "guidea.new"]}
    for tenant_id, ids in expected.items():
        who = operator(tenant_id)
        listed = await list_operation_groups(who, {"connector_id": connector_id})
        read = await _connector_guide_handler(who, {"connector_id": connector_id})
        assert [entry["id"] for entry in listed["agent_guide"]["guides"]] == ids
        assert json.loads(json.dumps(read["guides"])) == listed["agent_guide"]["guides"]


async def test_a_nul_character_in_the_connector_id_is_an_unknown_connector(
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    with pytest.raises(McpInvalidParamsError) as refused:
        await _connector_guide_handler(operator(tenants[0]), {"connector_id": "guidea-rest-9.x%00"})
    assert refused.value.data == {"reason": "unknown_connector"}
