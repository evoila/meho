# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A person can import an API file again when its address changed.

Each imported operation keeps the address of its file. A second import of
the same operation from another address was refused as a clash. Now:

* the same file (the same SHA-256 as stored for the earlier source) updates
  the earlier source's operations and stores the new address;
* a person can name the earlier source a file replaces (``replaces``), also
  when MEHO holds no checksum for it or the file changed;
* an agent or service login cannot name it;
* two different sources that define the same operation still clash.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

import meho_backplane.api.v1.connectors_ingest as rest_mod
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, SpecProvenance
from meho_backplane.operations.ingest import reset_job_registry_for_tests
from meho_backplane.operations.ingest.api_schemas import IngestRequest, SpecSource
from meho_backplane.operations.ingest.exceptions import OpIdCollision
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.source_replacement import REPLACE_NEEDS_PERSON
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.connectors.ingest_modal import _build_ingest_request

_CONNECTOR = {"product": "widgets", "version": "1.0", "impl_id": "widgets-rest"}
_FIRST = "file:///home/alice/specs/widgets.yaml"
_SECOND = "file:///tmp/import-42/widgets.yaml"
_OTHER = "file:///home/alice/specs/gadgets.yaml"

_SPEC = """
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

#: The same operations, one summary changed: another SHA-256.
_CHANGED_SPEC = _SPEC.replace("List widgets", "List all widgets")

#: Only the GET operation: the POST stays with the earlier source.
_ONLY_GET_SPEC = _SPEC.split("    post:")[0]

#: Another file that also defines GET /widgets.
_OTHER_SPEC = _SPEC.replace("title: Widgets", "title: Gadgets")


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


def _person(kind: PrincipalKind = PrincipalKind.USER) -> Operator:
    return Operator(
        sub=f"op-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
        principal_kind=kind,
    )


def _service(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock, operator: Operator
) -> IngestionPipelineService:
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


async def _import(
    monkeypatch: pytest.MonkeyPatch,
    embedding: AsyncMock,
    uri: str,
    content: str,
    *,
    replaces: str | None = None,
    tenant_id: uuid.UUID | None = None,
) -> None:
    service = _service(monkeypatch, embedding, _person())
    await service.ingest(
        **_CONNECTOR,
        specs=[SpecSource(uri=uri, content=content, replaces=replaces)],
        tenant_id=tenant_id,
    )


async def _sources() -> dict[str, str]:
    """Each imported operation's stored address (its last ``spec:`` tag)."""
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
    return {row.op_id: row.tags[-1].removeprefix("spec:") for row in rows}


async def _provenance_uris() -> list[str]:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(SpecProvenance))).scalars().all()
    return sorted(row.uri for row in rows)


async def test_the_same_file_from_another_path_updates_the_connector(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)

    await _import(monkeypatch, embedding, _SECOND, _SPEC)

    assert await _sources() == {"GET:/widgets": _SECOND, "POST:/widgets": _SECOND}
    assert await _provenance_uris() == [_SECOND]


async def test_a_changed_file_from_a_new_address_is_refused_and_names_the_earlier_source(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)

    with pytest.raises(OpIdCollision) as refused:
        await _import(monkeypatch, embedding, _SECOND, _CHANGED_SPEC)

    assert refused.value.existing_spec_source == _FIRST
    assert repr(_FIRST) in refused.value.remediation
    assert "--replaces" in refused.value.remediation
    assert await _sources() == {"GET:/widgets": _FIRST, "POST:/widgets": _FIRST}


async def test_a_changed_file_is_imported_when_the_person_names_the_earlier_source(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)

    await _import(monkeypatch, embedding, _SECOND, _CHANGED_SPEC, replaces=_FIRST)

    assert await _sources() == {"GET:/widgets": _SECOND, "POST:/widgets": _SECOND}
    assert await _provenance_uris() == [_SECOND]
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == "GET:/widgets")
            )
        ).scalar_one()
    assert row.summary == "List all widgets"


async def test_a_connector_with_no_stored_checksum_is_imported_again_with_the_option(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)
    async with get_sessionmaker()() as session:
        await session.execute(delete(SpecProvenance))
        await session.commit()

    with pytest.raises(OpIdCollision):
        await _import(monkeypatch, embedding, _SECOND, _SPEC)
    await _import(monkeypatch, embedding, _SECOND, _SPEC, replaces=_FIRST)

    assert await _sources() == {"GET:/widgets": _SECOND, "POST:/widgets": _SECOND}


async def test_a_second_different_source_with_the_same_operation_is_still_refused(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)

    with pytest.raises(OpIdCollision):
        await _import(monkeypatch, embedding, _OTHER, _OTHER_SPEC)
    with pytest.raises(OpIdCollision):
        await _import(monkeypatch, embedding, _OTHER, _OTHER_SPEC, replaces=_SECOND)

    assert await _sources() == {"GET:/widgets": _FIRST, "POST:/widgets": _FIRST}


