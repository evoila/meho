# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres checks of the login key check on the three probe paths.

The probe paths are the REST probe, the ``targets.probe`` operation and the
console's "Test connection". Each runs the login key check right after its
permission check, in its own committed steps
(:func:`meho_backplane.targets.keycloak_same_login.probe_login_keys`):

* A probe that sees MEHO's keys stores the ``meho`` mark at once. An error
  later in the probe (a 422, another error) does not take it back, and a
  later probe that finds other keys does not make the target low risk.
* Of two probes that overlap, only the newest can store a proof of other
  keys.
* A refused call changes nothing on the target.
* A 409 (two connector choices) still names the key result in the audit row.

The target serves its key lists through ``respx``; the check itself runs
unchanged. The console path locks the target row for its whole request, and
only a real Postgres shows a wait on that lock, so these checks run there.
Each probe gets a time limit, so such a wait fails the test.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from httpx import ASGITransport
from sqlalchemy import select, text, update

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
from meho_backplane.db.models import AuditLog, OperationPolicyOverride
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.main import app
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.settings import get_settings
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
_OTHER_KEY = make_rsa_keypair("other-kid")


def _plain_404(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, json={"error": "Unable to find matching target resource method"})


def _other_keys(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=public_jwks(_OTHER_KEY))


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
    #: What the product probe raises; ``None`` = it answers.
    error: BaseException | None = None

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        if self.error is not None:
            raise self.error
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


class _Setup:
    """The signing key (MEHO's login key), the target name and the key routes."""

    def __init__(self, key: Any, name: str, router: respx.MockRouter) -> None:
        self.key, self.name, self.router = key, name, router

    def serve(self, root: Any, auth: Any) -> None:
        """Answer the target's key list at the root and under ``/auth``."""
        for path, answer in (("", root), ("/auth", auth)):
            url = f"https://{_HOST}{path}/realms/meho/protocol/openid-connect/certs"
            self.router.get(url).mock(side_effect=answer)

    def meho_keys(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=public_jwks(self.key))


async def _register_probe_op() -> None:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    await register_targets_probe_operation(embedding_service=service)


@pytest.fixture
async def _setup(pg_engine: None) -> AsyncIterator[_Setup]:
    """A new Keycloak target with a stored proof of other keys."""
    key = make_rsa_keypair("kid-probe-proof")
    name = f"kc-{uuid.uuid4().hex[:8]}"
    clear_registry()
    _FakeKeycloak.error = None
    register_connector_v2(
        product="keycloak", version="26.x", impl_id="keycloak-fake", cls=_FakeKeycloak
    )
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
                login_keys_checked_at=datetime.now(UTC),
            )
        )
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield _Setup(key, name, router)
    clear_registry()
    _FakeKeycloak.error = None


def _token(key: Any, *, role: TenantRole = TenantRole.TENANT_ADMIN, kind: str | None = None) -> str:
    return mint_token(
        key, sub=_SUB, tenant_id=str(_TENANT_A), tenant_role=role.value, principal_kind=kind
    )


async def _rest(setup: _Setup, *, kind: str | None = None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": f"Bearer {_token(setup.key, kind=kind)}"},
    ) as client:
        return await client.post(f"/api/v1/targets/{setup.name}/probe")


async def _operation(setup: _Setup, *, role: TenantRole = TenantRole.TENANT_ADMIN) -> str:
    operator = Operator(
        sub=_SUB,
        name=None,
        email=None,
        raw_jwt=_token(setup.key, role=role),
        tenant_id=_TENANT_A,
        tenant_role=role,
        principal_kind=PrincipalKind.USER,
    )
    arguments = {"connector_id": TARGETS_REGISTRY_CONNECTOR_ID, "op_id": TARGETS_PROBE_OP_ID}
    result = await call_operation(operator, {**arguments, "params": {"name": setup.name}})
    return str(result["status"])


