# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A handler that refuses its input gets the ``invalid_params`` answer.

A handler raises :class:`ConnectorInvalidParamsError` when the input does
not fit and nothing was done. The caller gets ``invalid_params`` with the
handler's sentence, through the dispatcher and through the old run path
with no dispatcher. Any other error a handler raises keeps the
``connector_error`` answer it has today.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector, ConnectorInvalidParamsError
from meho_backplane.connectors.bind9.ops_record import (
    NameOutsideZoneError,
    ZoneEditRefusedError,
    ZoneResolutionError,
    _add_record_to_zonefile,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._errors import result_handler_invalid_params
from meho_backplane.settings import get_settings

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a001")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b001")
_OP_ID = "refuser.thing.add"
_SENTENCE = "The zone is not one this server edits. Give a zone it serves. Nothing was changed."
#: A made-up secret; it must not reach the answer or the audit row.
_MADE_UP_SECRET = "s3cret-made-up-7f1c"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


class _RefuserConnector(Connector):
    product = "refuser"
    version = "1.x"
    impl_id = "refuser"
    priority = 10

    async def fingerprint(self, host: str, port: int | None) -> FingerprintResult:
        return FingerprintResult(
            probe=ProbeResult(reachable=True, probe_method="none"),
            product="refuser",
            version="1.x",
        )

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError


class _Target:
    product = "refuser"
    id = uuid.uuid4()
    name = "refuser-target"


def _operator(tenant_id: uuid.UUID, kind: PrincipalKind) -> Operator:
    return Operator(
        sub=f"sub-{tenant_id.hex[-4:]}-{kind.value}",
        name="Refusal Test",
        email=None,
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


async def _register(handler: Any, embedding_service: AsyncMock) -> None:
    register_connector_v2(product="refuser", version="", impl_id="", cls=_RefuserConnector)
    await register_typed_operation(
        product="refuser",
        version="1.x",
        impl_id="refuser",
        op_id=_OP_ID,
        handler=handler,
        summary="Adds a thing.",
        description="Test.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        embedding_service=embedding_service,
    )


#: What :func:`_handler` raises for a zone that does not fit, and the calls it sent.
_STATE: dict[str, Any] = {}


async def _handler(target: Any, params: dict[str, Any], operator: Operator | None = None) -> Any:
    if params.get("zone") == "ok.test":
        _STATE["sent"].append(params)
        return {"added": True}
    raise _STATE["raise"]


def _refusing_handler(exc: Exception, sent: list[dict[str, Any]]) -> Any:
    _STATE["raise"], _STATE["sent"] = exc, sent
    return _handler


async def _rows(tenant_id: uuid.UUID) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.path == _OP_ID, AuditLog.tenant_id == tenant_id)
        return list((await session.execute(query)).scalars().all())


@pytest.mark.asyncio
async def test_a_handler_refusal_is_invalid_params_with_its_sentence(
    stub_embedding_service: AsyncMock,
) -> None:
    sent: list[dict[str, Any]] = []
    exc = ConnectorInvalidParamsError(_SENTENCE, param="zone")
    await _register(_refusing_handler(exc, sent), stub_embedding_service)

    result = await dispatch(
        operator=_operator(_TENANT_A, PrincipalKind.USER),
        connector_id="refuser-1.x",
        op_id=_OP_ID,
        target=_Target(),
        params={"zone": "other.test"},
    )

    assert result.status == "error"
    assert result.error == f"invalid_params: {_SENTENCE}"
    assert result.extras["error_code"] == "invalid_params"
    assert result.extras["validation_errors"] == [
        {
            "path": "$.zone",
            "validator": "handler_check",
            "expected": "input that this operation can use",
            "remediation": _SENTENCE,
        }
    ]
    assert result.extras["validation_errors_suppressed"] == 0
    assert sent == []  # nothing was sent to the target
    # The audit row commits and records the same code, in the caller's tenant only.
    rows = await _rows(_TENANT_A)
    assert len(rows) == 1
    assert rows[0].payload["result_status"] == "error"
    assert rows[0].payload["error"]["error_code"] == "invalid_params"
    assert await _rows(_TENANT_B) == []


