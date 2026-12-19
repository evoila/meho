# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored form of an import address, through the REST route and the MCP tool.

An address can hold a name and a password in front of the host, a token in
the query string and a fragment. MEHO stores none of them: it keeps the rest
of the address and a keyed mark. Every made-up value is built at run time,
and every address is on this machine (``localhost``). The files are sent as
inline content; only the test of a failed download asks a local test server.
A generated table of typed sources checks the rule as a whole.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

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
from meho_backplane.db.models import AuditLog, Base, EndpointDescriptor, SpecProvenance
from meho_backplane.main import app as main_app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations._validate import (
    compute_address_mark,
    compute_audit_digest_hash,
    compute_value_fingerprint,
)
from meho_backplane.operations.ingest import reset_job_registry_for_tests
from meho_backplane.operations.ingest._internals import OP_SOURCE_REPLACED
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.exceptions import UpstreamNotSpecError
from meho_backplane.operations.ingest.spec_address import (
    MAX_STORED_ADDRESS,
    UnreadableSpecAddressError,
    existing_stored_form,
    stored_spec_address,
)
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

#: The autouse fixtures this module takes from the MCP test fixtures.
__all__ = ["isolated_registry", "required_settings_env"]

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
        "meho_backplane.operations.ingest._upsert.encode_endpoint_texts",
        AsyncMock(side_effect=lambda texts, **_: [[0.25] * 384 for _ in texts]),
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
        set_llm_client_factory(_Llm)

    def ingest(
        self, uri: str, content: str, *, replaces: str | None = None, background: bool = False
    ) -> tuple[bool, str]:
        spec: dict[str, Any] = {"uri": uri, "content": content}
        if replaces is not None:
            spec["replaces"] = replaces
        response = self._client.post(
            "/api/v1/connectors/ingest",
            json={**_CONNECTOR, "specs": [spec], "async": background},
            headers={"Authorization": f"Bearer {self._token}"},
        )
        return response.status_code in (200, 202), response.text

    @contextlib.contextmanager
    def open(self) -> Iterator[None]:
        """Keep the app running between requests, so a background import can end."""
        with self._client:
            yield

    def job(self, job_id: str) -> dict[str, Any]:
        """The status of a background import once it has ended."""
        for _attempt in range(200):
            status = self._client.get(
                f"/api/v1/connectors/ingest/jobs/{job_id}",
                headers={"Authorization": f"Bearer {self._token}"},
            ).json()
            if status["status"] not in ("pending", "running"):
                return dict(status)
            time.sleep(0.05)
        raise AssertionError(status)


class _Mcp:
    """Imports through the MCP tool ``meho_connector_ingest``."""

    def __init__(self, client: TestClient) -> None:
        self._client = client
        set_llm_client_factory(_Llm)

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        call = {"name": name, "arguments": arguments}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        return dict(post_mcp(self._client, request).json())

    def ingest(self, uri: str, content: str, *, background: bool = False) -> tuple[bool, str]:
        spec = {"uri": uri, "content": content}
        body = self._call(
            "meho_connector_ingest", {**_CONNECTOR, "specs": [spec], "async": background}
        )
        return "error" not in body, json.dumps(body)

    @contextlib.contextmanager
    def open(self) -> Iterator[None]:
        """The MCP app runs already for the whole test."""
        yield

    def job(self, job_id: str) -> dict[str, Any]:
        """The status of a background import once it has ended."""
        for _attempt in range(200):
            body = self._call("meho_connector_ingest_status", {"job_id": job_id})
            status = json.loads(body["result"]["content"][0]["text"])
            if status["status"] not in ("pending", "running"):
                return dict(status)
            time.sleep(0.05)
        raise AssertionError(status)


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


