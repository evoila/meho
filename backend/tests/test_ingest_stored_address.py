# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored form of an import address, through the REST route and the MCP tool.

An address can hold a name and a password in front of the host, a token in
the query string and a fragment. MEHO stores none of them: it keeps the rest
of the address and a keyed mark. Every made-up value is built at run time,
and every address is on this machine (``localhost``); the files are sent as
inline content, so nothing is downloaded.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import meho_backplane.operations.ingest.openapi as openapi_mod
from meho_backplane.api.v1.connectors_ingest import (
    default_llm_client_factory,
    set_llm_client_factory,
)
from meho_backplane.api.v1.connectors_ingest import router as ingest_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, Base, SpecProvenance
from meho_backplane.main import app as main_app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations.ingest import reset_job_registry_for_tests
from meho_backplane.operations.ingest._internals import OP_SOURCE_REPLACED
from meho_backplane.operations.ingest.spec_address import stored_spec_address
from meho_backplane.settings import get_settings
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.mcp_test_fixtures import (
    build_operator,
    isolated_registry,
    post_mcp,
    required_settings_env,
)

#: The MCP tool list and settings fixtures, used by name (autouse).
_AUTOUSE_FIXTURES = (isolated_registry, required_settings_env)

_CONNECTOR = {"product": "zzaddr", "version": "1.0", "impl_id": "zzaddr-rest"}


def _spec(title: str, paths: dict[str, str]) -> str:
    body = "".join(
        f"  {path}:\n    get:\n      summary: {summary}\n"
        "      responses:\n        '200':\n          description: ok\n"
        for path, summary in paths.items()
    )
    return f"openapi: 3.0.3\ninfo:\n  title: {title}\n  version: '1'\npaths:\n{body}"


_FILE_A = _spec("A", {"/a": "only in A", "/shared": "text of A"})
_FILE_B = _spec("B", {"/b": "only in B", "/shared": "text of B"})
_FILE_C = _spec("C", {"/c": "only in C"})


class _Address:
    """A made-up address on this machine with a name, a password, a token and a fragment."""

    def __init__(self, file: str) -> None:
        self.values = [
            "u" + secrets.token_hex(4),
            "p" + secrets.token_hex(6),
            "t" + secrets.token_hex(8),
            "f" + secrets.token_hex(4),
        ]
        authority = self.values[0] + ":" + self.values[1] + "@" + "localhost"
        self.typed = (
            "https://"
            + authority
            + "/get?path="
            + file
            + "&sig="
            + self.values[2]
            + "#"
            + self.values[3]
        )


class _Llm:
    async def generate_json(self, *, system_prompt: str, user_prompt: str, **_: Any) -> str:
        if "ropose" in system_prompt:
            return '[{"group_key": "g", "name": "G", "when_to_use": "Use these."}]'
        return "{}"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("PARAMS_HASH_KEY", "k" + secrets.token_hex(16))
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_job_registry_for_tests()
    with patch(
        "meho_backplane.operations.ingest._upsert.encode_endpoint_text",
        AsyncMock(return_value=[0.25] * 384),
    ):
        yield
    set_llm_client_factory(default_llm_client_factory)
    reset_job_registry_for_tests()
    clear_jwks_cache()
    get_settings.cache_clear()


class _Rest:
    """Imports through ``POST /api/v1/connectors/ingest`` with a real signed token."""

    def __init__(self, router: respx.MockRouter) -> None:
        key = make_rsa_keypair("kid-address")
        mock_discovery_and_jwks(router, public_jwks(key))
        self._token = mint_token(
            key,
            sub="op-person",
            tenant_role=TenantRole.TENANT_ADMIN.value,
            tenant_id=str(uuid.uuid4()),
            platform_admin=True,
        )
        app = FastAPI()
        app.add_middleware(AuditMiddleware)
        app.add_middleware(RequestContextMiddleware)
        app.include_router(ingest_router)
        self._client = TestClient(app)
        set_llm_client_factory(lambda: _Llm())

    def ingest(self, uri: str, content: str) -> tuple[bool, str]:
        response = self._client.post(
            "/api/v1/connectors/ingest",
            json={**_CONNECTOR, "specs": [{"uri": uri, "content": content}], "async": False},
            headers={"Authorization": f"Bearer {self._token}"},
        )
        return response.status_code == 200, response.text


class _Mcp:
    """Imports through the MCP tool ``meho_connector_ingest``."""

    def __init__(self, client: TestClient) -> None:
        self._client = client
        set_llm_client_factory(lambda: _Llm())

    def ingest(self, uri: str, content: str) -> tuple[bool, str]:
        body = post_mcp(
            self._client,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "meho_connector_ingest",
                    "arguments": {**_CONNECTOR, "specs": [{"uri": uri, "content": content}]},
                },
            },
        ).json()
        return "error" not in body, json.dumps(body)


