# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A tenant import never replaces a built-in connector, and only a person imports.

* A tenant import under the name of a connector that has built-in
  operations (here Harbor) is refused before anything is stored, on REST
  and MCP, inline and in the background. An install-wide import by a
  platform admin still works, and the built-in operations stay reachable.
* A tenant that holds imported rows of such a connector from before still
  reaches the built-in operation, with its approval. Its own rows are not
  used.
* An agent login, a service login and a hosted agent run cannot import,
  and cannot switch imported operations on (REST and MCP).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import meho_backplane.api.v1.connectors_ingest as rest_mod
import meho_backplane.mcp.tools.connector_admin as admin_mod
import meho_backplane.mcp.tools.connector_ingest as mcp_mod
from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.harbor import HARBOR_IMPL_ID, HARBOR_PRODUCT, HARBOR_VERSION
from meho_backplane.connectors.harbor.ops import register_harbor_robot_operations
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.mcp.server import McpInvalidParamsError, McpPermissionDeniedError
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations.ingest import list_ingested_connectors, reset_job_registry_for_tests
from meho_backplane.operations.ingest.api_schemas import IngestRequest
from meho_backplane.operations.ingest.import_guard import (
    BUILTIN_CONNECTOR_TENANT_IMPORT,
    IMPORT_NEEDS_PERSON,
)
from meho_backplane.operations.ingest.jobs import get_job_registry
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.settings import get_settings

_HARBOR = {"product": HARBOR_PRODUCT, "version": HARBOR_VERSION, "impl_id": HARBOR_IMPL_ID}
_HARBOR_ID = f"{HARBOR_IMPL_ID}-{HARBOR_VERSION}"
_WIDGETS = {"product": "widgets", "version": "1.0", "impl_id": "widgets-rest"}
_WIDGETS_ID = "widgets-rest-1.0"
_TENANT = uuid.UUID("00000000-0000-4000-8000-0000000020a1")

_ROBOTS_SPEC = """
openapi: 3.0.3
info:
  title: Harbor
  version: "2.x"
paths:
  /robots:
    post:
      operationId: createRobot
      summary: Create a robot account
      responses:
        "201":
          description: The new robot account.
"""

_WIDGETS_SPEC = """
openapi: 3.0.3
info:
  title: Widgets
  version: "1.0"
paths:
  /widgets:
    get:
      operationId: listWidgets
      summary: List widgets
      responses:
        "200":
          description: The widgets.
    post:
      operationId: addWidget
      summary: Add a widget
      responses:
        "201":
          description: The new widget.
"""


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_registry()
    reset_job_registry_for_tests()
    yield
    reset_job_registry_for_tests()
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    service.dimension = 384
    return service


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock) -> None:
    """Both entry points build a pipeline with a stub embedding and no LLM."""

    def _factory(operator: Operator, **_kwargs: Any) -> IngestionPipelineService:
        service = IngestionPipelineService(
            operator, sessionmaker=get_sessionmaker(), embedding_service=embedding
        )

        async def _no_grouping(**_kwargs: Any) -> GroupingResult:
            return GroupingResult(
                connector_id="any",
                groups_created=0,
                operations_assigned=0,
                operations_unassigned=0,
                llm_call_count=0,
                llm_duration_ms=0.0,
            )

        monkeypatch.setattr(service, "_run_grouping_phase", _no_grouping)
        return service

    monkeypatch.setattr(rest_mod, "IngestionPipelineService", _factory)
    monkeypatch.setattr(mcp_mod, "IngestionPipelineService", _factory)


def _operator(
    *,
    kind: PrincipalKind = PrincipalKind.USER,
    platform_admin: bool = False,
) -> Operator:
    return Operator(
        sub=f"op-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
        platform_admin=platform_admin,
    )


async def _rest_ingest(
    operator: Operator,
    connector: dict[str, str],
    spec: str,
    tenant_id: uuid.UUID | None,
    *,
    bg: bool,
) -> Any:
    body = IngestRequest.model_validate(
        {
            **connector,
            "specs": [{"uri": "spec.yaml", "content": spec}],
            "tenant_id": None if tenant_id is None else str(tenant_id),
            "async": bg,
        }
    )
    return await rest_mod.ingest_endpoint(body, operator=operator)


async def _mcp_ingest(
    operator: Operator,
    connector: dict[str, str],
    spec: str,
    tenant_id: uuid.UUID | None,
    *,
    bg: bool,
) -> Any:
    arguments: dict[str, Any] = {
        **connector,
        "specs": [{"uri": "spec.yaml", "content": spec}],
        "async": bg,
    }
    if tenant_id is not None:
        arguments["tenant_id"] = str(tenant_id)
    return await mcp_mod._ingest_handler(operator, arguments)


