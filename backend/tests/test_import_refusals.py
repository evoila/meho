# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Import refusals and ingest secret-class retention.

Covers:

* A tenant import under the name of a connector with built-in operations
  is refused before any spec fetch, row write, or job row (REST inline,
  REST background, REST dry run, MCP inline, MCP background, and direct
  service call).
* An install-wide import by a platform admin still works, and the
  built-in operations stay reachable.
* A tenant import of a connector without built-in operations still works.
* An agent login, a service login, and a hosted agent run of a person's
  login are refused on REST (403) and MCP (``McpPermissionDeniedError``),
  writing a denied audit row on MCP and storing no rows or jobs.
* An ingest re-registering an existing row whose stored ``op_class`` is a
  secret class keeps that stored class and logs ``ingest_secret_class_kept``
  naming both classes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog.testing
from fastapi import HTTPException
from sqlalchemy import select

import meho_backplane.api.v1.connectors_ingest as rest_mod
import meho_backplane.mcp.tools.connector_ingest as mcp_mod
from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.harbor import HARBOR_IMPL_ID, HARBOR_PRODUCT, HARBOR_VERSION
from meho_backplane.connectors.harbor.ops import register_harbor_robot_operations
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.mcp.handlers import handle_tools_call
from meho_backplane.mcp.registry import get_tool
from meho_backplane.mcp.server import McpInvalidParamsError, McpPermissionDeniedError
from meho_backplane.op_classes import declare_op_classes
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations.ingest import (
    parse_openapi,
    register_ingested_operations,
    reset_job_registry_for_tests,
)
from meho_backplane.operations.ingest.api_schemas import IngestRequest, SpecSource
from meho_backplane.operations.ingest.import_guard import (
    BUILTIN_CONNECTOR_TENANT_IMPORT,
    IMPORT_NEEDS_PERSON,
    ImportNeedsPersonError,
    TenantImportOfBuiltinConnectorError,
)
from meho_backplane.operations.ingest.jobs import get_job_registry
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.settings import get_settings
from tests._op_class_state import kept_op_class_state

_HARBOR = {"product": HARBOR_PRODUCT, "version": HARBOR_VERSION, "impl_id": HARBOR_IMPL_ID}
_WIDGETS = {"product": "widgets", "version": "1.0", "impl_id": "widgets-rest"}
_TENANT = uuid.UUID("00000000-0000-4000-8000-000000002126")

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
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock) -> None:
    """Wire a stub embedder and no-op LLM grouping for REST and MCP entry points."""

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
    mcp_admin: bool = False,
) -> Operator:
    scopes = ("mcp:admin",) if mcp_admin else ()
    return Operator(
        sub=f"op-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
        platform_admin=platform_admin,
        scopes=scopes,
    )