@pytest.fixture(params=["rest", "mcp"])
def importer(request: pytest.FixtureRequest) -> Iterator[Any]:
    if request.param == "rest":
        with respx.mock as router:
            yield _Rest(router)
        return
    operator = build_operator(TenantRole.TENANT_ADMIN, platform_admin=True)

    async def _verified() -> Operator:
        return operator

    main_app.dependency_overrides[verify_mcp_jwt_and_bind] = _verified
    try:
        with TestClient(main_app) as client:
            yield _Mcp(client)
    finally:
        main_app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


async def _all_rows() -> str:
    lines = []
    async with get_sessionmaker()() as session:
        for table in Base.metadata.sorted_tables:
            lines += [repr(tuple(row)) for row in (await session.execute(select(table))).all()]
    return "\n".join(lines)


async def _records() -> list[tuple[str, str]]:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(SpecProvenance))).scalars().all()
    return sorted((row.uri, row.sha256) for row in rows)


async def _replacement_rows() -> list[dict[str, Any]]:
    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == OP_SOURCE_REPLACED)))
            .scalars()
            .all()
        )
    return [row.payload for row in rows]


def _run(coroutine: Any) -> Any:
    import asyncio

    return asyncio.run(coroutine)


def test_no_left_out_value_is_stored_shown_or_logged(
    importer: Any, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    first, second = _Address("a.yaml"), _Address("b.yaml")

    imported, answer = importer.ingest(first.typed, _FILE_A)
    refused, error = importer.ingest(second.typed, _FILE_B)

    assert imported, answer
    assert not refused and "op_id_collision" in error
    stored = stored_spec_address(first.typed)
    assert ";mark=" in stored and stored in answer + error + _run(_all_rows())
    seen = answer + error + _run(_all_rows()) + "".join(capfd.readouterr()) + caplog.text
    for value in (*first.values, *second.values):
        assert value not in seen


def test_two_files_that_differ_only_in_the_query_stay_apart(importer: Any) -> None:
    a, b, c = _Address("a.yaml"), _Address("b.yaml"), _Address("c.yaml")

    assert importer.ingest(a.typed, _FILE_A)[0]
    # The same operation from another file: a clash, the first file stays.
    assert not importer.ingest(b.typed, _FILE_B)[0]
    # No common operation: two sources, both checksums kept.
    assert importer.ingest(c.typed, _FILE_C)[0]

    assert [uri for uri, _sha in _run(_records())] == sorted(
        [stored_spec_address(a.typed), stored_spec_address(c.typed)]
    )
    assert len({sha for _uri, sha in _run(_records())}) == 2


def test_a_fresh_link_for_the_same_file_is_the_same_source_by_checksum(importer: Any) -> None:
    old, fresh = _Address("a.yaml"), _Address("a.yaml")

    assert importer.ingest(old.typed, _FILE_A)[0]
    assert importer.ingest(fresh.typed, _FILE_A)[0]

    assert [uri for uri, _sha in _run(_records())] == [stored_spec_address(fresh.typed)]
    [row] = _run(_replacement_rows())
    assert row["replaced_sources"] == [stored_spec_address(old.typed)]
    assert row["source"] == stored_spec_address(fresh.typed)


def test_the_route_refuses_an_address_the_web_library_cannot_read() -> None:
    with respx.mock as router, patch.object(openapi_mod, "_assert_fetchable_remote_url"):
        rest = _Rest(router)
        bad = "https://localhost/get a.yaml" + chr(1)
        response = rest._client.post(
            "/api/v1/connectors/ingest",
            json={**_CONNECTOR, "specs": [{"uri": bad}], "async": False},
            headers={"Authorization": f"Bearer {rest._token}"},
        )
    assert response.status_code == 400
    assert "not a valid web address" in response.text


def test_a_failed_download_names_the_stored_form() -> None:
    address = _Address("a.yaml")
    request = httpx.Request("GET", address.typed)
    error = httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(404, request=request)
    )

    text = openapi_mod._status_error_text(error)

    assert "404" in text
    for value in address.values:
        assert value not in text


def test_the_mark_is_the_same_in_two_app_instances_with_the_same_key() -> None:
    address = _Address("a.yaml").typed
    code = (
        "import sys;"
        "from meho_backplane.operations.ingest.spec_address import stored_spec_address;"
        "print(stored_spec_address(sys.argv[1]))"
    )
    env = {**os.environ, "PARAMS_HASH_KEY": "k" + secrets.token_hex(16)}

    def run(environment: dict[str, str]) -> str:
        return (
            subprocess.run(
                [sys.executable, "-c", code, address],
                env=environment,
                capture_output=True,
                text=True,
                check=True,
            )
            .stdout.strip()
            .splitlines()[-1]
        )

    first, second = run(env), run(env)
    other_key = run({**env, "PARAMS_HASH_KEY": "k" + secrets.token_hex(16)})

    assert first == second
    assert first.startswith("https://localhost/get;mark=")
    assert other_key != first
