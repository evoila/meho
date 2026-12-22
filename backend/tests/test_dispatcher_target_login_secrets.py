# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Through ``dispatch``: a login secret a system repeats never reaches the caller or the audit row.

The mock connector reads the target's login from the (fake) secret store with
the real loader and repeats it in an answer, an error, or a vendor error body.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

import meho_backplane.operations.dispatcher as dispatcher_mod
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors import Connector, OperationResult, register_connector_v2
from meho_backplane.connectors._shared.vault_creds import load_basic_credentials
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.redaction.target_secrets import LOGIN_SECRET_MARK as MARK
from meho_backplane.settings import get_settings
from tests._vault_fakes import install_fake_client

# Made up for this test; no real login uses it.
_WORD = "Made-Up-" + "Word-7731"
_USER = "svc-made-up"
_BASIC = base64.b64encode(f"{_USER}:{_WORD}".encode()).decode()
_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a223")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b223")


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    async def set(self, name: str, value: Any, ex: int | None = None) -> None:
        self.values[name] = value if isinstance(value, bytes) else str(value).encode()

    async def get(self, name: str) -> bytes | None:
        return self.values.get(name)


class _Target:
    def __init__(self, tenant_id: uuid.UUID, target_id: uuid.UUID | None = None) -> None:
        self.product = "stub"
        self.version = "1.x"
        self.fingerprint = None
        self.preferred_impl_id = None
        self.id = target_id or uuid.uuid4()
        self.tenant_id = tenant_id
        self.name = "demo-system"
        self.host = "demo-system.example.test"
        self.port = 443
        self.auth_model = "shared_service_account"
        self.secret_ref = f"tenants/{tenant_id}/demo-system"
        self.extras: dict[str, Any] = {}


class _StubConnector(Connector):
    product = "stub"
    version = "1.x"
    impl_id = "stub-http"

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


async def _handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    """Log in (unless ``cached``) and repeat the login in the way ``mode`` names."""
    if not params.get("cached"):
        await load_basic_credentials(target, operator)
    mode = params["mode"]
    if mode == "answer":
        return {
            "debug": f"login text {_BASIC}",
            "items": [_WORD, "kept"],
            f"login {_WORD}": 1,
            "user": _USER,
        }
    if mode == "raise":
        raise RuntimeError(f"login refused for {_USER} with {_WORD}, header Basic {_BASIC}")
    if mode == "http_error":
        messages = [{"message": f"part {n}: {_WORD} {_BASIC} " + "x" * 900} for n in range(4)]
        request = httpx.Request("GET", "https://demo-system.example.test/api")
        response = httpx.Response(400, json={"messages": messages}, request=request)
        raise httpx.HTTPStatusError("HTTP 400", request=request, response=response)
    return OperationResult(
        op_id="stub.login.echo",
        status=mode,
        result={"seen": f"sent {_WORD}"},
        error=None if mode == "ok" else f"refused {_WORD}",
        extras={"note": f"Basic {_BASIC}"},
        duration_ms=1.0,
    )


@pytest.fixture(autouse=True)
async def _wired(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    # The store value ends with a line end, as a file written by hand often does.
    install_fake_client(monkeypatch, secret={"username": _USER, "password": _WORD + "\n"})
    register_connector_v2(product="stub", version="1.x", impl_id="stub-http", cls=_StubConnector)
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384
    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id="stub.login.echo",
        handler=_handler,
        summary="Made-up read for this test.",
        description="Read.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        when_to_use=None,
        embedding_service=embed,
    )
    yield
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, bytes]]:
    """What the result-handle store holds."""
    redis = _FakeRedis()
    reducer = JsonFluxReducer(store=ResultHandleStore(redis))  # type: ignore[arg-type]
    monkeypatch.setattr(dispatcher_mod, "_DEFAULT_REDUCER", reducer)
    yield redis.values


async def _call(target: _Target, mode: str, *, cached: bool = False) -> OperationResult:
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    return await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id="stub.login.echo",
        target=target,
        params={"mode": mode, "cached": cached},
    )


async def _audit_text() -> str:
    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == "stub.login.echo")))
            .scalars()
            .all()
        )
    assert rows
    return "".join(f"{row.payload}{row.raw_payload}" for row in rows)


def _assert_clean(text: str) -> None:
    assert _WORD not in text
    assert _BASIC not in text
    assert _BASIC.rstrip("=") not in text


async def test_an_answer_and_its_audit_row_hold_no_login_secret() -> None:
    result = await _call(_Target(_TENANT_A), "answer")
    assert result.status == "ok", result.error
    assert result.result == {
        "debug": f"login text {MARK}",
        "items": [MARK, "kept"],
        f"login {MARK}": 1,
        "user": _USER,
    }
    _assert_clean(await _audit_text())


async def test_a_call_on_a_cached_login_is_covered_too() -> None:
    target = _Target(_TENANT_A)
    await _call(target, "answer")
    result = await _call(target, "answer", cached=True)
    assert result.status == "ok", result.error
    _assert_clean(result.model_dump_json())
    error = await _call(target, "raise", cached=True)
    assert error.status == "error"
    _assert_clean(error.model_dump_json())
    _assert_clean(await _audit_text())


async def test_an_error_text_holds_no_login_secret() -> None:
    result = await _call(_Target(_TENANT_A), "raise")
    assert result.status == "error"
    assert MARK in result.extras["exception_message"]
    _assert_clean(result.model_dump_json())
    _assert_clean(await _audit_text())


async def test_a_stored_vendor_error_body_holds_no_login_secret(stored: dict[str, bytes]) -> None:
    result = await _call(_Target(_TENANT_A), "http_error")
    assert result.status == "error"
    assert result.handle is not None
    _assert_clean(result.model_dump_json())
    _assert_clean(await _audit_text())
    kept = b"".join(stored.values()).decode("utf-8", errors="replace")
    assert MARK in kept
    _assert_clean(kept)


@pytest.mark.parametrize("status", ["ok", "denied", "error"])
async def test_a_result_the_handler_builds_itself_is_scrubbed(status: str) -> None:
    result = await _call(_Target(_TENANT_A), status)
    assert result.status == status
    assert result.result == {"seen": f"sent {MARK}"}
    _assert_clean(result.model_dump_json())


async def test_another_tenant_never_gets_a_mark_from_this_tenants_secret() -> None:
    """A mark there would tell tenant B that its text holds tenant A's password."""
    shared_id = uuid.uuid4()
    await _call(_Target(_TENANT_A, shared_id), "answer")
    result = await _call(_Target(_TENANT_B, shared_id), "answer", cached=True)
    assert result.status == "ok", result.error
    assert result.result is not None
    assert result.result["items"] == [_WORD, "kept"]
