# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Through ``dispatch``: a login secret a system repeats never reaches the caller or the audit row.

The mock connector reads the target's login from the (fake) secret store with
the real loader and repeats it in an answer, an error, or a vendor error body.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

import meho_backplane.operations.dispatcher as dispatcher_mod
import meho_backplane.redaction.target_secrets as target_secrets_mod
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors import Connector, OperationResult, register_connector_v2
from meho_backplane.connectors._shared.secret_readers import SecretReaders
from meho_backplane.connectors._shared.vault_creds import (
    load_basic_credentials,
    load_vault_secret_data,
)
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import (
    dispatch,
    register_composite_operation,
    register_typed_operation,
    reset_dispatcher_caches,
)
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


_CONCURRENT_EVENTS: tuple[asyncio.Event, asyncio.Event] | None = None
_LRU_READERS: SecretReaders | None = None


async def _concurrent_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    assert _CONCURRENT_EVENTS is not None
    call_a_started, call_b_logged_in = _CONCURRENT_EVENTS
    if params["role"] == "waiter":
        # Started before any secret was cached; waits until the sibling call
        # loads Vault and populates the connector cache, then reuses it.
        call_a_started.set()
        await call_b_logged_in.wait()
        return {"seen": f"waiter {_WORD} {_BASIC}"}
    await call_a_started.wait()
    await load_basic_credentials(target, operator)
    call_b_logged_in.set()
    return {"seen": f"loader {_WORD} {_BASIC}"}


async def _lru_cached_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    del params
    assert _LRU_READERS is not None
    if not _LRU_READERS.has_read(target, operator):
        await load_basic_credentials(target, operator)
        _LRU_READERS.record(target, operator)
    return {"seen": f"cached {_WORD} {_BASIC}"}


async def _handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    """Log in (unless ``cached``) and repeat the login in the way ``mode`` names."""
    if params.get("raw_load"):
        await load_vault_secret_data(target, operator)
    elif not params.get("cached"):
        await load_basic_credentials(target, operator)
    mode = params["mode"]
    if mode == "empty_none":
        return None
    if mode == "empty_list":
        return []
    if mode == "empty_dict":
        return {}
    if mode == "non_text":
        return 123
    if mode == "ok_no_strings":
        return OperationResult(
            op_id="stub.login.echo",
            status="ok",
            result=None,
            error=None,
            extras={},
            duration_ms=1.0,
        )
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


async def _call(
    target: _Target,
    mode: str,
    *,
    cached: bool = False,
    raw_load: bool = False,
) -> OperationResult:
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
        params={"mode": mode, "cached": cached, "raw_load": raw_load},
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
    assert isinstance(result.result, dict)
    assert result.result["items"] == [_WORD, "kept"]


@pytest.mark.parametrize(
    "mode",
    ["empty_none", "empty_list", "empty_dict", "non_text", "ok_no_strings"],
)
async def test_incomplete_secret_read_fails_closed_even_for_empty_or_ok_results(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    install_fake_client(monkeypatch, secret={"pin": 10**5000})
    result = await _call(_Target(_TENANT_A), mode, raw_load=True)
    assert result.status == "error"
    assert result.result is None


async def test_fixed_secret_recovers_cleanly_after_incomplete_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _Target(_TENANT_A)
    install_fake_client(monkeypatch, secret={"pin": 10**5000})
    broken = await _call(target, "ok_no_strings", raw_load=True)
    assert broken.status == "error"

    install_fake_client(monkeypatch, secret={"username": _USER, "password": _WORD})
    recovered = await _call(target, "answer")
    assert recovered.status == "ok", recovered.error
    _assert_clean(recovered.model_dump_json())

    cached = await _call(target, "answer", cached=True)
    assert cached.status == "ok", cached.error
    _assert_clean(cached.model_dump_json())


async def test_concurrent_login_creation_scrubs_in_flight_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tests.test_dispatcher_target_login_secrets._CONCURRENT_EVENTS",
        (asyncio.Event(), asyncio.Event()),
    )
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384

    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id="stub.login.concurrent",
        handler=_concurrent_handler,
        summary="Concurrent login test.",
        description="Read.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        when_to_use=None,
        embedding_service=embed,
    )

    target = _Target(_TENANT_A)
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    res_a, res_b = await asyncio.gather(
        dispatch(
            operator=operator,
            connector_id="stub-http-1.x",
            op_id="stub.login.concurrent",
            target=target,
            params={"role": "waiter"},
        ),
        dispatch(
            operator=operator,
            connector_id="stub-http-1.x",
            op_id="stub.login.concurrent",
            target=target,
            params={"role": "loader"},
        ),
    )
    assert res_a.status == "ok", res_a.error
    assert res_b.status == "ok", res_b.error
    assert res_a.result == {"seen": f"waiter {MARK} {MARK}"}
    assert res_b.result == {"seen": f"loader {MARK} {MARK}"}
    _assert_clean(res_a.model_dump_json())
    _assert_clean(res_b.model_dump_json())


