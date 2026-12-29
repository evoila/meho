# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A tool profile also covers the MCP resources.

A resource gives the same data as a tool: ``meho://docs/...`` as
``search_docs``, the tenant feed as ``meho_broadcast_recent``. A session
whose profile has no such tool must not get the data through
``resources/read``. These tests check:

* ``resources/templates/list`` and ``resources/read`` keep to the profile,
  for the built-in profiles and for one with a connector list;
* a refused read runs no handler and writes one 403 audit row that names
  the profile and never the search text of the URI;
* an unknown profile, and a resource that does not name its tools, get
  nothing;
* the tenant checks of a resource still hold under a profile;
* every registered resource names real tools.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.mcp import registry
from meho_backplane.mcp.handlers import (
    handle_resources_list,
    handle_resources_read,
    handle_resources_templates_list,
)
from meho_backplane.mcp.profiles import profile_admits_resource
from meho_backplane.mcp.schemas import INVALID_PARAMS
from meho_backplane.mcp.server import McpInvalidParamsError, McpPermissionDeniedError
from meho_backplane.settings import get_settings
from tests.broadcast_admission_helpers import seed_announcement
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_PROFILES = {
    "k8s": {"tools": "investigate", "connectors": ["kubernetes"]},
    "k8s-ops": {"tools": "operate", "connectors": ["kubernetes"], "read_only": False},
}
#: Every profile of these tests.
_ALL = ("investigate", "operate", *_PROFILES)
_TENANT = OPERATOR_TENANT_ID
#: Fixed, because it is part of the test names: parallel workers must agree.
_ENTRY = "00000000-0000-0000-0000-0000000000e1"
_SECRET_QUERY = "made-up-secret-query"

_FEED = f"meho://tenant/{_TENANT}/feed"
_DOCS = "meho://docs/vmware/chunk-1"
_DOCS_LONG = "meho://docs/vmware/nsx/9.0/chunk-1"
_EVERY_PROFILE = [
    f"meho://tenant/{_TENANT}/info",
    f"meho://tenant/{_TENANT}/conventions/a-rule",
    "meho://kb/an-entry",
    f"meho://kb/id/{_ENTRY}/revisions",
    f"meho://kb/id/{_ENTRY}/revision/{_ENTRY}",
    f"meho://memory/id/{_ENTRY}",
    "meho://memory/user/a-note",
    "meho://retrieve/a%20question",
    "meho://connectors/kubernetes-1.x/guide",
]


@pytest.fixture(autouse=True)
def _profiles_on(
    required_settings_env: None,  # noqa: F811 — the fixture imported above
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(_PROFILES))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(profile: str | None, tenant_id: uuid.UUID = _TENANT) -> Operator:
    return Operator(
        sub="op-profile-resource",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        capabilities=frozenset({"meho-docs", "meho-docs:vmware"}),
        mcp_tool_profile=profile,
    )


async def _read(profile: str | None, uri: str) -> AsyncMock:
    """Read *uri* with a stand-in handler; return it, to see whether it ran."""
    match = registry.get_resource_for_uri(uri)
    assert match is not None, uri
    handler = AsyncMock(return_value={"ran": True})
    with patch(
        "meho_backplane.mcp.handlers.get_resource_for_uri",
        return_value=(match[0], handler, match[2]),
    ):
        await handle_resources_read(_operator(profile), {"uri": uri})
    return handler


async def _refused(profile: str, uri: str) -> McpInvalidParamsError:
    match = registry.get_resource_for_uri(uri)
    assert match is not None, uri
    handler = AsyncMock(return_value={"ran": True})
    with (
        patch(
            "meho_backplane.mcp.handlers.get_resource_for_uri",
            return_value=(match[0], handler, match[2]),
        ),
        pytest.raises(McpInvalidParamsError) as refusal,
    ):
        await handle_resources_read(_operator(profile), {"uri": uri})
    handler.assert_not_awaited()
    return refusal.value


async def _templates(profile: str | None) -> set[str]:
    answer = await handle_resources_templates_list(_operator(profile), None)
    return {row["uriTemplate"] for row in answer["resourceTemplates"]}