async def _rest_ingest(
    operator: Operator,
    connector: dict[str, str],
    spec: str,
    tenant_id: uuid.UUID | None,
    *,
    bg: bool,
    dry_run: bool = False,
) -> Any:
    body = IngestRequest.model_validate(
        {
            **connector,
            "specs": [{"uri": "spec.yaml", "content": spec}],
            "tenant_id": None if tenant_id is None else str(tenant_id),
            "async": bg,
            "dry_run": dry_run,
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


# ---------------------------------------------------------------------------
# 1-3: Tenant import under a built-in connector's name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ingest", "bg"),
    [
        pytest.param(_rest_ingest, False, id="rest-inline"),
        pytest.param(_rest_ingest, True, id="rest-background"),
        pytest.param(_mcp_ingest, False, id="mcp-inline"),
        pytest.param(_mcp_ingest, True, id="mcp-background"),
    ],
)
async def test_tenant_import_under_builtin_connector_is_refused_and_stores_nothing(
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
    assert isinstance(detail, dict)
    assert detail["kind"] == BUILTIN_CONNECTOR_TENANT_IMPORT
    assert "createRobot" not in detail["message"]
    assert await _imported_rows(_HARBOR) == []
    assert await _job_count() == 0


@pytest.mark.asyncio
async def test_tenant_dry_run_under_builtin_connector_is_refused(embedding: AsyncMock) -> None:
    await register_harbor_robot_operations(embedding_service=embedding)

    with pytest.raises(HTTPException) as refused:
        await _rest_ingest(_operator(), _HARBOR, _ROBOTS_SPEC, _TENANT, bg=False, dry_run=True)

    assert refused.value.status_code == 422
    assert isinstance(refused.value.detail, dict)
    assert refused.value.detail["kind"] == BUILTIN_CONNECTOR_TENANT_IMPORT
    assert await _imported_rows(_HARBOR) == []


@pytest.mark.asyncio
async def test_service_layer_refuses_tenant_import_under_builtin_connector(
    embedding: AsyncMock,
) -> None:
    await register_harbor_robot_operations(embedding_service=embedding)
    service = IngestionPipelineService(
        _operator(), sessionmaker=get_sessionmaker(), embedding_service=embedding
    )
    with pytest.raises(TenantImportOfBuiltinConnectorError):
        await service.ingest(
            **_HARBOR,
            specs=[SpecSource(uri="spec.yaml", content=_ROBOTS_SPEC)],
            tenant_id=_TENANT,
        )
    assert await _imported_rows(_HARBOR) == []


@pytest.mark.asyncio
async def test_platform_admin_install_wide_import_keeps_builtin_operations(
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
async def test_person_tenant_import_without_builtin_operations_works_on_rest_and_mcp(
    embedding: AsyncMock,
) -> None:
    rest_resp = await _rest_ingest(_operator(), _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=False)
    assert rest_resp.status_code == 200
    mcp_resp = await _mcp_ingest(_operator(), _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=False)
    assert mcp_resp["ingestion"]["connector_id"] == "widgets-rest-1.0"
    assert await _imported_rows(_WIDGETS) == [("GET:/widgets", _TENANT)]


# ---------------------------------------------------------------------------
# 4-5: Only a person starts an import (agent, service, hosted agent run)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "hosted"),
    [
        pytest.param(PrincipalKind.AGENT, False, id="agent-login"),
        pytest.param(PrincipalKind.SERVICE, False, id="service-login"),
        pytest.param(PrincipalKind.USER, True, id="hosted-agent-run"),
    ],
)
@pytest.mark.parametrize("bg", [False, True], ids=["inline", "background"])
async def test_non_person_and_hosted_agent_run_are_refused_on_rest_and_mcp(
    kind: PrincipalKind, hosted: bool, bg: bool
) -> None:
    op = _operator(kind=kind)
    ctx = actor_delegation("hosted-agent-run-1") if hosted else nullcontext()
    with ctx:
        with pytest.raises(HTTPException) as rest_refused:
            await _rest_ingest(op, _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=bg)
        assert rest_refused.value.status_code == 403
        assert rest_refused.value.detail == IMPORT_NEEDS_PERSON

        with pytest.raises(McpPermissionDeniedError) as mcp_refused:
            await _mcp_ingest(op, _WIDGETS, _WIDGETS_SPEC, _TENANT, bg=bg)
        assert str(mcp_refused.value) == IMPORT_NEEDS_PERSON

    assert await _imported_rows(_WIDGETS) == []
    assert await _job_count() == 0


@pytest.mark.asyncio
async def test_service_layer_refuses_hosted_agent_run(embedding: AsyncMock) -> None:
    service = IngestionPipelineService(
        _operator(), sessionmaker=get_sessionmaker(), embedding_service=embedding
    )
    with actor_delegation("hosted-agent-run-2"), pytest.raises(ImportNeedsPersonError):
        service.authorize_scope(_TENANT)


@pytest.mark.asyncio
async def test_mcp_hosted_agent_run_refusal_writes_denied_audit_row() -> None:
    import importlib

    if get_tool("meho_connector_ingest") is None:
        importlib.reload(mcp_mod)

    op = _operator(kind=PrincipalKind.USER, mcp_admin=True)
    params = {
        "name": "meho_connector_ingest",
        "arguments": {
            **_WIDGETS,
            "specs": [{"uri": "spec.yaml", "content": _WIDGETS_SPEC}],
            "tenant_id": str(_TENANT),
        },
    }
    with actor_delegation("hosted-agent-run-3"), pytest.raises(McpPermissionDeniedError):
        await handle_tools_call(op, params)

    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.path == "/mcp/tools/call/meho_connector_ingest",
                        AuditLog.operator_sub == op.sub,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].status_code == 403
    assert await _imported_rows(_WIDGETS) == []


# ---------------------------------------------------------------------------
# Ingest keeps a stored secret class and logs a warning naming both classes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ingest_keeps_stored_secret_class_and_warns(embedding: AsyncMock) -> None:
    now = datetime.now(UTC)
    row_id = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                id=row_id,
                tenant_id=None,
                product="clskeep",
                version="1.0",
                impl_id="clskeep-rest",
                op_id="POST:/v1/secrets",
                source_kind="ingested",
                method="POST",
                path="/v1/secrets",
                handler_ref=None,
                summary="stored",
                description="stored",
                tags=["spec:t.yaml"],
                parameter_schema={"type": "object"},
                safety_level="destructive",
                requires_approval=True,
                is_enabled=True,
                op_class="credential_write",
                created_at=now,
                updated_at=now,
            )
        )

    spec = """
openapi: 3.0.3
info: {title: clskeep, version: "1.0"}
paths:
  /v1/secrets:
    post:
      responses: {"200": {description: ok}}
"""
    with kept_op_class_state():
        declare_op_classes(
            credential_read=("POST:/v1/secrets",),
            product="clskeep",
            impl_id="clskeep-rest",
        )
        with structlog.testing.capture_logs() as logs:
            await register_ingested_operations(
                product="clskeep",
                version="1.0",
                impl_id="clskeep-rest",
                spec_source="t.yaml",
                operations=parse_openapi("file:///t.yaml", content=spec),
                embedding_service=embedding,
            )

    async with get_sessionmaker()() as session:
        stored = await session.scalar(
            select(EndpointDescriptor.op_class).where(EndpointDescriptor.id == row_id)
        )
    assert stored == "credential_write"
    warned = [
        (e["op_id"], e["stored_class"], e["incoming_class"])
        for e in logs
        if e["event"] == "ingest_secret_class_kept"
    ]
    assert warned == [("POST:/v1/secrets", "credential_write", "credential_read")]