def test_a_query_with_an_at_sign_and_no_slash_keeps_no_token(importer: Any) -> None:
    token = "t" + secrets.token_hex(8)
    typed = "https://localhost?contact=a" + "@" + "b&sig=" + token

    imported, answer = importer.ingest(typed, _FILE_C)

    assert imported, answer
    [(uri, _sha)] = _run(_records())
    assert uri.startswith("https://localhost;mark=")
    assert token not in answer + _run(_all_rows())


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("https://u" + ":" + "p@ss" + "@" + "localhost/x?y", "https://localhost/x;mark="),
        ("https://[::1]:8443/x?y", "https://[::1]:8443/x;mark="),
        ("https://localhost:8443/x#y", "https://localhost:8443/x;mark="),
    ],
    ids=["password-with-at-sign", "ipv6", "port"],
)
def test_the_stored_form_is_built_from_the_parts_the_download_reads(typed: str, kept: str) -> None:
    stored = stored_spec_address(typed)

    assert stored.startswith(kept)
    assert len(stored) == len(kept) + 16
    assert "ss" not in stored.split("://")[1].split("/")[0]


@pytest.mark.parametrize(
    "typed",
    [
        "https://[localhost/a.yaml",
        "https://localhost/get a.yaml" + chr(1),
        "https://256.1.1.1/api.yaml",
        "https://10.0.0.01/api.yaml",
        "https://[1:2]/api.yaml",
    ],
    ids=["unmatched-bracket", "control-character", "ipv4-256", "ipv4-leading-zero", "ipv6-short"],
)
def test_an_address_the_library_cannot_read_is_a_bad_request(importer: Any, typed: str) -> None:
    imported, error = importer.ingest(typed, _FILE_C)

    assert not imported
    assert "not a valid web address" in error
    assert _run(_records()) == []


@pytest.mark.parametrize(
    ("label", "sign"),
    [("api.yaml?x", "'?'"), ("a" + "@" + "b.yaml", "'@'"), ("//host/a.yaml", "'//'")],
    ids=["question-mark", "at-sign", "leading-slashes"],
)
def test_a_label_refusal_names_the_sign(importer: Any, label: str, sign: str) -> None:
    imported, error = importer.ingest(label, _FILE_C)

    assert not imported
    assert "spec label refused: it" in error and sign in error
    assert "web address" not in error
    assert _run(_records()) == []


@pytest.mark.parametrize(
    "label",
    ["my file.yaml", "file:///Users/me/My Specs/api.yaml", "file:///w/" + "@" + "scope/a.yaml"],
    ids=["space", "file-path-with-space", "file-path-with-at-sign"],
)
def test_a_label_with_a_space_or_a_file_path_with_an_at_sign_is_stored(
    importer: Any, label: str
) -> None:
    imported, answer = importer.ingest(label, _FILE_C)

    assert imported, answer
    assert [uri for uri, _sha in _run(_records())] == [label]


def test_a_typed_address_with_a_mark_is_a_bad_request(importer: Any) -> None:
    first = _Address("a.yaml")
    assert importer.ingest(first.typed, _FILE_A)[0]

    imported, error = importer.ingest(stored_spec_address(first.typed), _FILE_B)

    assert not imported
    assert "cannot end with ';mark='" in error
    assert len(_run(_records())) == 1


def test_an_unused_replaces_label_names_no_replaced_source() -> None:
    with respx.mock as router:
        rest = _Rest(router)
        response = rest._client.post(
            "/api/v1/connectors/ingest",
            json={
                **_CONNECTOR,
                "specs": [
                    {
                        "uri": "https://localhost/new.yaml",
                        "content": _FILE_C,
                        "replaces": "https://localhost/never-imported.yaml",
                    }
                ],
                "async": False,
            },
            headers={"Authorization": f"Bearer {rest._token}"},
        )

    assert response.status_code == 200, response.text
    assert _run(_replacement_rows()) == []


def test_every_stored_form_fits_in_replaces() -> None:
    base = "https://localhost/"
    typed = base + "x" * (2048 - len(base) - 1) + "?"

    stored = stored_spec_address(typed)

    assert len(typed) == 2048
    assert len(stored) <= MAX_STORED_ADDRESS
    assert SpecSource(uri=base + "y", replaces=stored).replaces == stored
    with pytest.raises(ValueError, match="at most"):
        SpecSource(uri=base + "y", replaces="x" * (MAX_STORED_ADDRESS + 1))