async def _console(setup: _Setup, *, role: TenantRole = TenantRole.TENANT_ADMIN) -> httpx.Response:
    async with get_sessionmaker()() as session, session.begin():
        web_session = await create_session(
            session,
            operator_sub=_SUB,
            tenant_id=_TENANT_A,
            access_token=_token(setup.key, role=role),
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
        return await client.post(f"/ui/connectors/{setup.name}/test-connection", data={})


_PATHS: dict[str, Callable[[_Setup], Awaitable[Any]]] = {
    "rest": _rest,
    "operation": _operation,
    "console": _console,
}


async def _row(name: str) -> TargetORM:
    async with get_sessionmaker()() as session:
        return (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()


def _state(row: TargetORM) -> tuple[Any, ...]:
    return (
        row.high_risk,
        row.high_risk_source,
        row.login_keys_other_address,
        row.login_keys_checked_at,
        row.login_keys_check_number,
    )


async def _probe(path: str, setup: _Setup) -> None:
    await _register_probe_op()
    await asyncio.wait_for(_PATHS[path](setup), _WAIT_SECONDS)


@pytest.mark.parametrize(
    "error",
    [HTTPException(status_code=422, detail="no such credential field"), RuntimeError("down")],
    ids=["422", "other-error"],
)
@pytest.mark.parametrize("path", list(_PATHS))
async def test_meho_keys_stay_marked_when_the_probe_then_fails(
    _setup: _Setup, path: str, error: BaseException
) -> None:
    _setup.serve(_setup.meho_keys, _plain_404)
    _FakeKeycloak.error = error

    await _probe(path, _setup)

    row = await _row(_setup.name)
    assert (row.high_risk, row.high_risk_source, row.login_keys_other_address) == (
        True,
        "meho",
        None,
    )
    # A later probe that finds other keys does not make the target low risk.
    _setup.serve(_other_keys, _plain_404)
    _FakeKeycloak.error = None
    await _probe(path, _setup)
    assert is_high_risk(await _row(_setup.name)) is True


async def test_only_the_newest_of_two_overlapping_probes_stores_a_proof(_setup: _Setup) -> None:
    older_waits, go_on = asyncio.Event(), asyncio.Event()
    phase = "older"

    async def _root(request: httpx.Request) -> httpx.Response:
        if phase == "newer":
            raise httpx.ConnectError("the newer probe cannot reach the target")
        older_waits.set()
        await go_on.wait()
        return httpx.Response(200, json=public_jwks(_OTHER_KEY))

    _setup.serve(_root, _plain_404)
    await _register_probe_op()
    older = asyncio.create_task(_operation(_setup))
    await asyncio.wait_for(older_waits.wait(), _WAIT_SECONDS)
    phase = "newer"
    assert await asyncio.wait_for(_operation(_setup), _WAIT_SECONDS) == "ok"
    go_on.set()
    assert await asyncio.wait_for(older, _WAIT_SECONDS) == "ok"

    row = await _row(_setup.name)
    assert (row.login_keys_other_address, row.login_keys_checked_at) == (None, None)
    assert is_high_risk(row) is True


async def _denied_rest(setup: _Setup) -> None:
    # The policy asks for an approval of ``targets.probe``, so an agent's probe is refused.
    await _register_probe_op()
    rule = OperationPolicyOverride(
        tenant_id=_TENANT_A,
        product="targets",
        version="1.x",
        impl_id="targets-registry",
        op_id=TARGETS_PROBE_OP_ID,
        requires_approval=True,
        set_by_sub="admin-a",
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(rule)
    try:
        response = await _rest(setup, kind=PrincipalKind.AGENT.value)
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.delete(await session.get(OperationPolicyOverride, rule.id))
    assert response.status_code == 403, response.text


async def _denied_operation(setup: _Setup) -> None:
    await _register_probe_op()
    assert await _operation(setup, role=TenantRole.READ_ONLY) != "ok"


async def _denied_console(setup: _Setup) -> None:
    response = await _console(setup, role=TenantRole.OPERATOR)
    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    "denied",
    [_denied_rest, _denied_operation, _denied_console],
    ids=["rest-agent-policy", "operation-read-only", "console-not-admin"],
)
async def test_a_denied_probe_changes_nothing_on_the_target(
    _setup: _Setup, denied: Callable[[_Setup], Awaitable[None]]
) -> None:
    _setup.serve(_setup.meho_keys, _plain_404)
    before = _state(await _row(_setup.name))

    await asyncio.wait_for(denied(_setup), _WAIT_SECONDS)

    assert _state(await _row(_setup.name)) == before


async def _audit_login_keys(target_id: uuid.UUID) -> list[Any]:
    """The key results of the probe audit rows: by target id (REST) or by op id (operation)."""
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
    found = []
    for row in rows:
        payload = row.payload or {}
        mine = row.target_id == target_id or (
            row.target_id is None and payload.get("op_id") == TARGETS_PROBE_OP_ID
        )
        if mine and "login_keys" in payload:
            found.append(payload["login_keys"])
    return found


@pytest.mark.parametrize("path", ["rest", "operation"])
async def test_a_409_still_names_the_key_result_in_the_audit_row(_setup: _Setup, path: str) -> None:
    register_connector_v2(
        product="keycloak", version="26.x", impl_id="keycloak-second", cls=_FakeKeycloak
    )
    _setup.serve(_setup.meho_keys, _plain_404)

    await _probe(path, _setup)

    row = await _row(_setup.name)
    assert await _audit_login_keys(row.id) == ["same_login_keys"]
    assert row.high_risk is True


async def _lock_waits() -> bool:
    """Whether a database session waits for a row lock now."""
    query = text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
    async with get_sessionmaker()() as session:
        return bool((await session.execute(query)).scalar_one())


@pytest.mark.parametrize("path", list(_PATHS))
async def test_a_product_edit_while_the_probe_starts_clears_and_contacts_nothing(
    _setup: _Setup, path: str
) -> None:
    _setup.serve(_setup.meho_keys, _plain_404)
    await _register_probe_op()
    before = await _row(_setup.name)
    # The edit holds the row until it commits; the probe passes its
    # permission check, then waits for the row in its start step.
    async with get_sessionmaker()() as edit, edit.begin():
        changed = update(TargetORM).where(TargetORM.id == before.id).values(product="linux")
        await edit.execute(changed)
        probe = asyncio.create_task(_PATHS[path](_setup))
        for _ in range(200):
            if await _lock_waits():
                break
            await asyncio.sleep(0.05)
        assert await _lock_waits()
    answer = await asyncio.wait_for(probe, _WAIT_SECONDS)

    if path != "operation":
        assert answer.status_code == 409, answer.text
        assert "The target changed while the probe started" in answer.text
    else:
        assert answer != "ok"
    after = await _row(_setup.name)
    assert after.product == "linux"
    assert _state(after) == _state(before)
    assert [call for call in _setup.router.calls if call.request.url.host == _HOST] == []
