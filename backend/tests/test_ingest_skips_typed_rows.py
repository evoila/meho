# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An import of an API spec never writes over the row of a typed operation.

A typed operation can have an id of the form ``METHOD:/path``, the same form
an import gives its operations. When an imported operation has the same key
as a typed row, the import writes nothing for it and names it in its answer.
The other operations of the spec are imported as usual. The grouping step
of an import sets a group only on rows that an import made.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import inspect, select

import meho_backplane.api.v1.connectors_ingest as rest_mod
import meho_backplane.mcp.tools.connector_ingest as mcp_mod
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.ingest import (
    parse_openapi,
    register_ingested_operations,
    reset_job_registry_for_tests,
    run_llm_grouping,
)
from meho_backplane.operations.ingest.api_schemas import IngestRequest
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.register_ingested import RefusedOp
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.settings import get_settings
from tests.fixtures.llm_groups import small_corpus

_CONNECTOR = {"product": "widgets", "version": "1.0", "impl_id": "widgets-rest"}
_SPEC_SOURCE = "widgets.yaml"
_COLUMNS = [attr.key for attr in inspect(EndpointDescriptor).column_attrs]

_SPEC = """
openapi: 3.0.3
info:
  title: Widgets
  version: "1.0"
paths:
  /widgets:
    get:
      operationId: listWidgets
      summary: List widgets from the spec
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


_REASON = (
    "The operation GET:/widgets was not imported: a typed operation "
    "of this connector already has this id."
)

_ONLY_GET_SPEC = """
openapi: 3.0.3
info:
  title: Widgets
  version: "1.0"
paths:
  /widgets:
    get:
      operationId: listWidgets
      summary: List widgets from the spec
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


async def typed_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {}


async def _register_typed(op_id: str, embedding: AsyncMock) -> None:
    await register_typed_operation(
        **_CONNECTOR,
        op_id=op_id,
        handler=typed_handler,
        summary="List widgets from the typed code",
        description="Hand-written list of widgets.",
        parameter_schema={"type": "object", "properties": {}},
        when_to_use=None,
        tags=["typed"],
        safety_level="caution",
        requires_approval=True,
        hard_to_undo="stops",
        changes_rights=True,
        embedding_service=embedding,
    )


async def _row(op_id: str) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).filter_by(**_CONNECTOR, op_id=op_id, tenant_id=None)
            )
        ).scalar_one()
        return {name: getattr(row, name) for name in _COLUMNS}


async def _imported_ids() -> list[str]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(EndpointDescriptor.op_id)
            .filter_by(**_CONNECTOR, source_kind="ingested")
            .order_by(EndpointDescriptor.op_id)
        )
        return list(rows.scalars())


@pytest.mark.asyncio
async def test_an_import_refuses_an_operation_whose_key_is_a_typed_row(
    embedding: AsyncMock,
) -> None:
    await _register_typed("GET:/widgets", embedding)
    before = await _row("GET:/widgets")
    assert before["source_kind"] == "typed"

    operations = parse_openapi(_SPEC_SOURCE, spec_source=_SPEC_SOURCE, content=_SPEC)
    assert {op.op_id for op in operations} == {"GET:/widgets", "POST:/widgets"}

    for _ in range(2):
        result = await register_ingested_operations(
            **_CONNECTOR,
            spec_source=_SPEC_SOURCE,
            operations=operations,
            embedding_service=embedding,
        )
        assert result.refused_ops == (
            RefusedOp(
                op_id="GET:/widgets",
                reason=(
                    "The operation GET:/widgets was not imported: a typed operation "
                    "of this connector already has this id."
                ),
            ),
        )
        assert await _row("GET:/widgets") == before
        assert await _imported_ids() == ["POST:/widgets"]

    assert result.inserted_count + result.updated_count + result.skipped_count == 1


