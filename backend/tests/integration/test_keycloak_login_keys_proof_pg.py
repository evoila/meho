# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres check: a probe removes the stored login key proof first, for good.

A Keycloak target at an address with a stored proof of other login keys is
probed on each of the three paths: the REST probe, the ``targets.probe``
operation and the console's "Test connection". The probe sees MEHO's own
keys, then ends with an error (a 422 of the credential check, or another
error). After it, the target counts as high risk: the proof was removed in
its own committed step before the keys were read, so the end of the request
does not bring it back.

The console path locks the target row for its whole request. Only a real
Postgres shows that a removal after the lock would wait for that lock, so
this check runs there. Each probe gets a time limit, so a wait fails the test.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from httpx import ASGITransport
from sqlalchemy import select

from meho_backplane.api.v1 import targets as targets_api
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID
from meho_backplane.connectors.targets.probe import (
    TARGETS_PROBE_OP_ID,
    register_targets_probe_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.main import app
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.settings import get_settings
from meho_backplane.targets import keycloak_same_login
from meho_backplane.targets.high_risk import is_high_risk
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

#: The tenant ``pg_engine`` seeds on entry.
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_SUB = "admin-probe-proof"
_HOST = "kc-alias.test"
_PROOF = f"https://{_HOST}"
_WAIT_SECONDS = 30.0


def _clear_caches() -> None:
    get_settings.cache_clear()
    clear_jwks_cache()
    clear_discovery_cache()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()


@pytest.fixture(autouse=True)
def _console_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    _clear_caches()
    yield
    _clear_caches()


class _FakeKeycloak(Connector):
    product = "keycloak"
    credential_ways = ()

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        return FingerprintResult(
            vendor="Keycloak",
            product="keycloak",
            version="26.1.0",
            reachable=True,
            probed_at=datetime.now(UTC),
            probe_method="realm",
        )

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:
        raise NotImplementedError


@pytest.fixture
async def _key(pg_engine: None) -> AsyncIterator[tuple[Any, str]]:
    """The signing key and the name of a new Keycloak target with a stored proof."""
    key = make_rsa_keypair("kid-probe-proof")
    name = f"kc-{uuid.uuid4().hex[:8]}"
    clear_registry()
    register_connector_v2(
        product="keycloak", version="26.x", impl_id="keycloak-fake", cls=_FakeKeycloak
    )
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    await register_targets_probe_operation(embedding_service=service)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            TargetORM(
                id=uuid.uuid4(),
                tenant_id=_TENANT_A,
                name=name,
                aliases=[],
                product="keycloak",
                host=_HOST,
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                login_keys_other_address=_PROOF,
            )
        )
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield key, name
    clear_registry()


def _token(key: Any) -> str:
    return mint_token(
        key, sub=_SUB, tenant_id=str(_TENANT_A), tenant_role=TenantRole.TENANT_ADMIN.value
    )


async def _rest(key: Any, name: str) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": f"Bearer {_token(key)}"},
    ) as client:
        response = await client.post(f"/api/v1/targets/{name}/probe")
    assert response.status_code >= 400, response.text


async def _operation(key: Any, name: str) -> None:
    operator = Operator(
        sub=_SUB,
        name=None,
        email=None,
        raw_jwt=_token(key),
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
    )
    arguments = {"connector_id": TARGETS_REGISTRY_CONNECTOR_ID, "op_id": TARGETS_PROBE_OP_ID}
    result = await call_operation(operator, {**arguments, "params": {"name": name}})
    assert result["status"] != "ok", result


async def _console(key: Any, name: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        web_session = await create_session(
            session,
            operator_sub=_SUB,
            tenant_id=_TENANT_A,
            access_token=_token(key),
            refresh_token="refresh-token-plaintext",
            lifetime=timedelta(hours=1),
        )
    csrf = mint_csrf_token(str(web_session.id))
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    ) as client:
        client.cookies.set(SESSION_COOKIE_NAME, str(web_session.id))
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        response = await client.post(f"/ui/connectors/{name}/test-connection", data={})
    assert 'data-step-state="failed"' in response.text, response.text


_PATHS = {"rest": _rest, "operation": _operation, "console": _console}
_ERRORS = {
    "credential-check-422": HTTPException(status_code=422, detail="no such credential field"),
    "other-error": RuntimeError("the probe failed"),
}


@pytest.mark.parametrize("error", list(_ERRORS))
@pytest.mark.parametrize("path", list(_PATHS))
async def test_a_probe_that_sees_meho_keys_and_fails_leaves_the_target_high_risk(
    _key: tuple[Any, str], monkeypatch: pytest.MonkeyPatch, path: str, error: str
) -> None:
    proof_when_read: list[str | None] = []

    async def _meho_keys(target: Any) -> bool:
        async with get_sessionmaker()() as session:
            query = select(TargetORM.login_keys_other_address).where(TargetORM.name == name)
            proof_when_read.append((await session.execute(query)).scalar_one())
        return True

    async def _fails(target: Any, operator: Any) -> None:
        raise _ERRORS[error]

    monkeypatch.setattr(keycloak_same_login, "same_login_keys", _meho_keys)
    monkeypatch.setattr(targets_api, "check_secret_field_map_sources", _fails)

    key, name = _key
    await asyncio.wait_for(_PATHS[path](key, name), _WAIT_SECONDS)

    assert proof_when_read == [None]
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()
    assert row.login_keys_other_address is None
    assert is_high_risk(row) is True