async def test_a_replaced_source_keeps_what_people_set_on_its_operations(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == "GET:/widgets")
            )
        ).scalar_one()
        row.custom_description = "Our own text."
        row.is_enabled = True
        row.safety_level = "dangerous"
        row.requires_approval = True
        await session.commit()

    await _import(monkeypatch, embedding, _SECOND, _SPEC)

    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == "GET:/widgets")
            )
        ).scalar_one()
    assert row.custom_description == "Our own text."
    assert row.is_enabled is True


async def test_the_earlier_checksum_stays_while_an_operation_still_uses_its_address(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)

    await _import(monkeypatch, embedding, _SECOND, _ONLY_GET_SPEC, replaces=_FIRST)

    assert await _sources() == {"GET:/widgets": _SECOND, "POST:/widgets": _FIRST}
    assert await _provenance_uris() == sorted([_FIRST, _SECOND])


async def test_a_replacement_in_one_tenant_leaves_the_install_rows_as_they_are(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    tenant = uuid.uuid4()
    await _import(monkeypatch, embedding, _FIRST, _SPEC)
    await _import(monkeypatch, embedding, _FIRST, _SPEC, tenant_id=tenant)

    await _import(monkeypatch, embedding, _SECOND, _SPEC, tenant_id=tenant)

    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        stored = (await session.execute(select(SpecProvenance))).scalars().all()
    by_scope = {(row.tenant_id, row.op_id): row.tags[-1] for row in rows}
    assert by_scope[(None, "GET:/widgets")] == f"spec:{_FIRST}"
    assert by_scope[(tenant, "GET:/widgets")] == f"spec:{_SECOND}"
    assert sorted((row.tenant_id is None, row.uri) for row in stored) == [
        (False, _SECOND),
        (True, _FIRST),
    ]


@pytest.mark.parametrize("kind", [PrincipalKind.AGENT, PrincipalKind.SERVICE])
async def test_an_agent_cannot_name_the_source_a_file_replaces(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock, kind: PrincipalKind
) -> None:
    service = _service(monkeypatch, embedding, _person(kind))

    with pytest.raises(PermissionError, match="Only a person"):
        await service.ingest(
            **_CONNECTOR,
            specs=[SpecSource(uri=_SECOND, content=_SPEC, replaces=_FIRST)],
            tenant_id=None,
        )


@pytest.mark.parametrize("run_async", [False, True])
async def test_the_rest_route_refuses_an_agent_that_names_a_replaced_source(
    run_async: bool,
) -> None:
    body = IngestRequest.model_validate(
        {
            **_CONNECTOR,
            "specs": [{"uri": _SECOND, "content": _SPEC, "replaces": _FIRST}],
            "async": run_async,
        }
    )

    with pytest.raises(HTTPException) as refused:
        await rest_mod.ingest_endpoint(body, operator=_person(PrincipalKind.AGENT))

    assert refused.value.status_code == 403
    assert refused.value.detail == REPLACE_NEEDS_PERSON


async def test_an_agent_reimports_the_same_file_from_another_path(
    monkeypatch: pytest.MonkeyPatch, embedding: AsyncMock
) -> None:
    await _import(monkeypatch, embedding, _FIRST, _SPEC)
    service = _service(monkeypatch, embedding, _person(PrincipalKind.AGENT))

    await service.ingest(**_CONNECTOR, specs=[SpecSource(uri=_SECOND, content=_SPEC)])

    assert await _sources() == {"GET:/widgets": _SECOND, "POST:/widgets": _SECOND}


def _console_request(mode: str, uris: list[str], replaces: str) -> IngestRequest:
    return _build_ingest_request(
        mode=mode,
        catalog_entry="vmware/9.0" if mode == "catalog" else "",
        product="" if mode == "catalog" else "widgets",
        version="" if mode == "catalog" else "1.0",
        impl_id="" if mode == "catalog" else "widgets-rest",
        spec_uris=uris,
        dry_run=False,
        scope="global",
        operator_tenant_id=uuid.uuid4(),
        replaces=replaces,
    )


def test_the_console_sends_the_replaced_source_with_one_spec_url() -> None:
    body = _console_request("explicit", ["https://specs.example.test/w.yaml"], f" {_FIRST} ")

    assert body.specs[0].replaces == _FIRST
    assert json.loads(body.model_dump_json())["specs"][0]["replaces"] == _FIRST


def test_the_console_leaves_replaces_unset_when_the_field_is_empty() -> None:
    body = _console_request("explicit", ["https://specs.example.test/w.yaml"], "  ")

    assert body.specs[0].replaces is None


@pytest.mark.parametrize(
    ("mode", "uris"),
    [
        ("explicit", ["https://specs.example.test/a.yaml", "https://specs.example.test/b.yaml"]),
        ("catalog", []),
    ],
)
def test_the_console_refuses_replaces_without_exactly_one_spec_url(
    mode: str, uris: list[str]
) -> None:
    with pytest.raises(ValueError, match="earlier source"):
        _console_request(mode, uris, _FIRST)
