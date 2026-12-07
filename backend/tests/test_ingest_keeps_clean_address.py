# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO keeps the address of an imported API file without its secret parts.

An address can hold a user and password (``user:password@host``) and a
token in its query string. MEHO uses the address as typed for the download
only. Each test builds made-up values at run time and checks that no answer
of REST or MCP, no stored row, no error text and no log line holds them:

* a foreground and a background import through the REST route;
* a foreground and a background import through the MCP tool, and its job
  status;
* the clash error of a second import, on each of these paths;
* a failed download;
* the review read of an import in the built-in scope by an Operator of
  another tenant.

It also checks that the same address with another query string is the same
source, also for a row of an earlier import, and that a replacement
leaves one audit row with the clean addresses.
"""

from __future__ import annotations

import json
import secrets
import socket
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from fastapi import HTTPException
from sqlalchemy import select, update
from structlog.testing import capture_logs

import meho_backplane.api.v1.connectors_ingest as rest_mod
import meho_backplane.mcp.tools.connector_ingest as mcp_mod
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, SpecProvenance
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations.ingest import reset_job_registry_for_tests
from meho_backplane.operations.ingest._internals import OP_SOURCE_REPLACED
from meho_backplane.operations.ingest.api_schemas import IngestRequest
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.spec_address import clean_spec_address
from meho_backplane.settings import get_settings

_HOST = "files.example.test"
_CONNECTOR = {"product": "widgets", "version": "1.0", "impl_id": "widgets-rest"}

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
"""

#: The same operation with another summary: another file, another SHA-256.
_CHANGED_SPEC = _SPEC.replace("List widgets", "List all widgets")


@dataclass(frozen=True)
class _Secret:
    """Made-up values for the user part and the query string of an address."""

    user: str
    password: str
    token: str

    @classmethod
    def make(cls) -> _Secret:
        return cls(
            user="user" + secrets.token_hex(4),
            password="pw" + secrets.token_hex(8),
            token="tk" + secrets.token_hex(12),
        )

    def address(self, path: str) -> str:
        return f"https://{self.user}:{self.password}@{_HOST}/{path}?sig={self.token}"

    def assert_not_in(self, text: str) -> None:
        for value in (self.user, self.password, self.token):
            assert value not in text