@pytest.mark.asyncio
async def test_register_in_session_rechecks_builtin_connector_after_early_precheck(
    embedding: AsyncMock,
) -> None:
    """If built-in operations commit after the route/service pre-check, the write
    transaction still refuses the tenant import and stores zero ingested rows."""
    await register_harbor_robot_operations(embedding_service=embedding)

    with pytest.raises(TenantImportOfBuiltinConnectorError):
        await register_ingested_operations(
            **_HARBOR,
            tenant_id=_TENANT,
            spec_source="spec.yaml",
            operations=parse_openapi("file:///spec.yaml", content=_ROBOTS_SPEC),
            embedding_service=embedding,
        )

    assert await _imported_rows(_HARBOR) == []


@pytest.mark.asyncio
async def test_lookup_under_group_lock_fails_closed_if_row_moves_into_unlocked_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meho_backplane.operations.ingest import _upsert

    moved_row = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="mover",
        version="1.0",
        impl_id="mover-rest",
        op_id="GET:/items",
        source_kind="ingested",
        method="GET",
        path="/items",
        handler_ref=None,
        summary="s",
        description="d",
        tags=[],
        parameter_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
        is_enabled=True,
        group_id=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    later_group = uuid.uuid4()

    async def _fake_lookup(
        session: Any, contexts: Any, *, for_update: bool = False
    ) -> dict[str, EndpointDescriptor]:
        if for_update:
            moved_row.group_id = later_group
        return {"GET:/items": moved_row}

    monkeypatch.setattr(_upsert, "_lookup_existing_descriptors", _fake_lookup)

    with pytest.raises(RuntimeError, match="unlocked group"):
        await _upsert._lookup_under_group_lock(AsyncMock(), [])
