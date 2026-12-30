# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides of pfSense, net, GitHub, Google Cloud, Hetzner Robot, Entra ID and Azure.

``tests/cross/test_connector_guides_catalog.py`` checks the operations that
every shipped guide names. This file checks what these seven guides say about
them: the parameters and answer fields, and which calls wait for approval. It
also checks that each tenant gets the guide with and without a known version.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select, update

from meho_backplane.connectors.guides import Guide
from meho_backplane.connectors.hetzner_robot import ROBOT_CONNECTOR_ID, ROBOT_CORE_OPS
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.mcp.handlers import handle_resources_read
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations import _connector_guides as surface
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations.meta_tools import list_operation_groups
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings
from tests._capability_label_helpers import embedding_service
from tests._robot_vswitch_fixtures import ingest_shipped_spec, make_embedding_service
from tests.connector_guide_helpers import operator, seed_target
from tests.mcp_test_fixtures import (
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a0a0")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")

PFSENSE = "pfsense.firewall.change-rule"
NET = "net.service.find-unreachable"
GITHUB = "gh.branch.change-files"
GCLOUD = "gcloud.bucket.give-access"
HETZNER = "hetzner.vswitch.change-servers"
ENTRA = "entra.app.find-expiring-secrets"
AZURE = "azure.dns.change-record"

#: Connector ID -> its product, its guide, and a version a target may have.
CONNECTORS = {
    "pfsense-ssh-2.7": ("pfsense", PFSENSE, "2.8.1-RELEASE"),
    "net-probe-1.x": ("net", NET, "1.0"),
    "gh-rest-3": ("gh", GITHUB, "2022-11-28"),
    "gcloud-rest-1.0": ("gcloud", GCLOUD, "v1"),
    ROBOT_CONNECTOR_ID: ("hetzner", HETZNER, "2026.04"),
    "entra-graph-1.0": ("entra", ENTRA, "v1.0"),
    "azure-arm-2026.10": ("azure", AZURE, "2026.10"),
}

#: The operations that wait for approval, as the guide text says.
WAITS_FOR_APPROVAL: dict[str, set[str]] = {
    PFSENSE: {"pfsense.config.show", "pfsense.filter.rule.add", "pfsense.filter.rule.delete"},
    NET: set(),
    GITHUB: {"gh.composite.branch_commit_files"},
    GCLOUD: {"gcloud.storage.buckets.access.add", "gcloud.storage.buckets.access.remove"},
    HETZNER: {"POST:/vswitch/{vswitch-id}/server", "DELETE:/vswitch/{vswitch-id}/server"},
    ENTRA: set(),
    AZURE: {"azure.network.dns.recordset.upsert", "azure.network.dns.recordset.delete"},
}

#: MEHO's own tools, and fields and values in their answers.
_MEHO_TOOLS = {
    "denied",
    "preview_hash",
    "preview_operation",
    "redacted_body",
    "resolved_path",
    "result_query",
    "search_operations",
}

#: Names in a guide that no contract of its operations holds.
NAMES_FROM_ELSEWHERE: dict[str, set[str]] = {
    # A system name of a network card, and the first interface of every pfSense
    PFSENSE: {"igb0", "wan"},
    # Two words of a made-up repository name
    GITHUB: {"octo", "web"},
    # The start of a bucket address, and a role of Google Cloud Storage
    GCLOUD: {"gs", "objectViewer"},
    # The word true in truncated: true
    ENTRA: {"true"},
}


@pytest.fixture(autouse=True)
def _clean_state(required_settings_env: None) -> Iterator[None]:  # noqa: F811
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


def _guide(guide_id: str) -> Guide:
    return next(guide for guide in surface.shipped_guides() if guide.id == guide_id)


async def _operations() -> dict[str, EndpointDescriptor]:
    """Every operation MEHO registers at start, and the shipped Robot API spec."""
    await run_typed_op_registrars(embedding_service=embedding_service())
    await ingest_shipped_spec(make_embedding_service())
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    return {row.op_id: row for row in rows if row.tenant_id is None}


async def _ids(connector_id: str, tenant_id: uuid.UUID) -> list[str]:
    """The guide IDs an agent gets from the group listing and from the resource."""
    listed = await list_operation_groups(operator(tenant_id), {"connector_id": connector_id})
    answer = await handle_resources_read(
        operator(tenant_id), {"uri": f"meho://connectors/{connector_id}/guide"}
    )
    guides = json.loads(answer["contents"][0]["text"])["guides"]
    assert listed["agent_guide"]["guides"] == guides
    return [entry["id"] for entry in guides]


@pytest.mark.asyncio
async def test_the_guides_are_right_about_names_and_approval() -> None:
    """A made-up field name sends an agent to a value that is never there."""
    operations = await _operations()
    for guide_id, waits in WAITS_FOR_APPROVAL.items():
        guide = _guide(guide_id)
        rows = [operations[op_id] for op_id in guide.operations]
        assert {row.op_id for row in rows if row.requires_approval} == waits, guide_id
        assert {row.op_id for row in rows if row.safety_level != "safe"} == waits, guide_id
        needs_preview = any(row.safety_level == "destructive" for row in rows)
        assert ("`preview_hash`" in guide.body) == needs_preview, guide_id

        named = {
            name
            for span in re.findall(r"`([^`\n]+)`", guide.body)
            if span not in guide.operations
            for name in re.findall(r"[A-Za-z_]\w+", span)
        }
        contracts = json.dumps(
            [
                (row.description, row.parameter_schema, row.response_schema, row.llm_instructions)
                for row in rows
            ]
            # What the review of the imported Robot operations adds to them.
            + [op.llm_instructions for op in ROBOT_CORE_OPS if op.op_id in guide.operations]
        )
        unknown = named - set(re.findall(r"\w+", contracts)) - _MEHO_TOOLS
        assert unknown == NAMES_FROM_ELSEWHERE.get(guide_id, set()), guide_id


def test_the_hetzner_guide_uses_only_operations_that_meho_switches_on() -> None:
    assert set(_guide(HETZNER).operations) <= {op.op_id for op in ROBOT_CORE_OPS}


@pytest.mark.asyncio
async def test_each_tenant_gets_the_guides_with_and_without_a_known_version() -> None:
    await _operations()
    async with get_sessionmaker()() as session, session.begin():
        # An operator switches the imported Robot groups on after a review.
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.product == "hetzner")
            .values(review_status="enabled")
        )
    for connector_id, (product, guide_id, version) in CONNECTORS.items():
        assert await _ids(connector_id, _TENANT_A) == [guide_id]
        # Tenant A never probed its target. Tenant B knows the version of its own.
        await seed_target(_TENANT_A, None, product=product)
        await seed_target(_TENANT_B, version, product=product)
        for tenant_id in (_TENANT_A, _TENANT_B):
            assert await _ids(connector_id, tenant_id) == [guide_id]
    # A caller that may use one of the connectors gets no guide of the others.
    with connector_limit(frozenset({"entra-graph-1.0"})):
        assert await _ids("entra-graph-1.0", _TENANT_A) == [ENTRA]
        for connector_id in CONNECTORS.keys() - {"entra-graph-1.0"}:
            with pytest.raises(McpInvalidParamsError) as refused:
                await _ids(connector_id, _TENANT_A)
            assert refused.value.data == {"reason": "connector_not_allowed"}