def _clean(path: str) -> str:
    return f"https://{_HOST}/{path}"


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


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real import with a stub embedding and no grouping, on REST and MCP."""
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    embedding.dimension = 384

    class _Pipeline(IngestionPipelineService):
        def __init__(self, operator: Operator, **kwargs: Any) -> None:
            kwargs["embedding_service"] = embedding
            super().__init__(operator, **kwargs)

        async def _run_grouping_phase(self, **_kwargs: Any) -> GroupingResult:
            return GroupingResult(
                connector_id="widgets-rest-1.0",
                groups_created=0,
                operations_assigned=0,
                operations_unassigned=0,
                llm_call_count=0,
                llm_duration_ms=0.0,
            )

    monkeypatch.setattr(rest_mod, "IngestionPipelineService", _Pipeline)
    monkeypatch.setattr(mcp_mod, "IngestionPipelineService", _Pipeline)


@pytest.fixture
def downloads() -> Iterator[list[httpx.Request]]:
    """Serve the files on a made-up public host and keep each request."""
    seen: list[httpx.Request] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = {"/widgets.yaml": _SPEC, "/other.yaml": _SPEC, "/changed.yaml": _CHANGED_SPEC}
        text = body.get(request.url.path)
        if text is None:
            return httpx.Response(404, text="not here")
        return httpx.Response(200, text=text, headers={"content-type": "application/yaml"})

    public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
    with (
        patch("meho_backplane.operations.ingest.openapi.socket.getaddrinfo", return_value=public),
        respx.mock(assert_all_called=False) as router,
    ):
        router.get(url__startswith=f"https://{_HOST}/").mock(side_effect=_answer)
        yield seen


def _person() -> Operator:
    return Operator(
        sub=f"op-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
        principal_kind=PrincipalKind.USER,
    )


def _reader_of_another_tenant() -> Operator:
    return Operator(
        sub=f"reader-{uuid.uuid4()}",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.OPERATOR,
        platform_admin=False,
        principal_kind=PrincipalKind.USER,
    )


def _body(uri: str, *, run_async: bool = False) -> IngestRequest:
    return IngestRequest.model_validate({**_CONNECTOR, "specs": [{"uri": uri}], "async": run_async})


async def _rest_import(operator: Operator, uri: str) -> str:
    """Run a foreground REST import; return the answer or the error as text."""
    try:
        answer = await rest_mod.ingest_endpoint(_body(uri), operator=operator)
    except HTTPException as exc:
        return json.dumps(exc.detail)
    return bytes(answer.body).decode()


async def _rest_background_import(operator: Operator, uri: str) -> str:
    """Run a background REST import to its end; return the job status as text."""
    started = await rest_mod.ingest_endpoint(_body(uri, run_async=True), operator=operator)
    job_id = uuid.UUID(json.loads(bytes(started.body))["job_id"])
    await rest_mod._background_tasks[job_id]
    status = await rest_mod.get_ingest_job_endpoint(job_id, operator=operator)
    return status.model_dump_json()


async def _mcp_import(operator: Operator, uri: str, *, run_async: bool) -> str:
    """Run an import with the MCP tool; return the answer, the job status or the error."""
    arguments = {**_CONNECTOR, "specs": [{"uri": uri}], "async": run_async}
    try:
        answer = await mcp_mod._ingest_handler(operator, arguments)
    except McpInvalidParamsError as exc:
        return json.dumps({"message": str(exc), "data": exc.data}, default=str)
    if not run_async:
        return json.dumps(answer, default=str)
    for task in list(mcp_mod._background_tasks):
        await task
    status = await mcp_mod._ingest_status_handler(operator, {"job_id": answer["job_id"]})
    return json.dumps(status, default=str)


async def _stored() -> str:
    """Every stored descriptor, file record and audit row, as text."""
    async with get_sessionmaker()() as session:
        rows: list[Any] = [
            *(await session.execute(select(EndpointDescriptor))).scalars(),
            *(await session.execute(select(SpecProvenance))).scalars(),
            *(await session.execute(select(AuditLog))).scalars(),
        ]
    return json.dumps(
        [{key: str(value) for key, value in vars(row).items()} for row in rows], default=str
    )


async def _addresses() -> tuple[list[list[str]], list[str]]:
    """The tags of each operation and the address of each file record."""
    async with get_sessionmaker()() as session:
        descriptors = (await session.execute(select(EndpointDescriptor))).scalars().all()
        records = (await session.execute(select(SpecProvenance))).scalars().all()
    return [row.tags for row in descriptors], sorted(row.uri for row in records)


@pytest.mark.parametrize(
    ("typed", "clean"),
    [
        ("https://u:p@h.test/a.yaml?t=1#x", "https://h.test/a.yaml"),
        ("https://u@h.test:8443/a.yaml", "https://h.test:8443/a.yaml"),
        ("https://u:p?a#b@h.test/a.yaml", "https://h.test/a.yaml"),
        ("https://h.test/a.yaml?t=1&u=2", "https://h.test/a.yaml"),
        ("https://h.test/x@y/a.yaml", "https://h.test/x@y/a.yaml"),
        ("spec:https://u:p@h.test/a.yaml?t=1", "spec:https://h.test/a.yaml"),
        ("file:///home/alice/a.yaml", "file:///home/alice/a.yaml"),
        ("docs:widgets/a.yaml", "docs:widgets/a.yaml"),
        ("spec:vcenter.yaml", "spec:vcenter.yaml"),
        ("widgets.yaml", "widgets.yaml"),
    ],
)
def test_the_clean_form_has_no_user_part_and_no_query_string(typed: str, clean: str) -> None:
    assert clean_spec_address(typed) == clean
    assert clean_spec_address(clean) == clean


async def test_a_rest_import_stores_and_shows_only_the_clean_address(
    downloads: list[httpx.Request],
) -> None:
    secret = _Secret.make()

    with capture_logs() as logs:
        answer = await _rest_import(_person(), secret.address("widgets.yaml"))
        review = await rest_mod.get_review_endpoint(
            "widgets-rest-1.0", operator=_reader_of_another_tenant(), prefer=None
        )

    assert '"inserted_count":1' in answer
    tags, records = await _addresses()
    assert tags == [[_clean("widgets.yaml"), f"spec:{_clean('widgets.yaml')}"]]
    assert records == [_clean("widgets.yaml")]
    assert [row.uri for row in review.provenance] == [_clean("widgets.yaml")]
    assert any(entry["event"] == "ingestion_pipeline_register_complete" for entry in logs)
    for text in (answer, review.model_dump_json(), await _stored(), repr(logs)):
        secret.assert_not_in(text)
    # The download itself used the address as typed.
    assert downloads and all(request.url.params["sig"] == secret.token for request in downloads)
    assert all("authorization" in request.headers for request in downloads)


async def test_a_background_rest_import_shows_only_the_clean_address(
    downloads: list[httpx.Request],
) -> None:
    secret = _Secret.make()

    with capture_logs() as logs:
        status = await _rest_background_import(_person(), secret.address("widgets.yaml"))

    assert '"status":"succeeded"' in status
    assert f'"spec_uris":["{_clean("widgets.yaml")}"]' in status
    for text in (status, await _stored(), repr(logs)):
        secret.assert_not_in(text)


@pytest.mark.parametrize("run_async", [False, True], ids=["foreground", "background"])
async def test_an_mcp_import_shows_only_the_clean_address(
    downloads: list[httpx.Request], run_async: bool
) -> None:
    secret = _Secret.make()

    with capture_logs() as logs:
        answer = await _mcp_import(_person(), secret.address("widgets.yaml"), run_async=run_async)

    assert '"inserted_count": 1' in answer
    _tags, records = await _addresses()
    assert records == [_clean("widgets.yaml")]
    for text in (answer, await _stored(), repr(logs)):
        secret.assert_not_in(text)


async def test_the_clash_error_shows_the_clean_address_on_every_path(
    downloads: list[httpx.Request],
) -> None:
    first, second = _Secret.make(), _Secret.make()
    await _rest_import(_person(), first.address("widgets.yaml"))

    with capture_logs() as logs:
        refusals = [
            await _rest_import(_person(), second.address("changed.yaml")),
            await _rest_background_import(_person(), second.address("changed.yaml")),
            await _mcp_import(_person(), second.address("changed.yaml"), run_async=False),
            await _mcp_import(_person(), second.address("changed.yaml"), run_async=True),
        ]

    for refusal in refusals:
        assert "OpIdCollision" in refusal or "op_id_collision" in refusal, refusal
        assert _clean("widgets.yaml") in refusal
        assert _clean("changed.yaml") in refusal
    assert any(entry.get("error_class") == "OpIdCollision" for entry in logs)
    for text in (*refusals, await _stored(), repr(logs)):
        first.assert_not_in(text)
        second.assert_not_in(text)


async def test_a_failed_download_names_only_the_clean_address(
    downloads: list[httpx.Request],
) -> None:
    secret = _Secret.make()

    with capture_logs() as logs:
        refusals = [
            await _rest_import(_person(), secret.address("missing.yaml")),
            await _rest_background_import(_person(), secret.address("missing.yaml")),
        ]

    for refusal in refusals:
        assert f"404 Not Found' for url '{_clean('missing.yaml')}'" in refusal, refusal
    for text in (*refusals, repr(logs)):
        secret.assert_not_in(text)


async def test_the_same_address_with_another_query_string_is_the_same_source(
    downloads: list[httpx.Request],
) -> None:
    await _rest_import(_person(), _Secret.make().address("widgets.yaml"))

    answer = await _rest_import(_person(), _Secret.make().address("widgets.yaml"))

    assert '"skipped_count":1' in answer
    _tags, records = await _addresses()
    assert records == [_clean("widgets.yaml")]


async def test_a_row_stored_with_the_full_address_counts_as_the_same_source(
    downloads: list[httpx.Request],
) -> None:
    earlier = _Secret.make()
    await _rest_import(_person(), earlier.address("widgets.yaml"))
    full = earlier.address("widgets.yaml")
    async with get_sessionmaker()() as session:
        await session.execute(update(EndpointDescriptor).values(tags=[full, f"spec:{full}"]))
        await session.execute(update(SpecProvenance).values(uri=full))
        await session.commit()

    later = _Secret.make()
    answer = await _rest_import(_person(), later.address("widgets.yaml"))

    assert '"inserted_count":0' in answer
    tags, records = await _addresses()
    assert records == [_clean("widgets.yaml")]
    later.assert_not_in(json.dumps(tags))


async def test_a_replacement_leaves_one_audit_row_with_the_clean_addresses(
    downloads: list[httpx.Request],
) -> None:
    person = _person()
    first, second = _Secret.make(), _Secret.make()
    await _rest_import(person, first.address("widgets.yaml"))

    await _rest_import(person, second.address("other.yaml"))

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == OP_SOURCE_REPLACED)))
            .scalars()
            .all()
        )
    assert [(row.operator_sub, row.payload) for row in rows] == [
        (
            person.sub,
            {
                "connector_id": "widgets-rest-1.0",
                "tenant_id": None,
                "replaced_sources": [_clean("widgets.yaml")],
                "source": _clean("other.yaml"),
            },
        )
    ]
    tags, records = await _addresses()
    assert records == [_clean("other.yaml")]
    assert tags == [[_clean("other.yaml"), f"spec:{_clean('other.yaml')}"]]


async def test_the_refusal_of_two_decisions_for_one_address_names_the_clean_address() -> None:
    secret = _Secret.make()
    body = IngestRequest.model_validate(
        {
            **_CONNECTOR,
            "specs": [
                {"uri": secret.address("widgets.yaml"), "content": _SPEC, "replaces": "a.yaml"},
                {"uri": _Secret.make().address("widgets.yaml"), "content": _SPEC},
            ],
        }
    )

    with pytest.raises(HTTPException) as refused:
        await rest_mod.ingest_endpoint(body, operator=_person())

    assert refused.value.status_code == 422
    assert repr(_clean("widgets.yaml")) in refused.value.detail
    secret.assert_not_in(refused.value.detail)