@pytest.mark.parametrize(
    ("profile", "uri"),
    [
        ("investigate", _FEED),
        ("k8s", _FEED),
        *[
            (p, u)
            for p in ("investigate", "operate", "k8s", "k8s-ops")
            for u in (_DOCS, _DOCS_LONG)
        ],
    ],
)
@pytest.mark.asyncio
async def test_a_resource_whose_tool_is_not_in_the_profile_is_refused(
    profile: str, uri: str
) -> None:
    error = await _refused(profile, uri)

    assert error.data == {"reason": "not_in_profile", "profile": profile}
    match = registry.get_resource_for_uri(uri)
    assert match is not None
    assert match[0].uriTemplate not in await _templates(profile)


@pytest.mark.parametrize(
    ("profile", "uri"),
    [
        *[(p, u) for p in _ALL for u in _EVERY_PROFILE],
        ("operate", _FEED),
        ("k8s-ops", _FEED),
        *[(None, u) for u in (*_EVERY_PROFILE, _FEED, _DOCS, _DOCS_LONG)],
    ],
)
@pytest.mark.asyncio
async def test_a_resource_whose_tool_is_in_the_profile_is_read(
    profile: str | None, uri: str
) -> None:
    (await _read(profile, uri)).assert_awaited_once()

    match = registry.get_resource_for_uri(uri)
    assert match is not None
    assert match[0].uriTemplate in await _templates(profile)


@pytest.mark.asyncio
async def test_an_unknown_profile_gets_no_resource() -> None:
    """For example a profile that an admin removed while a session was open."""
    assert await _templates("removed") == set()
    assert (await handle_resources_list(_operator("removed"), None))["resources"] == []
    for uri in (*_EVERY_PROFILE, _FEED, _DOCS):
        error = await _refused("removed", uri)
        assert error.data == {"reason": "not_in_profile", "profile": "removed"}


@pytest.mark.asyncio
async def test_resources_list_keeps_the_tenant_info_under_a_profile() -> None:
    answer = await handle_resources_list(_operator("k8s"), None)

    assert f"meho://tenant/{_TENANT}/info" in {row["uri"] for row in answer["resources"]}


def test_a_resource_without_named_tools_is_in_no_profile() -> None:
    assert profile_admits_resource(None, None)
    assert not profile_admits_resource("operate", None)
    assert not profile_admits_resource("k8s", None)
    # All the named tools count, not one of them.
    assert not profile_admits_resource("operate", ("search_memory", "search_docs"))


def test_every_resource_names_real_tools() -> None:
    """A new resource must say which tools give the same data (or an empty tuple)."""
    for template, (definition, _handler) in registry._RESOURCES.items():
        assert definition.profile_tools is not None, template
        for tool in definition.profile_tools:
            assert registry.get_tool(tool) is not None, (template, tool)


async def _rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.operator_sub == "op-profile-resource")
        )
        return list(found.scalars().all())


@pytest.mark.asyncio
async def test_a_refused_read_writes_one_row_without_the_search_text() -> None:
    error = await _refused("removed", f"meho://retrieve/{_SECRET_QUERY}")

    (row,) = await _rows()
    assert row.status_code == 403
    assert row.payload["mcp_profile"] == "removed"
    assert _SECRET_QUERY not in f"{row.path} {json.dumps(row.payload)} {error} {error.data}"


@pytest.mark.asyncio
async def test_the_tenant_check_holds_under_a_profile() -> None:
    """The profile keeps the feed; another tenant's feed is still refused."""
    other = uuid.uuid4()
    await seed_announcement(other, activity="work of the other tenant")

    with pytest.raises(McpPermissionDeniedError) as refusal:
        await handle_resources_read(_operator("operate"), {"uri": f"meho://tenant/{other}/feed"})
    assert "work of the other tenant" not in str(refusal.value)

    own = await handle_resources_read(_operator("operate"), {"uri": _FEED})
    assert "work of the other tenant" not in json.dumps(own)


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
def test_the_url_profile_reaches_the_resources(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _operator_of_client = client_with_operator
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "resources/read",
        "params": {"uri": _FEED},
    }

    assert "result" in post_mcp(client, body).json()
    refused = client.post("/mcp?profile=k8s", json=body).json()

    assert refused["error"]["code"] == INVALID_PARAMS
    assert refused["error"]["data"]["reason"] == "not_in_profile"
