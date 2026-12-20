# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``query_topology`` gives no answer to a session that may use only some connectors.

The graph links the objects of every connector, so a session whose MCP
profile has a connector list, and a hosted agent run with a ``connectors``
list, are refused for every ``kind`` before any graph read. A session
without a list, or with a built-in profile, gets its answer as before.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.mcp.registry import get_tool
from meho_backplane.mcp.server import McpPermissionDeniedError
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.settings import get_settings
from meho_backplane.topology.query import BoundedClosure, ClosureBudget
from meho_backplane.topology.schemas import TopologyNode
from tests.mcp_test_fixtures import (
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
)

_PROFILES = {"fence-only": {"tools": "investigate", "connectors": ["fence"]}}

#: One call of every ``kind``, with the arguments its schema asks for.
_CALLS: list[dict[str, Any]] = [
    {"kind": "dependents", "target": "made-up-node"},
    {"kind": "dependencies", "target": "made-up-node"},
    {"kind": "path", "from_name": "made-up-a", "to_name": "made-up-b"},
    {"kind": "edges"},
    {"kind": "timeline"},
    {"kind": "diff", "ts1": "2026-01-01T00:00:00+00:00", "ts2": "2026-01-02T00:00:00+00:00"},
    {"kind": "history", "target": "made-up-node"},
    {"kind": "search", "q": "made-up"},
    {"kind": "inspect", "target": "made-up-node"},
    {"kind": "impact", "target": "made-up-node"},
]

#: Every graph read of the tool; a refused call reaches none of them.
_READS = (
    "bounded_closure",
    "find_path",
    "list_edges",
    "query_timeline",
    "query_diff",
    "query_history",
    "search_nodes",
    "inspect_node",
    "analyze_impact",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    monkeypatch.setenv("MCP_PROFILE_CONNECTOR_LISTS", "true")
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(_PROFILES))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(profile: str | None, tenant_id: uuid.UUID | None = None) -> Operator:
    return Operator(
        sub="op-topology-limit",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id or uuid.uuid4(),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        mcp_tool_profile=profile,
    )


async def _query(operator: Operator, arguments: dict[str, Any]) -> dict[str, Any]:
    entry = get_tool("query_topology")
    assert entry is not None
    result: dict[str, Any] = await entry[1](operator, arguments)
    return result


def _graph_reads() -> dict[str, AsyncMock]:
    return {name: AsyncMock(side_effect=AssertionError(name)) for name in _READS}


async def _refused(operator: Operator, arguments: dict[str, Any]) -> McpPermissionDeniedError:
    reads = _graph_reads()
    patches = [patch(f"meho_backplane.mcp.tools.topology.{n}", m) for n, m in reads.items()]
    for p in patches:
        p.start()
    try:
        with pytest.raises(McpPermissionDeniedError) as caught:
            await _query(operator, arguments)
    finally:
        for p in patches:
            p.stop()
    assert all(not mock.await_count for mock in reads.values())
    return caught.value


@pytest.mark.parametrize("arguments", _CALLS, ids=[c["kind"] for c in _CALLS])
@pytest.mark.asyncio
async def test_a_profile_with_a_connector_list_gets_no_answer_for_any_kind(
    arguments: dict[str, Any],
) -> None:
    error = await _refused(_operator("fence-only"), arguments)
    assert error.data == {"reason": "topology_outside_connector_limit"}
    assert "only some connectors" in str(error)
    assert "fence" not in str(error)


@pytest.mark.parametrize("arguments", _CALLS, ids=[c["kind"] for c in _CALLS])
@pytest.mark.asyncio
async def test_a_hosted_agent_run_with_a_connector_list_gets_no_answer_for_any_kind(
    arguments: dict[str, Any],
) -> None:
    with connector_limit(frozenset({"fence-1.0"})):
        error = await _refused(_operator(None), arguments)
    assert error.data == {"reason": "topology_outside_connector_limit"}


@pytest.mark.parametrize("allowed", [frozenset(), frozenset({"fence-1.0", "other-2.0"})])
@pytest.mark.asyncio
async def test_an_empty_or_wide_agent_list_is_still_a_list(allowed: frozenset[str]) -> None:
    with connector_limit(allowed):
        await _refused(_operator("investigate"), _CALLS[0])


@pytest.mark.asyncio
async def test_a_profile_that_is_not_known_gets_no_answer() -> None:
    await _refused(_operator("made-up-profile"), _CALLS[0])


@pytest.mark.parametrize("profile", [None, "investigate", "operate"])
@pytest.mark.asyncio
async def test_a_session_without_a_connector_list_gets_its_answer(profile: str | None) -> None:
    tenant_id = uuid.uuid4()
    root = TopologyNode(
        id=uuid.uuid4(), kind="vm", name="made-up-node", source="auto", depth=0, via_edge_kind=None
    )
    closure = AsyncMock(return_value=BoundedClosure(root, (root,), None, 1, ClosureBudget()))
    with patch("meho_backplane.mcp.tools.topology.bounded_closure", closure):
        answer = await _query(_operator(profile, tenant_id), _CALLS[0])
    assert answer["kind"] == "dependents"
    assert [row["name"] for row in answer["nodes"]] == ["made-up-node"]
    assert closure.await_args is not None
    assert closure.await_args.args[0].tenant_id == tenant_id


@pytest.mark.asyncio
async def test_a_profile_that_is_not_built_in_is_refused_with_the_lists_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_PROFILE_CONNECTOR_LISTS", "false")
    get_settings.cache_clear()
    await _refused(_operator("fence-only"), _CALLS[0])