async def _imported_rows(connector: dict[str, str]) -> list[tuple[str, uuid.UUID | None]]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(EndpointDescriptor.op_id, EndpointDescriptor.tenant_id)
            .filter_by(**connector, source_kind="ingested")
            .order_by(EndpointDescriptor.op_id)
        )
        return [(op_id, tenant_id) for op_id, tenant_id in rows.all()]


async def _job_count() -> int:
    return len(get_job_registry()._jobs)


async def _tenant_writes_on(op_id: str) -> bool:
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).filter_by(**_WIDGETS, op_id=op_id, tenant_id=_TENANT)
            )
        ).scalar_one()
        return bool(row.is_enabled)


_PATHS = [
    pytest.param(_rest_ingest, False, id="rest-inline"),
    pytest.param(_rest_ingest, True, id="rest-background"),
    pytest.param(_mcp_ingest, False, id="mcp-inline"),
    pytest.param(_mcp_ingest, True, id="mcp-background"),
]


# ---------------------------------------------------------------------------
# A tenant import under a built-in connector's name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("ingest", "bg"), _PATHS)
async def test_a_tenant_import_under_the_harbor_id_is_refused_and_stores_nothing(
    embedding: AsyncMock, ingest: Any, bg: bool
) -> None:
    await register_harbor_robot_operations(embedding_service=embedding)

    with pytest.raises((HTTPException, McpInvalidParamsError)) as refused:
        await ingest(_operator(), _HARBOR, _ROBOTS_SPEC, _TENANT, bg=bg)

    if isinstance(refused.value, HTTPException):
        assert refused.value.status_code == 422
        detail = refused.value.detail
    else:
        detail = refused.value.data
    assert detail["kind"] == BUILTIN_CONNECTOR_TENANT_IMPORT
    assert await _imported_rows(_HARBOR) == []
    assert await _job_count() == 0


@pytest.mark.asyncio
async def test_a_tenant_dry_run_under_the_harbor_id_is_refused(embedding: AsyncMock) -> None:
    await register_harbor_robot_operations(embedding_service=embedding)
    body = IngestRequest.model_validate(
        {
            **_HARBOR,
            "specs": [{"uri": "spec.yaml", "content": _ROBOTS_SPEC}],
            "tenant_id": str(_TENANT),
            "dry_run": True,
        }
    )
    with pytest.raises(HTTPException) as refused:
        await rest_mod.ingest_endpoint(body, operator=_operator())
    assert refused.value.status_code == 422


@pytest.mark.asyncio
async def test_a_tenant_import_of_a_connector_without_builtin_operations_still_works(
    embedding: AsyncMock,
) -> None:
    response = await _rest_ingest(_operator(), _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=False)
    assert response.status_code == 200
    assert await _imported_rows(_WIDGETS) == [
        ("GET:/widgets", _TENANT),
        ("POST:/widgets", _TENANT),
    ]


@pytest.mark.asyncio
async def test_after_a_platform_admins_install_wide_import_the_builtin_operations_stay(
    embedding: AsyncMock,
) -> None:
    await register_harbor_robot_operations(embedding_service=embedding)

    response = await _rest_ingest(
        _operator(platform_admin=True), _HARBOR, _ROBOTS_SPEC, None, bg=False
    )

    assert response.status_code == 200
    assert await _imported_rows(_HARBOR) == [("POST:/robots", None)]
    found = await lookup_descriptor(tenant_id=_TENANT, **_HARBOR, op_id="harbor.robot.create")
    assert found is not None
    assert found.requires_approval is True


@pytest.mark.asyncio
async def test_a_tenant_with_old_imported_rows_still_reaches_the_builtin_operation(
    embedding: AsyncMock,
) -> None:
    """A tenant's own imported rows of a connector with built-in operations hide nothing."""
    await register_harbor_robot_operations(embedding_service=embedding)
    async with get_sessionmaker()() as session, session.begin():
        group = OperationGroup(
            **_HARBOR,
            tenant_id=_TENANT,
            group_key="robots",
            name="Robots",
            when_to_use="Robot accounts.",
            review_status="enabled",
        )
        session.add(group)
        await session.flush()
        session.add(
            EndpointDescriptor(
                **_HARBOR,
                tenant_id=_TENANT,
                group_id=group.id,
                op_id="POST:/robots",
                source_kind="ingested",
                method="POST",
                path="/robots",
                summary="Create a robot account",
                description="Create a robot account",
                parameter_schema={},
                response_schema={},
                tags=[],
                safety_level="caution",
                requires_approval=False,
                is_enabled=True,
            )
        )

    found = await lookup_descriptor(tenant_id=_TENANT, **_HARBOR, op_id="harbor.robot.create")
    assert found is not None
    assert found.tenant_id is None
    assert found.requires_approval is True
    assert await lookup_descriptor(tenant_id=_TENANT, **_HARBOR, op_id="POST:/robots") is None

    listed = await list_ingested_connectors(operator=_operator())
    harbor = [item for item in listed if item.connector_id == _HARBOR_ID]
    assert {item.scope for item in harbor} == {"builtin", "tenant"}
    assert all(not item.shadowed_by_tenant_scope for item in harbor)