def test_a_failed_download_shows_no_text_of_the_other_server() -> None:
    token = "t" + secrets.token_hex(8)

    def _no_log(*_args: object) -> None:
        return None

    def _refuse(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(403, "Forbidden " + token)
        handler.end_headers()

    # The library calls the method ``do_GET``; the reason text holds the token.
    refusing_handler = type(
        "_Refuse",
        (http.server.BaseHTTPRequestHandler,),
        {"do_GET": _refuse, "log_message": _no_log},
    )

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), refusing_handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_address[1]}/a.yaml?sig={token}"

    def _download(uri: str) -> bytes:
        httpx.get(uri).raise_for_status()
        return b""

    try:
        with (
            patch.object(openapi_mod, "_download_spec_bytes", _download),
            pytest.raises(httpx.HTTPStatusError) as failed,
        ):
            openapi_mod._fetch_spec_bytes(address)
    finally:
        server.shutdown()
        server.server_close()

    assert "403 Forbidden" in str(failed.value)
    assert token not in str(failed.value)


def test_the_mark_of_one_input_differs_under_two_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    left_out = "u" + secrets.token_hex(4) + ":" + "p" + secrets.token_hex(6)
    marks = []
    for _key in range(2):
        monkeypatch.setenv("PARAMS_HASH_KEY", "k" + secrets.token_hex(16))
        get_settings.cache_clear()
        marks.append(compute_address_mark(left_out))

    assert marks[0] != marks[1]
    for mark in marks:
        assert len(mark) == 16 and int(mark, 16) >= 0
    # Under the last key, no other keyed digest of MEHO equals the mark.
    assert marks[1] not in compute_audit_digest_hash(left_out)
    assert marks[1] not in compute_value_fingerprint(left_out.encode("utf-8"))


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