class _StubLlm:
    """Return canned answers in order and keep every prompt."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    async def generate_json(
        self, *, system_prompt: str, user_prompt: str, max_output_tokens: int
    ) -> str:
        self.prompts.append(user_prompt)
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_the_grouping_step_leaves_a_typed_rows_group_as_it_is(
    embedding: AsyncMock,
) -> None:
    # The stub answer puts this id into the "inventory" group.
    typed_id = "GET:/api/vcenter/vm"
    await _register_typed(typed_id, embedding)
    before = await _row(typed_id)
    assert before["group_id"] is None

    result = await register_ingested_operations(
        **_CONNECTOR,
        spec_source="vcenter.yaml",
        operations=small_corpus.PROTOS,
        embedding_service=embedding,
    )
    assert [refused.op_id for refused in result.refused_ops] == [typed_id]

    stub = _StubLlm([small_corpus.STUB_PROPOSE_RESPONSE, small_corpus.STUB_ASSIGNMENT_RESPONSE])
    grouping = await run_llm_grouping(
        llm_client=stub,
        operator_sub="op-test-typed-rows",
        operator_tenant_id=uuid.UUID("00000000-0000-0000-0000-000000007211"),
        **_CONNECTOR,
    )

    assert len(stub.prompts) == 2
    assert all(typed_id not in prompt for prompt in stub.prompts)
    assert grouping.operations_assigned == len(small_corpus.PROTOS) - 1
    assert await _row(typed_id) == before


# --- The answer of every import path names the refused operation -----------

_Ingest = Callable[[Operator, bool], Awaitable[dict[str, Any]]]


def _admin() -> Operator:
    return Operator(
        sub=f"op-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
    )


@pytest.fixture
def _pipeline(monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock) -> None:
    """Both entry points build a pipeline with a stub embedding and no LLM."""

    def _factory(operator: Operator, **_kwargs: Any) -> IngestionPipelineService:
        service = IngestionPipelineService(
            operator, sessionmaker=get_sessionmaker(), embedding_service=embedding
        )

        async def _no_grouping(**_kwargs: Any) -> GroupingResult:
            return GroupingResult(
                connector_id="widgets-rest-1.0",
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


async def _until_done(poll: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    for _ in range(200):
        payload = await poll()
        if payload["status"] != "running":
            return payload
        await asyncio.sleep(0.01)
    raise AssertionError("the import job never ended")  # pragma: no cover


async def _rest_ingest(operator: Operator, run_async: bool) -> dict[str, Any]:
    body = IngestRequest.model_validate(
        {
            **_CONNECTOR,
            "specs": [{"uri": _SPEC_SOURCE, "content": _ONLY_GET_SPEC}],
            "tenant_id": None,
            "async": run_async,
        }
    )
    response = await rest_mod.ingest_endpoint(body, operator=operator)
    answer: dict[str, Any] = json.loads(bytes(response.body))
    if not run_async:
        assert response.status_code == 200
        return answer
    assert response.status_code == 202
    job_id = uuid.UUID(answer["job_id"])

    async def _poll() -> dict[str, Any]:
        status = await rest_mod.get_ingest_job_endpoint(job_id, operator=operator)
        return status.model_dump(mode="json")

    return await _until_done(_poll)


async def _mcp_ingest(operator: Operator, run_async: bool) -> dict[str, Any]:
    arguments = {
        **_CONNECTOR,
        "specs": [{"uri": _SPEC_SOURCE, "content": _ONLY_GET_SPEC}],
        "async": run_async,
    }
    answer = await mcp_mod._ingest_handler(operator, arguments)
    if not run_async:
        return answer
    job_id = answer["job_id"]
    return await _until_done(lambda: mcp_mod._ingest_status_handler(operator, {"job_id": job_id}))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_pipeline")
@pytest.mark.parametrize(
    ("ingest", "run_async"),
    [
        pytest.param(_rest_ingest, False, id="rest-inline"),
        pytest.param(_rest_ingest, True, id="rest-background"),
        pytest.param(_mcp_ingest, False, id="mcp-inline"),
        pytest.param(_mcp_ingest, True, id="mcp-background"),
    ],
)
async def test_the_answer_names_the_refused_operation_when_all_are_refused(
    embedding: AsyncMock, ingest: _Ingest, run_async: bool
) -> None:
    await _register_typed("GET:/widgets", embedding)

    answer = await ingest(_admin(), run_async)

    assert answer["ingestion"]["inserted_count"] == 0
    assert answer["ingestion"]["refused_ops"] == [{"op_id": "GET:/widgets", "reason": _REASON}]
    assert await _imported_ids() == []
