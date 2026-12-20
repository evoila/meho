# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for handler wrong-input refusals (:class:`ConnectorInvalidParamsError`, #7722)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.base import Connector, ConnectorInvalidParamsError
from meho_backplane.connectors.bind9.connector import Bind9Connector
from meho_backplane.connectors.bind9.ops_record import (
    ZoneEditRefusedError,
    ZoneResolutionError,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._errors import result_handler_invalid_params
from meho_backplane.settings import get_settings

_TENANT_A = UUID("00000000-0000-0000-0000-00000000772a")
_TENANT_B = UUID("00000000-0000-0000-0000-00000000772b")

_SENTINEL_SECRET = "ghp_0123456789abcdef0123456789abcdef0123"


@pytest.fixture(autouse=True)
def _required_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.internal.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_state() -> Iterator[None]:
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as s:
        yield s


def _operator(tenant_id: UUID, *, sub: str = "op-invalid-params") -> Operator:
    return Operator(
        sub=sub,
        name="Handler Invalid Params Tester",
        email=None,
        raw_jwt="<test-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


class _DummyTarget:
    def __init__(self, *, name: str = "dummy-1", tenant_id: UUID = _TENANT_A) -> None:
        self.id = uuid.uuid4()
        self.tenant_id = tenant_id
        self.name = name
        self.product = "dummy"
        self.host = "dummy.example.test"
        self.port = 443
        self.secret_ref = None
        self.preferred_impl_id = None
        self.properties: dict[str, Any] = {}
        self.fingerprint = SimpleNamespace(version="1.0")
        self.is_high_risk = False


class _HandlerRefusalConnector(Connector):
    product: ClassVar[str] = "dummy"
    version: ClassVar[str] = "1.0"
    impl_id: ClassVar[str] = "dummy-refusal"
    supported_version_range: ClassVar[str | None] = ">=1.0"
    upstream_calls: ClassVar[list[dict[str, Any]]] = []

    async def fingerprint(self, target: Any) -> FingerprintResult:
        return FingerprintResult(product="dummy", version="1.0")

    async def probe(self, target: Any) -> ProbeResult:
        return ProbeResult(reachable=True)

    async def handle_refuse(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        mode = params.get("mode", "ok")
        if mode == "invalid":
            raise ConnectorInvalidParamsError(
                "The requested label is outside the allowed zone. Nothing was changed.",
                path="$.label",
            )
        if mode == "secret_leak":
            raise ConnectorInvalidParamsError(
                f"Rejected input with token={_SENTINEL_SECRET} at https://vault.internal.test",
                path=f"$.{_SENTINEL_SECRET}",
            )
        if mode == "plain_value_error":
            raise ValueError("unexpected parser failure")
        type(self).upstream_calls.append({"target": target.name, "mode": mode})
        return {"applied": True, "mode": mode}


async def _register_dummy_op(session: AsyncSession) -> None:
    register_connector_v2(
        product="dummy",
        version="1.0",
        impl_id="dummy-refusal",
        cls=_HandlerRefusalConnector,
    )
    session.add(
        EndpointDescriptor(
            id=uuid.uuid4(),
            tenant_id=None,
            product="dummy",
            version="1.0",
            impl_id="dummy-refusal",
            op_id="dummy.check.run",
            description="Test handler refusal",
            parameter_schema={
                "type": "object",
                "properties": {"mode": {"type": "string"}},
                "additionalProperties": False,
            },
            response_schema={"type": "object"},
            safety_level="safe",
            source_kind="typed",
            handler_ref=(
                f"{_HandlerRefusalConnector.__module__}.{_HandlerRefusalConnector.__qualname__}"
                ".handle_refuse"
            ),
            is_enabled=True,
        )
    )
    await session.commit()


def test_connector_invalid_params_error_rejects_empty_message() -> None:
    with pytest.raises(ValueError, match="non-empty message"):
        ConnectorInvalidParamsError("")
    with pytest.raises(ValueError, match="non-empty message"):
        ConnectorInvalidParamsError("   \n\t ")
    with pytest.raises(ValueError, match="non-empty message"):
        ConnectorInvalidParamsError(None)  # type: ignore[arg-type]


def test_result_handler_invalid_params_normalizes_multiline_and_blank_path() -> None:
    exc = ConnectorInvalidParamsError("Line one.\n\tLine two.", path="   ")
    res = result_handler_invalid_params("dummy.op", exc, 12.5)
    assert res.status == "error"
    assert res.error == "invalid_params: Line one. Line two."
    assert res.extras["error_code"] == "invalid_params"
    assert res.extras["validation_errors"] == [
        {"path": "$", "message": "Line one. Line two.", "validator": "handler"}
    ]
    assert res.extras["validation_errors_suppressed"] == 0
    assert res.extras["message_source"] == "meho"


@pytest.mark.asyncio
async def test_dispatch_turns_handler_refusal_into_invalid_params_with_audit(
    session: AsyncSession,
) -> None:
    """Dispatcher returns invalid_params with the handler's sentence and writes an audit row."""
    _HandlerRefusalConnector.upstream_calls.clear()
    await _register_dummy_op(session)
    target = _DummyTarget(tenant_id=_TENANT_A)
    op = _operator(_TENANT_A)

    result = await dispatch(
        operator=op,
        connector_id="dummy-refusal-1.0",
        op_id="dummy.check.run",
        target=target,
        params={"mode": "invalid"},
    )

    assert result.status == "error"
    assert (
        result.error
        == "invalid_params: The requested label is outside the allowed zone. Nothing was changed."
    )
    assert result.extras["error_code"] == "invalid_params"
    assert result.extras["validation_errors"] == [
        {
            "path": "$.label",
            "message": "The requested label is outside the allowed zone. Nothing was changed.",
            "validator": "handler",
        }
    ]
    assert result.extras["message_source"] == "meho"
    assert _HandlerRefusalConnector.upstream_calls == []

    rows = (
        (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == _TENANT_A,
                    AuditLog.operator_sub == "op-invalid-params",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "error"
    assert rows[0].payload.get("op_id") == "dummy.check.run"
    assert "invalid_params" in str(rows[0].payload)


@pytest.mark.asyncio
async def test_dispatch_keeps_working_call_and_plain_value_error_unchanged(
    session: AsyncSession,
) -> None:
    """Successful calls stay ok, and plain ValueError stays connector_error."""
    _HandlerRefusalConnector.upstream_calls.clear()
    await _register_dummy_op(session)
    target = _DummyTarget(tenant_id=_TENANT_A)
    op = _operator(_TENANT_A)

    ok_result = await dispatch(
        operator=op,
        connector_id="dummy-refusal-1.0",
        op_id="dummy.check.run",
        target=target,
        params={"mode": "ok"},
    )
    assert ok_result.status == "ok"
    assert ok_result.result == {"applied": True, "mode": "ok"}
    assert len(_HandlerRefusalConnector.upstream_calls) == 1

    err_result = await dispatch(
        operator=op,
        connector_id="dummy-refusal-1.0",
        op_id="dummy.check.run",
        target=target,
        params={"mode": "plain_value_error"},
    )
    assert err_result.status == "error"
    assert err_result.extras["error_code"] == "connector_error"
    assert err_result.extras["exception_class"] == "ValueError"


@pytest.mark.asyncio
async def test_dispatch_redacts_secrets_and_isolates_tenants_on_handler_refusal(
    session: AsyncSession,
) -> None:
    """Made-up secret is scrubbed across response and audit; 2nd tenant audit rows stay isolated."""
    await _register_dummy_op(session)

    res_a = await dispatch(
        operator=_operator(_TENANT_A, sub="op-a"),
        connector_id="dummy-refusal-1.0",
        op_id="dummy.check.run",
        target=_DummyTarget(name="t-a", tenant_id=_TENANT_A),
        params={"mode": "secret_leak"},
    )
    res_b = await dispatch(
        operator=_operator(_TENANT_B, sub="op-b"),
        connector_id="dummy-refusal-1.0",
        op_id="dummy.check.run",
        target=_DummyTarget(name="t-b", tenant_id=_TENANT_B),
        params={"mode": "invalid"},
    )

    assert res_a.extras["error_code"] == "invalid_params"
    dumped_a = str(res_a.model_dump(mode="json"))
    assert _SENTINEL_SECRET not in dumped_a
    assert "vault.internal.test" not in dumped_a

    rows_a = (
        (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_A)))
        .scalars()
        .all()
    )
    rows_b = (
        (await session.execute(select(AuditLog).where(AuditLog.tenant_id == _TENANT_B)))
        .scalars()
        .all()
    )
    assert len(rows_a) == 1
    assert len(rows_b) == 1
    assert rows_a[0].operator_sub == "op-a"
    assert rows_b[0].operator_sub == "op-b"
    assert _SENTINEL_SECRET not in str(rows_a[0].payload)
    assert "vault.internal.test" not in str(rows_a[0].payload)
    assert res_b.extras["error_code"] == "invalid_params"


@pytest.mark.asyncio
async def test_bind9_execute_shim_returns_invalid_params_without_sending_ssh(
    session: AsyncSession,
) -> None:
    """``Bind9Connector.execute`` turns bind9.record.add refusals into invalid_params."""
    from meho_backplane.connectors.bind9.ops_record import BIND9_RECORD_ADD_PARAMETER_SCHEMA

    session.add(
        EndpointDescriptor(
            id=uuid.uuid4(),
            tenant_id=None,
            product=Bind9Connector.product,
            version=Bind9Connector.version,
            impl_id=Bind9Connector.impl_id,
            op_id="bind9.record.add",
            description="Add a DNS record",
            parameter_schema=BIND9_RECORD_ADD_PARAMETER_SCHEMA,
            response_schema={"type": "object"},
            safety_level="dangerous",
            source_kind="typed",
            handler_ref=(
                f"{Bind9Connector.__module__}.{Bind9Connector.__qualname__}.bind9_record_add"
            ),
            is_enabled=True,
        )
    )
    await session.commit()
    connector = Bind9Connector()
    target = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        name="dns-1",
        product="bind9",
        host="dns1.example.test",
        port=22,
        secret_ref=None,
        properties={"sudo_password": ""},
    )

    run_mock = AsyncMock()
    sudo_mock = AsyncMock()
    with (
        patch.object(connector, "_run_command", run_mock),
        patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
    ):
        # 1. IPv4 / AAAA mismatch refused before any SSH call.
        res_ip: OperationResult = await connector.execute(
            target,
            "bind9.record.add",
            {"fqdn": "www.example.test", "ip": "192.0.2.10", "type": "AAAA"},
        )
        assert res_ip.status == "error"
        assert res_ip.extras["error_code"] == "invalid_params"
        assert "expects an IPv6 address" in (res_ip.error or "")
        assert res_ip.extras["validation_errors"][0]["path"] == "$.ip"
        run_mock.assert_not_awaited()
        sudo_mock.assert_not_awaited()

        # 2. Zone outside zonefile / non-usual SOA (ZoneEditRefusedError) and
        #    unresolvable zone (ZoneResolutionError) are ConnectorInvalidParamsError.
        assert issubclass(ZoneEditRefusedError, ConnectorInvalidParamsError)
        assert issubclass(ZoneResolutionError, ConnectorInvalidParamsError)

        # 3. Unresolvable FQDN via real bind9.record.add handler -> ZoneResolutionError
        #    returns invalid_params without reading or staging any zonefile.
        checkconf = SimpleNamespace(
            exit_status=0,
            stdout=(
                'zone "example.test" {\n\ttype primary;\n\tfile "/etc/bind/db.example.test";\n};\n'
            ),
            stderr="",
        )
        type6_zonefile = SimpleNamespace(
            exit_status=0,
            stdout=(
                "$TTL 3600\n"
                "@ IN TYPE6 ns1.example.test. admin.example.test. 2026120101 3600 600 604800 300\n"
                "@ IN NS ns1.example.test.\n"
            ),
            stderr="",
        )
        run_mock.return_value = checkconf
        sudo_mock.return_value = type6_zonefile
        with patch(
            "meho_backplane.connectors.bind9.ops_record._sudo_password_from_target",
            AsyncMock(return_value=""),
        ):
            res_unresolvable = await connector.execute(
                target,
                "bind9.record.add",
                {
                    "fqdn": "host.other.test",
                    "ip": "192.0.2.20",
                    "type": "A",
                },
            )
            assert res_unresolvable.status == "error"
            assert res_unresolvable.extras["error_code"] == "invalid_params"
            assert "no writable bind9 zone" in (res_unresolvable.error or "")
            assert res_unresolvable.extras["validation_errors"][0]["path"] == "$.fqdn"
            sudo_mock.assert_not_awaited()

            # 4. Non-usual SOA (ZoneEditRefusedError) via real bind9.record.add handler:
            #    reads the zonefile once, stages nothing, returns invalid_params.
            res_soa = await connector.execute(
                target,
                "bind9.record.add",
                {
                    "fqdn": "www.example.test",
                    "ip": "192.0.2.20",
                    "type": "A",
                },
            )
            assert res_soa.status == "error"
            assert res_soa.extras["error_code"] == "invalid_params"
            assert "SOA record written in the usual" in (res_soa.error or "")
            assert sudo_mock.await_count == 1