async def test_warm_connector_cache_still_scrubs_after_lru_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(target_secrets_mod, "MAX_KEPT_TARGETS", 2)
    monkeypatch.setattr(
        "tests.test_dispatcher_target_login_secrets._LRU_READERS",
        SecretReaders(),
    )
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384

    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id="stub.login.lru",
        handler=_lru_cached_handler,
        summary="LRU eviction test.",
        description="Read.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        when_to_use=None,
        embedding_service=embed,
    )

    t1 = _Target(_TENANT_A)
    t2 = _Target(_TENANT_A)
    t3 = _Target(_TENANT_A)
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
    )
    first = await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id="stub.login.lru",
        target=t1,
        params={},
    )
    assert first.status == "ok", first.error
    assert first.result == {"seen": f"cached {MARK} {MARK}"}

    # Fill and overflow the global LRU with two other targets so t1 is evicted.
    await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id="stub.login.lru",
        target=t2,
        params={},
    )
    await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id="stub.login.lru",
        target=t3,
        params={},
    )
    assert target_secrets_mod._key(t1) not in target_secrets_mod._kept

    # Calling t1 again hits SecretReaders (no Vault read) and must still scrub.
    second = await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id="stub.login.lru",
        target=t1,
        params={},
    )
    assert second.status == "ok", second.error
    assert second.result == {"seen": f"cached {MARK} {MARK}"}
    _assert_clean(second.model_dump_json())


async def _composite_error_handler(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    dispatch_child: Any,
) -> dict[str, Any]:
    del dispatch_child
    await load_basic_credentials(target, operator)
    secret_word = params["secret_word"]
    return {
        "status": params["envelope_status"],
        "issues": [
            {
                "severity": "error",
                "message": f"step failed with {secret_word}",
            }
        ],
    }


@pytest.mark.parametrize(
    ("secret_word", "envelope_status", "expected_error_code"),
    [
        ("error", "create_error", "create_error"),
        ("error", "error", "composite_error"),
        ("issues", "create_error", "create_error"),
    ],
)
async def test_composite_terminal_error_stays_error_when_password_matches_control_field(
    monkeypatch: pytest.MonkeyPatch,
    secret_word: str,
    envelope_status: str,
    expected_error_code: str,
) -> None:
    install_fake_client(monkeypatch, secret={"username": _USER, "password": secret_word})
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384
    op_id = f"stub.composite.fail.{secret_word}.{envelope_status}"
    await register_composite_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id=op_id,
        handler=_composite_error_handler,
        summary="Composite terminal-error test.",
        description="Returns a failing issues list.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
        when_to_use=None,
        embedding_service=embed,
    )
    target = _Target(_TENANT_A)
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    result = await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id=op_id,
        target=target,
        params={"secret_word": secret_word, "envelope_status": envelope_status},
    )
    assert result.status == "error"
    assert result.extras["error_code"] == expected_error_code
    assert isinstance(result.result, dict)
    if secret_word == "issues":
        assert "issues" not in result.result
        assert MARK in result.result
        assert result.result[MARK] == [{"severity": "error", "message": f"step failed with {MARK}"}]
    else:
        assert result.result["issues"] == [
            {"severity": MARK, "message": f"step failed with {MARK}"}
        ]
        if envelope_status == "error":
            assert result.result["status"] == MARK

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == op_id))).scalars().all()
        )
    assert len(rows) == 1
    assert rows[0].status_code == 500
    assert rows[0].payload is not None
    assert rows[0].payload["result_status"] == "error"
    error_payload = rows[0].payload["error"]
    assert isinstance(error_payload, dict)
    assert error_payload["error_code"] == expected_error_code
    assert rows[0].raw_payload == result.result


class _CompositeIssueModel(BaseModel):
    severity: str
    message: str


class _CompositeErrorEnvelopeModel(BaseModel):
    status: str
    issues: tuple[_CompositeIssueModel, ...]


