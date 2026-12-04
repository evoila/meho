# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Vault client follows no redirect.

Two plain HTTP servers on the local host stand in for Vault and for a second
host. Vault answers one request with a redirect: to the second host, or to
another path on its own host. The call ends with a fixed sentence, and the
redirect address gets no request. This holds for a read and for the login,
for a person and for an agent, through ``dispatch()``. The unwrap client of
the satellite runner follows no redirect either.
"""

from __future__ import annotations

import json
import secrets
import threading
import uuid
from collections.abc import AsyncIterator, Iterator, MutableMapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.store_errors import STORE_REDIRECT_TEXT
from meho_backplane.connectors._shared.wrapped_creds import (
    WrappedCredentialBackend,
    WrappedCredentialError,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.connectors.vault import VaultConnector, register_vault_typed_operations
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.settings import get_settings

pytestmark = pytest.mark.asyncio

_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000f301")
_ITEM = f"tenants/{_TENANT}/app"
_DATA = f"/v1/secret/data/{_ITEM}"
_OTHER_ITEM = "/v1/secret/data/other/app"
_LOGIN = "/v1/auth/jwt/login"
_OTHER_LOGIN = "/v1/auth/other/login"
_CODES = [301, 302, 307, 308]


def _made_up(name: str) -> str:
    return "-".join(("made", "up", name, secrets.token_hex(6)))


@dataclass
class _Server:
    """What one stand-in server answers, and the paths it received."""

    redirect_from: str = ""
    redirect_status: int = 0
    redirect_to: str = ""
    fail_read: bool = False
    url: str = ""
    paths: list[str] = field(default_factory=list)
    login_reply: str = field(default_factory=lambda: _made_up("login"))


def _handler(state: _Server) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def _reply(self, status: int, payload: Any = None, location: str = "") -> None:
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            path = self.path.split("?", 1)[0]
            state.paths.append(path)
            if state.redirect_status and path == state.redirect_from:
                self._reply(state.redirect_status, location=state.redirect_to)
            elif path.endswith("/login"):
                auth = {"client_token": state.login_reply, "accessor": "a", "policies": []}
                self._reply(200, {"auth": {**auth, "lease_duration": 60}})
            elif path == "/v1/auth/token/revoke-self":
                self._reply(204)
            elif path == "/v1/sys/wrapping/unwrap":
                self._reply(200, {"data": {"user": "made-up-user"}})
            elif path.startswith("/v1/secret/data/") and state.fail_read:
                self._reply(500, {"errors": ["made-up failure"]})
            elif path.startswith("/v1/secret/data/"):
                meta = {"version": 1, "deletion_time": "", "destroyed": False}
                self._reply(200, {"data": {"data": {"user": "made-up-user"}, "metadata": meta}})
            else:
                self._reply(404, {"errors": []})

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

    return Handler


@dataclass
class _Servers:
    vault: _Server
    second: _Server


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Servers]:
    vault, second = _Server(), _Server()
    running = []
    for state, host in ((vault, "127.0.0.1"), (second, "localhost")):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
        state.url = f"http://{host}:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        running.append(server)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", vault.url)
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.setenv("MEHO_RUNNER_VAULT_ADDR", vault.url)
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    monkeypatch.delenv("VAULT_KV_TENANT_SCOPE_PREFIX", raising=False)
    get_settings.cache_clear()
    try:
        yield _Servers(vault, second)
    finally:
        for server in running:
            server.shutdown()
            server.server_close()
        get_settings.cache_clear()


@pytest.fixture
async def registered() -> AsyncIterator[None]:
    clear_registry()
    register_connector_v2(product="vault", version="1.x", impl_id="vault", cls=VaultConnector)
    reset_dispatcher_caches()
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_vault_typed_operations(embedding_service=embedding)
    yield
    reset_dispatcher_caches()
    clear_registry()


def _caller(kind: str) -> Operator:
    agent: dict[str, Any] = {}
    if kind == "agent":
        agent = {"principal_kind": PrincipalKind.AGENT, "client_id": "made-up-agent"}
    return Operator(
        sub=f"made-up-{kind}",
        raw_jwt=_made_up("jwt"),
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        token_checked=True,
        **agent,
    )


async def _read(kind: str) -> OperationResult:
    return await dispatch(
        operator=_caller(kind),
        connector_id="vault-1.x",
        op_id="vault.kv.read",
        target=None,
        params={"path": _ITEM},
    )


async def _audit_statuses() -> list[int | None]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(select(AuditLog).where(AuditLog.path == "vault.kv.read"))
        return [row.status_code for row in rows.scalars()]


def _assert_ended_at_redirect(result: OperationResult, servers: _Servers) -> None:
    assert result.status == "error", (result.status, result.error)
    assert STORE_REDIRECT_TEXT in (result.error or "")
    for shown in (servers.vault.url, servers.second.url, "127.0.0.1", "localhost", "other"):
        assert shown not in (result.error or "")


def _redirect_events(
    events: list[MutableMapping[str, Any]],
) -> list[MutableMapping[str, Any]]:
    return [event for event in events if event["event"] == "vault_redirect_not_followed"]


# ---------------------------------------------------------------------------
# A redirect to a second host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["person", "agent"])
@pytest.mark.parametrize("code", _CODES)
async def test_read_redirect_to_a_second_host_is_not_followed(
    servers: _Servers, registered: None, kind: str, code: int
) -> None:
    servers.vault.redirect_from = _DATA
    servers.vault.redirect_status = code
    servers.vault.redirect_to = f"{servers.second.url}{_DATA}?part=1"

    with capture_logs() as events:
        result = await _read(kind)

    _assert_ended_at_redirect(result, servers)
    assert servers.second.paths == []
    assert servers.vault.paths.count(_DATA) == 1
    logged = _redirect_events(events)
    assert [(e["store_status"], e["redirect_host"]) for e in logged] == [(code, "localhost")]
    assert "part" not in json.dumps(logged)
    assert _DATA not in json.dumps(logged)


@pytest.mark.parametrize("kind", ["person", "agent"])
@pytest.mark.parametrize("code", _CODES)
async def test_login_redirect_to_a_second_host_is_not_followed(
    servers: _Servers, registered: None, kind: str, code: int
) -> None:
    servers.vault.redirect_from = _LOGIN
    servers.vault.redirect_status = code
    servers.vault.redirect_to = f"{servers.second.url}{_LOGIN}"

    with capture_logs() as events:
        result = await _read(kind)

    _assert_ended_at_redirect(result, servers)
    assert servers.second.paths == []
    assert _DATA not in servers.vault.paths
    logged = _redirect_events(events)
    assert [(e["store_status"], e["redirect_host"]) for e in logged] == [(code, "localhost")]


# ---------------------------------------------------------------------------
# A redirect to another path on the same host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["person", "agent"])
@pytest.mark.parametrize("code", _CODES)
async def test_read_redirect_to_another_path_is_not_followed(
    servers: _Servers, registered: None, kind: str, code: int
) -> None:
    servers.vault.redirect_from = _DATA
    servers.vault.redirect_status = code
    servers.vault.redirect_to = _OTHER_ITEM

    with capture_logs() as events:
        result = await _read(kind)

    _assert_ended_at_redirect(result, servers)
    assert _OTHER_ITEM not in servers.vault.paths
    logged = _redirect_events(events)
    assert [(e["store_status"], e["redirect_host"]) for e in logged] == [(code, "127.0.0.1")]


@pytest.mark.parametrize("kind", ["person", "agent"])
@pytest.mark.parametrize("code", _CODES)
async def test_login_redirect_to_another_path_is_not_followed(
    servers: _Servers, registered: None, kind: str, code: int
) -> None:
    servers.vault.redirect_from = _LOGIN
    servers.vault.redirect_status = code
    servers.vault.redirect_to = _OTHER_LOGIN

    result = await _read(kind)

    _assert_ended_at_redirect(result, servers)
    assert _OTHER_LOGIN not in servers.vault.paths
    assert _DATA not in servers.vault.paths


# ---------------------------------------------------------------------------
# The audit row, and the unwrap client of the satellite runner
# ---------------------------------------------------------------------------


async def test_audit_row_is_the_row_of_a_failed_vault_call(
    servers: _Servers, registered: None
) -> None:
    servers.vault.fail_read = True
    failed = await _read("person")
    servers.vault.fail_read = False
    servers.vault.redirect_from = _DATA
    servers.vault.redirect_status = 307
    servers.vault.redirect_to = f"{servers.second.url}{_DATA}"
    redirected = await _read("person")

    assert failed.status == redirected.status == "error"
    statuses = await _audit_statuses()
    assert len(statuses) == 2
    assert statuses[0] == statuses[1]


@pytest.mark.parametrize("code", _CODES)
async def test_runner_unwrap_redirect_is_not_followed(servers: _Servers, code: int) -> None:
    servers.vault.redirect_from = "/v1/sys/wrapping/unwrap"
    servers.vault.redirect_status = code
    servers.vault.redirect_to = f"{servers.second.url}/v1/sys/wrapping/unwrap"

    with pytest.raises(WrappedCredentialError):
        await WrappedCredentialBackend().load_secret_data(
            _made_up("wrap"), _caller("person"), target_name="made-up-target"
        )

    assert servers.second.paths == []
