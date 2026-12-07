# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``list_targets`` shows the high risk mark of each target, and who set it.

An agent reads the mark only while the switch ``AGENT_TARGET_HIGH_RISK`` is
on. With the switch off, the answer is as before. The near-miss rows of a
``no_target`` answer follow the same switch.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import AuthModel
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.db.models import Tenant
from meho_backplane.mcp.registry import get_tool, tool_for_settings
from meho_backplane.settings import get_settings
from meho_backplane.targets.resolver import AmbiguousTargetError, TargetNotFoundError
from meho_backplane.targets.schemas import Target, TargetSummary
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    build_operator,
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)


async def _seed(tenant_id: UUID, *targets: dict[str, Any]) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug="op-tenant", name="op-tenant"))
        for fields in targets:
            session.add(
                TargetORM(
                    tenant_id=tenant_id, aliases=[], auth_model="shared_service_account", **fields
                )
            )


_TARGETS = (
    {"name": "store", "product": "vault", "host": "vault.example"},
    {
        "name": "cluster",
        "product": "k8s",
        "host": "k8s.example",
        "high_risk": True,
        "high_risk_source": "admin",
    },
    {"name": "web", "product": "linux", "host": "web.example"},
    {"name": "login", "product": "keycloak", "host": "kc.example"},
    {
        "name": "lowered",
        "product": "keycloak",
        "host": "kc2.example",
        "high_risk": False,
        "high_risk_source": "admin",
    },
)


def _list(client: TestClient) -> list[dict[str, Any]]:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_targets", "arguments": {}},
        },
    )
    targets: list[dict[str, Any]] = json.loads(response.json()["result"]["content"][0]["text"])[
        "targets"
    ]
    return targets


def _switch(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setenv("AGENT_TARGET_HIGH_RISK", "true" if on else "false")
    get_settings.cache_clear()


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_list_targets_shows_the_mark_while_the_switch_is_on(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _op = client_with_operator
    _switch(monkeypatch, on=True)
    await _seed(OPERATOR_TENANT_ID, *_TARGETS)

    marks = {t["name"]: (t["high_risk"], t["high_risk_source"]) for t in _list(client)}

    assert marks == {
        "cluster": (True, "admin"),
        "store": (True, "meho"),
        "web": (False, None),
        "login": (True, "meho"),
        "lowered": (False, None),
    }


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_list_targets_is_as_before_while_the_switch_is_off(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _op = client_with_operator
    _switch(monkeypatch, on=False)
    await _seed(OPERATOR_TENANT_ID, *_TARGETS)

    rows = _list(client)

    assert [sorted(row) for row in rows] == [["aliases", "host", "id", "name", "product"]] * len(
        _TARGETS
    )


@pytest.mark.parametrize("on", [True, False])
def test_near_miss_rows_carry_the_mark_only_while_the_switch_is_on(
    monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    _switch(monkeypatch, on=on)
    now = datetime.now(UTC)
    near = TargetSummary(
        id=uuid4(),
        tenant_id=uuid4(),
        name="store",
        aliases=(),
        product="vault",
        host="vault.example",
        port=None,
        fqdn=None,
        secret_ref=None,
        auth_model=AuthModel.SHARED_SERVICE_ACCOUNT,
        vpn_required=False,
        fingerprint=None,
        preferred_impl_id=None,
        high_risk=True,
        high_risk_source="meho",
        created_at=now,
        updated_at=now,
    )

    for error in (TargetNotFoundError("stor", [near]), AmbiguousTargetError("stor", [near])):
        assert isinstance(error.detail, dict)
        [row] = error.detail["matches"]
        assert ("high_risk" in row, "high_risk_source" in row) == (on, on)


@pytest.mark.parametrize("on", [True, False])
def test_tools_list_shows_the_mark_fields_only_while_the_switch_is_on(
    monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    _switch(monkeypatch, on=on)
    registered = get_tool("list_targets")
    assert registered is not None

    definition = tool_for_settings(registered[0], build_operator(TenantRole.OPERATOR))

    assert definition.outputSchema is not None
    row = definition.outputSchema["properties"]["targets"]["items"]["properties"]
    assert ("high_risk" in row, "high_risk_source" in row) == (on, on)


def test_rest_schema_and_list_targets_describe_the_source_with_one_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _switch(monkeypatch, on=True)
    registered = get_tool("list_targets")
    assert registered is not None
    definition = tool_for_settings(registered[0], build_operator(TenantRole.OPERATOR))
    assert definition.outputSchema is not None
    row = definition.outputSchema["properties"]["targets"]["items"]["properties"]
    mcp_text = row["high_risk_source"]["description"]

    rest_texts = {
        model.model_json_schema()["properties"]["high_risk_source"]["description"]
        for model in (TargetSummary, Target)
    }

    assert rest_texts == {mcp_text}
    assert "MEHO set the mark itself or applied a high-risk default" in mcp_text
    assert "MEHO's own components" in mcp_text
    assert "a Keycloak target that no Platform Admin has lowered" in mcp_text
    assert "while it cannot read its own settings" in mcp_text
    assert "that the target is one of MEHO's own components" not in mcp_text


def test_rest_schema_and_list_targets_describe_high_risk_with_one_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _switch(monkeypatch, on=True)
    registered = get_tool("list_targets")
    assert registered is not None
    definition = tool_for_settings(registered[0], build_operator(TenantRole.OPERATOR))
    assert definition.outputSchema is not None
    row = definition.outputSchema["properties"]["targets"]["items"]["properties"]
    mcp_text = row["high_risk"]["description"]
    rest_texts = [
        model.model_json_schema()["properties"]["high_risk"]["description"]
        for model in (TargetSummary, Target)
    ]

    sentence = (
        "True when the target is high risk: it has the mark, or MEHO counts it as "
        "high risk by default."
    )
    assert mcp_text.startswith(sentence)
    assert rest_texts == [sentence, sentence]
    assert "never sets or clears" not in mcp_text
    assert "MEHO's own components" not in mcp_text
    assert not any("MEHO's own components" in text for text in rest_texts)