async def _composite_non_dict_error_handler(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    dispatch_child: Any,
) -> Any:
    del dispatch_child
    await load_basic_credentials(target, operator)
    secret_word = params["secret_word"]
    envelope_status = params["envelope_status"]
    if params["return_shape"] == "pydantic":
        return _CompositeErrorEnvelopeModel(
            status=envelope_status,
            issues=(
                _CompositeIssueModel(
                    severity="error",
                    message=f"step failed with {secret_word}",
                ),
            ),
        )
    return {
        "status": envelope_status,
        "issues": (
            {
                "severity": "error",
                "message": f"step failed with {secret_word}",
            },
        ),
    }


@pytest.mark.parametrize("return_shape", ["pydantic", "tuple"])
@pytest.mark.parametrize(
    ("secret_word", "envelope_status", "expected_error_code"),
    [
        ("error", "create_error", "create_error"),
        ("error", "error", "composite_error"),
        ("issues", "create_error", "create_error"),
    ],
)
async def test_composite_terminal_error_normalizes_pydantic_and_tuple_before_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
    return_shape: str,
    secret_word: str,
    envelope_status: str,
    expected_error_code: str,
) -> None:
    install_fake_client(monkeypatch, secret={"username": _USER, "password": secret_word})
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384
    op_id = f"stub.composite.fail.{return_shape}.{secret_word}.{envelope_status}"
    await register_composite_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id=op_id,
        handler=_composite_non_dict_error_handler,
        summary="Composite non-dict terminal-error test.",
        description="Returns a Pydantic model or tuple-issues failing envelope.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
        when_to_use=None,
        embedding_service=embed,
    )
    target = _Target(_TENANT_A)
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    result = await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id=op_id,
        target=target,
        params={
            "return_shape": return_shape,
            "secret_word": secret_word,
            "envelope_status": envelope_status,
        },
    )
    assert result.status == "error"
    assert result.extras["error_code"] == expected_error_code
    assert isinstance(result.result, dict)
    if secret_word == "issues":
        assert "issues" not in result.result
        assert MARK in result.result
        assert result.result[MARK] == [{"severity": "error", "message": f"step failed with {MARK}"}]
    else:
        assert result.result["issues"] == [
            {"severity": MARK, "message": f"step failed with {MARK}"}
        ]
        if envelope_status == "error":
            assert result.result["status"] == MARK

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == op_id))).scalars().all()
        )
    assert len(rows) == 1
    assert rows[0].status_code == 500
    assert rows[0].payload is not None
    assert rows[0].payload["result_status"] == "error"
    error_payload = rows[0].payload["error"]
    assert isinstance(error_payload, dict)
    assert error_payload["error_code"] == expected_error_code
    assert rows[0].raw_payload == result.result


async def _numeric_secret_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    creds = await load_basic_credentials(target, operator)
    raw_pair = f"{creds['username']}:{creds['password']}"
    encoded = base64.b64encode(raw_pair.encode()).decode()
    return {
        "plain": f"pin {creds['password']}",
        "pair": f"login {raw_pair}",
        "header": f"Basic {encoded}",
        "user": creds["username"],
        "flag": params["flag"],
    }


async def test_numeric_vault_password_plain_and_basic_are_scrubbed_from_answer_and_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    numeric_password = 98765432
    pair = f"{_USER}:{numeric_password}"
    basic = base64.b64encode(pair.encode()).decode()
    install_fake_client(monkeypatch, secret={"username": _USER, "password": numeric_password})
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384
    op_id = "stub.login.numeric"
    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub-http",
        op_id=op_id,
        handler=_numeric_secret_handler,
        summary="Numeric password test.",
        description="Read.",
        parameter_schema={"type": "object"},
        safety_level="safe",
        when_to_use=None,
        embedding_service=embed,
    )
    target = _Target(_TENANT_A)
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    result = await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id=op_id,
        target=target,
        params={"flag": True},
    )
    assert result.status == "ok", result.error
    assert result.result == {
        "plain": f"pin {MARK}",
        "pair": f"login {MARK}",
        "header": f"Basic {MARK}",
        "user": _USER,
        "flag": True,
    }
    answer_text = result.model_dump_json()
    for leaked in (str(numeric_password), pair, basic, basic.rstrip("=")):
        assert leaked not in answer_text

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == op_id))).scalars().all()
        )
    assert len(rows) == 1
    audit_text = f"{rows[0].payload}{rows[0].raw_payload}"
    for leaked in (str(numeric_password), pair, basic, basic.rstrip("=")):
        assert leaked not in audit_text