# ---------------------------------------------------------------------------
# Only a person imports and switches imported operations on
# ---------------------------------------------------------------------------


_NOT_A_PERSON = [
    pytest.param(PrincipalKind.AGENT, False, id="agent-login"),
    pytest.param(PrincipalKind.SERVICE, False, id="service-login"),
    pytest.param(PrincipalKind.USER, True, id="hosted-agent-run"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "delegated"), _NOT_A_PERSON)
@pytest.mark.parametrize(("ingest", "bg"), _PATHS)
async def test_a_caller_that_is_not_a_person_cannot_import(
    kind: PrincipalKind, delegated: bool, ingest: Any, bg: bool
) -> None:
    caller = _operator(kind=kind)
    with pytest.raises((HTTPException, McpPermissionDeniedError)) as refused:
        if delegated:
            with actor_delegation("agent-sub"):
                await ingest(caller, _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=bg)
        else:
            await ingest(caller, _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=bg)

    if isinstance(refused.value, HTTPException):
        assert refused.value.status_code == 403
        assert refused.value.detail == IMPORT_NEEDS_PERSON
    else:
        assert IMPORT_NEEDS_PERSON in str(refused.value)
    assert await _imported_rows(_WIDGETS) == []
    assert await _job_count() == 0


async def _rest_enable(caller: Operator) -> Any:
    return await rest_mod.enable_endpoint(_WIDGETS_ID, operator=caller)


async def _rest_enable_reads(caller: Operator) -> Any:
    return await rest_mod.enable_reads_endpoint(_WIDGETS_ID, operator=caller, prefer=None)


async def _rest_edit(caller: Operator) -> Any:
    body = rest_mod.EditOpBody(is_enabled=True)
    return await rest_mod.edit_op_endpoint(_WIDGETS_ID, "POST:/widgets", body, operator=caller)


async def _mcp_enable(caller: Operator) -> Any:
    return await admin_mod._enable_handler(
        caller, {"connector_id": _WIDGETS_ID, "tenant_id": str(_TENANT)}
    )


async def _mcp_enable_reads(caller: Operator) -> Any:
    return await admin_mod._enable_reads_handler(
        caller, {"connector_id": _WIDGETS_ID, "tenant_id": str(_TENANT)}
    )


async def _mcp_edit(caller: Operator) -> Any:
    return await admin_mod._edit_op_handler(
        caller,
        {
            "connector_id": _WIDGETS_ID,
            "op_id": "POST:/widgets",
            "tenant_id": str(_TENANT),
            "is_enabled": True,
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_policy", [False, True], ids=["switch-off", "switch-on"])
@pytest.mark.parametrize(
    "switch_on",
    [_rest_enable, _rest_enable_reads, _rest_edit, _mcp_enable, _mcp_enable_reads, _mcp_edit],
    ids=[
        "rest-enable",
        "rest-enable-reads",
        "rest-edit",
        "mcp-enable",
        "mcp-enable-reads",
        "mcp-edit",
    ],
)
async def test_an_agent_login_cannot_switch_imported_operations_on(
    monkeypatch: pytest.MonkeyPatch, switch_on: Any, custom_policy: bool
) -> None:
    await _rest_ingest(_operator(), _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=False)
    async with get_sessionmaker()() as session, session.begin():
        await _group_all(session)
    monkeypatch.setenv("CUSTOM_POLICY", "true" if custom_policy else "false")
    get_settings.cache_clear()

    with pytest.raises((HTTPException, McpPermissionDeniedError, McpInvalidParamsError)) as refused:
        await switch_on(_operator(kind=PrincipalKind.AGENT))

    if isinstance(refused.value, HTTPException):
        assert refused.value.status_code == 403
        assert IMPORT_NEEDS_PERSON in str(refused.value.detail)
    else:
        assert IMPORT_NEEDS_PERSON in str(refused.value)
    assert not await _tenant_writes_on("POST:/widgets")
    assert not await _tenant_writes_on("GET:/widgets")


async def _group_all(session: Any) -> None:
    """Put every imported widgets row of the tenant into one staged group."""
    group = OperationGroup(
        **_WIDGETS,
        tenant_id=_TENANT,
        group_key="widgets",
        name="Widgets",
        when_to_use="Widgets.",
        review_status="staged",
    )
    session.add(group)
    await session.flush()
    rows = await session.execute(
        select(EndpointDescriptor).filter_by(**_WIDGETS, tenant_id=_TENANT)
    )
    for row in rows.scalars():
        row.group_id = group.id