def test_a_background_import_that_clashes_shows_no_made_up_value(
    importer: Any, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    with importer.open():
        first, second = _Address("a.yaml"), _Address("b.yaml")
        assert importer.ingest(first.typed, _FILE_A)[0]

        started, handle = importer.ingest(second.typed, _FILE_B, background=True)

        assert started, handle
        job_id = re.search(r'job_id\\?"\s*:\s*\\?"([0-9a-f-]{36})', handle)
        assert job_id is not None, handle
        status = importer.job(job_id.group(1))
    assert status["status"] == "failed"
    assert "op_id collision" in json.dumps(status)
    seen = handle + json.dumps(status) + "".join(capfd.readouterr()) + caplog.text
    for value in (*first.values, *second.values):
        assert value not in seen


def test_a_replaces_label_whose_source_lost_no_operation_is_in_no_audit_row() -> None:
    first = "https://localhost/a.yaml?sig=" + secrets.token_hex(6)
    with respx.mock as router:
        rest = _Rest(router)
        assert rest.ingest(first, _spec("A", {"/a": "only in A"}))[0]
        stored_first = stored_spec_address(first)

        imported, answer = rest.ingest(
            "https://localhost/b.yaml", _spec("B", {"/b": "only in B"}), replaces=stored_first
        )

    assert imported, answer
    assert _run(_replacement_rows()) == []
    assert stored_first in [uri for uri, _sha in _run(_records())]


def test_a_refused_media_type_shows_only_a_strict_type() -> None:
    token = "t" + secrets.token_hex(8)
    shown = []
    for header in ("text/html; q=" + token, "text/" + token + " html", token):
        with pytest.raises(UpstreamNotSpecError) as refused:
            openapi_mod._reject_non_spec_content_type(
                upstream_url="https://localhost/a.yaml", content_type=header
            )
        shown.append(str(refused.value))
    assert "text/html" in shown[0]
    assert "unknown" in shown[1]
    assert token not in " ".join(shown)


def test_an_internationalized_host_works_on_a_second_pass_and_in_replaces() -> None:
    typed = "https://bücher.localhost/a.yaml?sig=" + secrets.token_hex(6)
    punycode = "https://xn--bcher-kva.localhost/a.yaml"

    stored = stored_spec_address(typed)

    assert stored.startswith(punycode + ";mark=")
    assert stored_spec_address(stored) == stored
    assert stored_spec_address(punycode) == punycode
    spec = SpecSource(uri="https://localhost/z.yaml", content=_FILE_C, replaces=stored)
    assert spec.with_stored_address().replaces == stored


def test_a_too_long_address_is_refused_with_its_length() -> None:
    host = ".".join(["ü"] * 12) + ".localhost"
    typed = "https://" + host + "/" + "x" * (2048 - 8 - len(host) - 3) + "?v"
    assert len(typed) == 2048

    with pytest.raises(ValueError, match=r"too long: its stored form has \d+ characters"):
        stored_spec_address(typed)


def _made(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


def _generated_table() -> list[tuple[str, list[str]]]:
    """Typed sources built from parts, each with the made-up values it holds."""
    logins: list[tuple[str, list[str]]] = [("", [])]
    for extra in ("", "@" + "x", "%40" + "x", ":" + "x", "/" + "x", "?" + "x", "#" + "x"):
        name, word = _made("n"), _made("p")
        logins.append((name + ":" + word + extra + "@", [name, word]))
    hosts = ["localhost", "127.0.0.1", "[::1]", "LOCALHOST", "bücher.localhost"]
    hosts += ["xn--bcher-kva.localhost", "h_x.localhost"]
    # IP literals the web library refuses.
    hosts += ["256.1.1.1", "10.0.0.01", "[1:2]"]
    schemes = ["https://", "http://", "HTTPS://", "Http://", "", "//", "https:/", "https:"]
    schemes.append("ftp://")
    paths = ["", "/", "/api.yaml", "/a%20b.yaml"]
    table: list[tuple[str, list[str]]] = []
    for scheme in schemes:
        for login, secret in logins:
            for host in hosts:
                for port in ("", ":8443", ":443"):
                    token, part = _made("t"), _made("f")
                    tails = [
                        ("", []),
                        ("?", []),
                        ("#", []),
                        ("?sig=" + token, [token]),
                        ("?c=a" + "@" + "b&sig=" + token, [token]),
                        ("#" + part, [part]),
                        ("?sig=" + token + "#" + part, [token, part]),
                    ]
                    tail, values = tails[len(table) % len(tails)]
                    path = paths[len(table) % len(paths)]
                    table.append((f"{scheme}{login}{host}{port}{path}{tail}", secret + values))
    # An empty path and "/" side by side, with and without a query.
    for head in ("https://localhost", "http://127.0.0.1:8443", "https://[::1]"):
        for path in ("", "/"):
            for tail in ("", "?x", "#y"):
                table.append((head + path + tail, []))
    labels = ["api.yaml", "my file.yaml", "spec:pack", "file:///tmp/a.yaml"]
    labels += ["file:///Users/me/My Specs/api.yaml", "file:///work/" + "@" + "scope/api.yaml"]
    labels += ["api.yaml?", "api.yaml#", "a" + "@" + "b.yaml", "//x/y.yaml", "a\tb.yaml"]
    labels += ["file://host" + "@" + "x/a.yaml", "docs:v/a.yaml?x"]
    # Only U+0020 of the spaces; no control, line or paragraph separator.
    labels += ["a" + chr(code) + "b.yaml" for code in (0x2028, 0x2029, 0x85, 0x90, 0xA0, 0x3000)]
    table += [(label, []) for label in labels]
    return table


def test_every_generated_source_is_refused_or_stored_safely() -> None:
    """The fixed refusal, or a stored form with the four properties; the migration too."""
    table = _generated_table()
    stored_by_text: dict[str, str] = {}
    migration_fixed = 0
    for typed, values in table:
        migrated = existing_stored_form(typed)
        assert not any(value in migrated for value in values), typed
        assert existing_stored_form(migrated) == migrated, typed
        try:
            stored = stored_spec_address(typed)
        except UnreadableSpecAddressError as refused:
            web = typed.lower().startswith(("http:", "https:"))
            text = str(refused)
            if web:
                assert text == "spec URI is not a valid web address", typed
            else:
                assert text.startswith("spec label refused: it "), typed
                assert "web address" not in text, typed
            migration_fixed += migrated.startswith("unreadable-address;mark=")
            continue
        assert not any(value in stored for value in values), typed  # (1)
        spec = SpecSource(uri="https://localhost/z.yaml", replaces=stored)
        assert spec.with_stored_address().replaces == stored, typed  # (2)
        assert existing_stored_form(stored) == existing_stored_form(typed), typed
        stored_by_text[typed] = stored
        assert migrated == stored, typed  # (4)
    assert len(set(stored_by_text.values())) == len(stored_by_text)  # (3)
    print(
        f"generated {len(table)}, accepted {len(stored_by_text)}, "
        f"refused {len(table) - len(stored_by_text)}, migration fixed text {migration_fixed}"
    )
    assert len(table) > 300 and 0 < len(stored_by_text) < len(table)


def test_a_sample_of_the_generated_table_through_the_route() -> None:
    sample = _generated_table()[::37]
    with respx.mock as router:
        rest = _Rest(router)
        for typed, values in sample:
            imported, answer = rest.ingest(typed, _FILE_C)
            records = [uri for uri, _sha in _run(_records())]
            _run(_forget_imports())
            try:
                stored = stored_spec_address(typed)
            except UnreadableSpecAddressError:
                assert not imported, typed
                assert "not a valid web address" in answer or "spec label refused" in answer
                assert records == []
                continue
            assert imported, (typed, answer)
            assert records == [stored]
            assert not any(value in answer for value in values), typed


async def _forget_imports() -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(delete(EndpointDescriptor))
        await session.execute(delete(SpecProvenance))


def test_one_import_works_out_its_mark_once(importer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[int] = []
    scrypt = hashlib.scrypt

    def _counted(*args: Any, **kwargs: Any) -> bytes:
        runs.append(1)
        return scrypt(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", _counted)

    assert importer.ingest(_Address("a.yaml").typed, _FILE_C)[0]

    assert len(runs) == 1


@pytest.mark.parametrize(
    "replaces",
    [
        "https://n" + ":" + "p" + "@" + "localhost/a.yaml;mark=" + "0" * 16,
        "api" + chr(1) + ".yaml;mark=" + "0" * 16,
        "https:/n" + ":" + "p" + "@" + "localhost/a.yaml;mark=" + "0" * 16,
        "api" + chr(0x2028) + ".yaml;mark=" + "0" * 16,
    ],
    ids=["name-and-password", "control-character", "one-slash", "line-separator"],
)
def test_a_replaces_value_with_a_mark_gets_the_same_checks(replaces: str) -> None:
    spec = SpecSource(uri="https://localhost/z.yaml", replaces=replaces)

    with pytest.raises(ValueError, match="spec"):
        spec.with_stored_address()


@pytest.mark.parametrize("code", [0x2028, 0x2029, 0x85, 0x90, 0xA0, 0x3000, 0x0A])
def test_a_label_with_a_line_break_or_another_space_is_refused_on_one_line(code: int) -> None:
    with pytest.raises(UnreadableSpecAddressError) as refused:
        stored_spec_address("api" + chr(code) + ".yaml")

    text = str(refused.value)
    assert text.startswith(f"spec label refused: it holds the character U+{code:04X}.")
    assert len(text.splitlines()) == 1 and chr(code) not in text


def test_an_empty_source_says_so() -> None:
    with pytest.raises(UnreadableSpecAddressError, match="the source is empty"):
        stored_spec_address("")
    assert existing_stored_form("").startswith("unreadable-address;mark=")


def _plain_transport(_pin: object) -> httpx.HTTPTransport:
    """A transport that dials 127.0.0.1 as asked (the test server is local)."""
    return httpx.HTTPTransport()


def test_a_redirect_to_an_address_the_library_cannot_read_is_a_download_error() -> None:
    """A redirect target the library cannot read: a download error in MEHO's words."""

    def _redirect(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(302)
        handler.send_header("Location", "http://[1:2]/a.yaml")
        handler.end_headers()

    def _no_log(*_args: object) -> None:
        return None

    redirecting_handler = type(
        "_Redirect",
        (http.server.BaseHTTPRequestHandler,),
        {"do_GET": _redirect, "log_message": _no_log},
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), redirecting_handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with (
            patch.object(openapi_mod, "_assert_fetchable_remote_url"),
            patch.object(openapi_mod, "build_pinned_sync_transport", _plain_transport),
            pytest.raises(httpx.HTTPError) as failed,
        ):
            openapi_mod._fetch_spec_bytes(f"http://127.0.0.1:{server.server_address[1]}/a")
    finally:
        server.shutdown()
        server.server_close()

    assert "broke the HTTP rules" in str(failed.value)
    assert "1:2" not in str(failed.value)
