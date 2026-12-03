# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No text of the secret store leaves a failed secret read or a failed store login.

Each kind of store error carries a made-up password in its text: a missing
path, a refused read, an HTTP error of the store, a timeout and a refused
login. Each one runs through the real Vault read and login code, with a fake
store client, on two paths: the probe of a target (a connector that catches
every error, through the REST probe and the ``targets.probe`` operation) and
a plain operation call. No answer, no stored result and no rendered log line
holds the password, and MEHO's own error has no link to the store's error.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import hvac.exceptions
import pytest
import pytest_asyncio
import requests.exceptions
from fastapi import HTTPException
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.api.v1 import targets as targets_api
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors._shared.vault_creds import load_vault_secret_data
from meho_backplane.connectors.adapters import HttpConnector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID
from meho_backplane.connectors.targets.probe import (
    TARGETS_PROBE_OP_ID,
    register_targets_probe_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.settings import get_settings

from ._log_marker import marker_check
from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._oidc_jwt_helpers import ISSUER as _ISSUER
from ._targets_helpers import _insert_target
from ._vault_fakes import install_fake_client

_TENANT = uuid.UUID(DEFAULT_TENANT_ID)
#: A made-up password in the text of every store error.
_PASSWORD = "made-up-password-7f4"
_OP_ID = "GET:/api/v1/about"
_REQUEST_ID = "req-7"
#: The good record that each test stores first.
_GOOD: dict[str, Any] = {
    "vendor": "example",
    "product": "msf",
    "version": "1.0.0",
    "build": None,
    "edition": None,
    "reachable": True,
    "probed_at": "2026-12-01T00:00:00Z",
    "probe_method": "an earlier probe",
    "extras": {},
}


def _read_error(kind: type[hvac.exceptions.VaultError]) -> hvac.exceptions.VaultError:
    return kind(
        f"store answer: {_PASSWORD}",
        errors=[f"store answer: {_PASSWORD}"],
        method="get",
        url="https://vault.test/v1/secret/data/x",
        json={"request_id": _REQUEST_ID},
    )


def _timeout() -> requests.exceptions.Timeout:
    return requests.exceptions.Timeout(f"timed out: {_PASSWORD}")


#: Each kind of store error: (where it happens, how to make the error). Each
#: test makes its own error, since MEHO logs one error only once.
_STORE_ERRORS = [
    pytest.param("read", lambda: _read_error(hvac.exceptions.InvalidPath), id="missing-path"),
    pytest.param("read", lambda: _read_error(hvac.exceptions.Forbidden), id="refused"),
    pytest.param("read", lambda: _read_error(hvac.exceptions.InternalServerError), id="http-error"),
    pytest.param("read", _timeout, id="timeout"),
    pytest.param("login", lambda: _read_error(hvac.exceptions.Forbidden), id="login-refused"),
]


class _ReadsTheSecret(HttpConnector):
    """Reads the target's secret through the real Vault read; its probe catches every error."""

    product = "msf"
    accepts_ingested_operations = True
    version = "1"
    impl_id = "msf-rest"
    supported_version_range = ">=1,<2"
    priority = 1

    async def _request_json(self, target: Any, method: str, path: str, **kwargs: Any) -> Any:
        await load_vault_secret_data(target, kwargs["operator"])
        return {}

    async def fingerprint(self, target: Any, operator: Operator | None = None) -> FingerprintResult:
        assert operator is not None
        try:
            await load_vault_secret_data(target, operator)
        except Exception as exc:
            return FingerprintResult(
                vendor="example",
                product="msf",
                reachable=False,
                probed_at=datetime.now(UTC),
                probe_method="made-up read",
                extras={"error": type(exc).__name__},
            )
        raise AssertionError("the read must fail in this test")

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    monkeypatch.delenv("TARGETS_PROBE_REASON", raising=False)
    monkeypatch.setattr(
        targets_api,
        "resolve_connector_or_label",
        lambda t, for_probe=False: (_ReadsTheSecret, None, None),
    )
    monkeypatch.setattr(targets_api, "check_secret_field_map_sources", AsyncMock())
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    yield
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()


@pytest_asyncio.fixture(autouse=True)
async def _registered(_settings_env: None) -> AsyncIterator[None]:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    await register_targets_probe_operation(embedding_service=service)
    register_connector_v2(product="msf", version="1", impl_id="msf-rest", cls=_ReadsTheSecret)
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="msf",
                version="1",
                impl_id="msf-rest",
                op_id=_OP_ID,
                source_kind="ingested",
                method="GET",
                path="/api/v1/about",
                handler_ref=None,
                summary="About.",
                description="Ingested read test op.",
                tags=[],
                parameter_schema={"type": "object", "properties": {}},
                response_schema=None,
                llm_instructions=None,
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                embedding=[0.1] * 384,
                custom_description=None,
                custom_notes=None,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    yield


def _operator(kind: PrincipalKind = PrincipalKind.USER) -> Operator:
    return Operator(
        sub="store-text-test",
        name=None,
        email=None,
        raw_jwt="fake.jwt.value",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
    )


#: The store log lines each kind writes, for the probe and for the plain call:
#: (event, operation id or None for a login, kind of the error, HTTP status).
_STORE_LINES = {
    "missing-path": [
        ("vault_request_failed", "targets.probe", "InvalidPath", 404),
        ("vault_request_failed", _OP_ID, "InvalidPath", 404),
    ],
    "refused": [
        ("vault_request_failed", "targets.probe", "Forbidden", 403),
        ("vault_request_failed", _OP_ID, "Forbidden", 403),
    ],
    # The probe's connector catches it: MEHO answers with its own error.
    "http-error": [("vault_request_failed", _OP_ID, "InternalServerError", 500)],
    # The store never answered: there is no store error to log.
    "timeout": [],
    "login-refused": [
        ("vault_login_failed", None, "Forbidden", 403),
        ("vault_login_failed", None, "Forbidden", 403),
    ],
}


def _install(monkeypatch: pytest.MonkeyPatch, where: str, error: BaseException) -> None:
    if where == "login":
        install_fake_client(monkeypatch, login_exc=error)
    else:
        install_fake_client(monkeypatch, read_exc=error)


async def _target(name: str) -> TargetORM:
    await _insert_target(
        tenant_id=_TENANT,
        name=name,
        product="msf",
        host="up.test",
        secret_ref=f"tenants/{_TENANT}/{name}",
        fingerprint=dict(_GOOD),
    )
    async with get_sessionmaker()() as session:
        return (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()


async def _stored(name: str) -> Any:
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()
    return row.fingerprint


async def _audit_text() -> str:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
    return " ".join(str(row.payload) for row in rows)


@pytest.mark.parametrize(("where", "make_error"), _STORE_ERRORS)
async def test_no_store_text_leaves_a_failed_secret_read(
    monkeypatch: pytest.MonkeyPatch, where: str, make_error: Callable[[], BaseException]
) -> None:
    error = make_error()
    _install(monkeypatch, where, error)
    rest_target = await _target("rest-t")
    await _target("op-t")
    call_target = await _target("call-t")

    with marker_check(_PASSWORD) as hits:
        # MEHO's own error of the read: no link to the store's error.
        with pytest.raises(Exception) as caught:
            await load_vault_secret_data(rest_target, _operator())
        # The probe, through the REST probe and the targets.probe operation.
        async with get_sessionmaker()() as session, session.begin():
            try:
                rest: Any = await targets_api.probe_target(
                    "rest-t", operator=_operator(), session=session
                )
            except HTTPException as exc:
                rest = (exc.status_code, exc.detail)
        operation = await call_operation(
            _operator(PrincipalKind.AGENT),
            {
                "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
                "op_id": TARGETS_PROBE_OP_ID,
                "params": {"name": "op-t"},
            },
        )
        # A plain operation call.
        call = await dispatch(
            operator=_operator(),
            connector_id="msf-rest-1",
            op_id=_OP_ID,
            target=call_target,
            params={},
        )

    if caught.value is not error:
        # A MEHO error: no link to the store's error, and none of its text.
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert _PASSWORD not in str(caught.value)
    assert _PASSWORD not in str(rest)
    assert _PASSWORD not in str(operation)
    assert operation["status"] == "error"
    assert call.status == "error"
    assert _PASSWORD not in str(call.model_dump(mode="json"))
    assert _PASSWORD not in await _audit_text()
    assert await _stored("rest-t") == _GOOD
    assert await _stored("op-t") == _GOOD
    assert not hits, [hit[:60] for hit in hits]


@pytest.mark.parametrize(("where", "make_error"), _STORE_ERRORS)
async def test_a_failed_secret_read_writes_one_store_log_line(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    make_error: Callable[[], BaseException],
) -> None:
    # The line holds the kind of the error, the HTTP status and the request id.
    _install(monkeypatch, where, make_error())
    await _target("rest-t")
    call_target = await _target("call-t")

    with capture_logs() as logs:
        async with get_sessionmaker()() as session, session.begin():
            with contextlib.suppress(HTTPException):
                await targets_api.probe_target("rest-t", operator=_operator(), session=session)
        await dispatch(
            operator=_operator(),
            connector_id="msf-rest-1",
            op_id=_OP_ID,
            target=call_target,
            params={},
        )

    lines = [e for e in logs if e["event"] in ("vault_request_failed", "vault_login_failed")]
    expected = _STORE_LINES[request.node.callspec.id]
    assert [
        (e["event"], e.get("op_id"), e["error_class"], e["store_status"]) for e in lines
    ] == expected
    for line in lines:
        assert line["store_request_id"] == _REQUEST_ID
        assert "store_text" not in line
        assert _PASSWORD not in str(line)