@pytest.mark.asyncio
async def test_a_call_that_fits_keeps_its_answer(stub_embedding_service: AsyncMock) -> None:
    sent: list[dict[str, Any]] = []
    await _register(
        _refusing_handler(ConnectorInvalidParamsError(_SENTENCE), sent), stub_embedding_service
    )

    result = await dispatch(
        operator=_operator(_TENANT_A, PrincipalKind.USER),
        connector_id="refuser-1.x",
        op_id=_OP_ID,
        target=_Target(),
        params={"zone": "ok.test"},
    )

    assert result.status == "ok", result.error
    assert result.result == {"added": True}
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_any_other_handler_error_stays_a_connector_error(
    stub_embedding_service: AsyncMock,
) -> None:
    await _register(_refusing_handler(ValueError("plain failure"), []), stub_embedding_service)

    result = await dispatch(
        operator=_operator(_TENANT_A, PrincipalKind.USER),
        connector_id="refuser-1.x",
        op_id=_OP_ID,
        target=_Target(),
        params={"zone": "other.test"},
    )

    assert result.extras["error_code"] == "connector_error"
    assert result.extras["exception_class"] == "ValueError"


@pytest.mark.asyncio
async def test_a_secret_in_the_sentence_reaches_neither_answer_nor_audit_row(
    stub_embedding_service: AsyncMock,
) -> None:
    exc = ConnectorInvalidParamsError(f"password={_MADE_UP_SECRET} does not fit")
    await _register(_refusing_handler(exc, []), stub_embedding_service)

    result = await dispatch(
        operator=_operator(_TENANT_A, PrincipalKind.USER),
        connector_id="refuser-1.x",
        op_id=_OP_ID,
        target=_Target(),
        params={"zone": "other.test"},
    )

    assert result.extras["error_code"] == "invalid_params"
    assert _MADE_UP_SECRET not in repr(result.model_dump())
    rows = await _rows(_TENANT_A)
    assert len(rows) == 1
    assert _MADE_UP_SECRET not in repr(rows[0].payload)


@pytest.mark.parametrize("message", ["", "   "])
def test_an_empty_sentence_still_gives_the_code_and_a_path(message: str) -> None:
    result = result_handler_invalid_params(_OP_ID, ConnectorInvalidParamsError(message), 0.0)

    assert result.status == "error"
    assert result.extras["error_code"] == "invalid_params"
    assert result.extras["validation_errors"][0]["path"] == "$"


@pytest.mark.asyncio
async def test_the_old_run_path_without_a_dispatcher_answers_the_same(
    stub_embedding_service: AsyncMock,
) -> None:
    from meho_backplane.connectors._shared.execute_shim import run_without_dispatcher

    exc = ConnectorInvalidParamsError(_SENTENCE, param="zone")
    await _register(_refusing_handler(exc, []), stub_embedding_service)

    result = await run_without_dispatcher(
        _RefuserConnector(), _Target(), _OP_ID, {"zone": "other.test"}
    )

    assert result.error == f"invalid_params: {_SENTENCE}"
    assert result.extras["validation_errors"][0]["path"] == "$.zone"


@pytest.mark.parametrize(
    ("reason", "param"),
    [
        ("unresolvable", "fqdn"),
        ("ambiguous", "fqdn"),
        ("ambiguous_view", "view"),
        ("view_not_found", "view"),
    ],
)
def test_each_bind9_zone_lookup_refusal_is_wrong_input(reason: str, param: str) -> None:
    exc = ZoneResolutionError(reason, fqdn="www.example.test", candidates=["a", "b"])

    assert isinstance(exc, ConnectorInvalidParamsError)
    assert isinstance(exc, ValueError)  # callers that catch ValueError keep working
    result = result_handler_invalid_params("bind9.record.add", exc, 0.0)
    assert result.extras["validation_errors"][0]["path"] == f"$.{param}"
    assert result.error == f"invalid_params: {exc}"


def test_a_bind9_name_outside_the_zone_is_wrong_input() -> None:
    zone_text = (
        "$TTL 3600\n"
        "@ IN SOA ns1.example.test. admin.example.test. 1 3600 600 604800 86400\n"
        "@ IN NS ns1.example.test.\n"
    )

    with pytest.raises(NameOutsideZoneError) as refused:
        _add_record_to_zonefile(
            zone_text,
            zone_name="example.test",
            fqdn="www.other.test",
            ip="192.0.2.10",
            record_type="A",
        )

    assert isinstance(refused.value, ZoneEditRefusedError)
    result = result_handler_invalid_params("bind9.record.add", refused.value, 0.0)
    assert "not inside the zone" in (result.error or "")
    assert result.extras["validation_errors"][0]["path"] == "$.fqdn"


def test_a_bind9_zone_file_it_cannot_edit_safely_stays_a_connector_error() -> None:
    zone_text = "$TTL 3600\n@ IN NS ns1.example.test.\n"  # no SOA record

    with pytest.raises(ZoneEditRefusedError) as refused:
        _add_record_to_zonefile(
            zone_text,
            zone_name="example.test",
            fqdn="www.example.test",
            ip="192.0.2.10",
            record_type="A",
        )

    # The zone file on the server is at fault, not the caller's input.
    assert not isinstance(refused.value, ConnectorInvalidParamsError)
