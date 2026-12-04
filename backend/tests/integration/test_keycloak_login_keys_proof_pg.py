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
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from httpx import ASGITransport
from sqlalchemy import select, text, update

from meho_backplane.api.v1.targets import update_target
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
from meho_backplane.operations._target_connector_limit import (
    allowed_connectors_var,
    connector_id_of,
)
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.operations.run_approval_schemas import RunApprovalCreate, RunApprovalEntry
from meho_backplane.operations.run_approvals import RunApprovalService
from meho_backplane.settings import get_settings
from meho_backplane.targets.high_risk import is_high_risk
from meho_backplane.targets.schemas import TargetUpdate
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
from tests._people_behind_helpers import give_service_a_known_person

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
    version = "26.x"
    impl_id = "keycloak-fake"
    credential_ways = ()
    #: What the product probe raises; ``None`` = it answers.
    error: BaseException | None = None
    #: The host of each product probe (the credential step) in this test.
    probed: ClassVar[list[str]] = []

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        _FakeKeycloak.probed.append(target.host)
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
    _FakeKeycloak.probed = []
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
                extras={"managed_realm": "apps"},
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


async def _console(
    setup: _Setup, *, role: TenantRole = TenantRole.TENANT_ADMIN, action: str = "test-connection"
) -> httpx.Response:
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
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://testserver",
        headers={"X-CSRF-Token": csrf, "HX-Request": "true"},
    ) as client:
        client.cookies.set(SESSION_COOKIE_NAME, str(web_session.id))
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        return await client.post(f"/ui/connectors/{setup.name}/{action}", data={})


async def _reprobe(setup: _Setup) -> httpx.Response:
    """The console's Re-probe button."""
    return await _console(setup, action="probe")


_PATHS: dict[str, Callable[[_Setup], Awaitable[Any]]] = {
    "rest": _rest,
    "operation": _operation,
    "console": _console,
    "reprobe": _reprobe,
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


async def _edit_while_the_probe_starts(
    row_id: uuid.UUID, values: dict[str, Any], probe: Callable[[], Awaitable[Any]]
) -> Any:
    """Commit *values* on the row while *probe* waits for the row, and return its answer.

    The edit holds the row until it commits; the probe passes its permission
    check, then waits for the row.
    """
    async with get_sessionmaker()() as edit, edit.begin():
        await edit.execute(update(TargetORM).where(TargetORM.id == row_id).values(**values))
        task = asyncio.create_task(probe())
        for _ in range(200):
            if await _lock_waits():
                break
            await asyncio.sleep(0.05)
        assert await _lock_waits()
    return await asyncio.wait_for(task, _WAIT_SECONDS)


def _refused_as_changed(path: str, answer: Any) -> None:
    if path != "operation":
        assert answer.status_code == 409, answer.text
        assert "The target changed while the probe started" in answer.text
    else:
        assert answer != "ok"


def _contacted(setup: _Setup) -> list[Any]:
    return [call for call in setup.router.calls if call.request.url.host == _HOST]


class _OtherKeycloak(_FakeKeycloak):
    impl_id = "keycloak-other"


async def test_a_connector_change_outside_the_agents_list_clears_and_contacts_nothing(
    _setup: _Setup,
) -> None:
    register_connector_v2(
        product="keycloak", version="26.x", impl_id="keycloak-other", cls=_OtherKeycloak
    )
    _setup.serve(_setup.meho_keys, _plain_404)
    await _register_probe_op()
    before = await _row(_setup.name)
    async with get_sessionmaker()() as session, session.begin():
        picked = update(TargetORM).where(TargetORM.id == before.id)
        await session.execute(picked.values(preferred_impl_id="keycloak-fake"))
    before = await _row(_setup.name)
    # A hosted agent whose connector list has only the first connector.
    limit = allowed_connectors_var.set(frozenset({connector_id_of(_FakeKeycloak)}))
    try:
        answer = await _edit_while_the_probe_starts(
            before.id, {"preferred_impl_id": "keycloak-other"}, lambda: _operation(_setup)
        )
    finally:
        allowed_connectors_var.reset(limit)

    assert answer != "ok"
    after = await _row(_setup.name)
    assert (after.product, after.preferred_impl_id) == ("keycloak", "keycloak-other")
    assert _state(after) == _state(before)
    assert _contacted(_setup) == []


async def test_the_console_stops_when_the_row_became_keycloak_after_the_key_check(
    _setup: _Setup,
) -> None:
    _setup.serve(_setup.meho_keys, _plain_404)
    before = await _row(_setup.name)
    async with get_sessionmaker()() as session, session.begin():
        linux = update(TargetORM).where(TargetORM.id == before.id).values(product="linux")
        await session.execute(linux)

    # The console reads the Linux row, runs no key check, then locks the
    # row after the edit to Keycloak has committed.
    answer = await _edit_while_the_probe_starts(
        before.id, {"product": "keycloak"}, lambda: _console(_setup)
    )

    _refused_as_changed("console", answer)
    assert "data-step-state" not in answer.text
    after = await _row(_setup.name)
    assert after.product == "keycloak"
    assert after.fingerprint is None
    assert _contacted(_setup) == []
    assert await _audit_login_keys(before.id) == ["not_checked"]


async def test_one_probe_of_a_service_login_records_one_run_approval_use(
    _setup: _Setup,
) -> None:
    _setup.serve(_setup.meho_keys, _plain_404)
    await _register_probe_op()
    row = await _row(_setup.name)
    service = "svc-probe-proof"
    await give_service_a_known_person(_TENANT_A, service)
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
    entry = RunApprovalEntry(
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID, op_id=TARGETS_PROBE_OP_ID, target_id=row.id
    )
    requester = Operator(
        sub=service,
        name=None,
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.SERVICE,
    )
    approver = requester.model_copy(
        update={"sub": "person-approver", "principal_kind": PrincipalKind.USER}
    )
    payload = RunApprovalCreate(work_ref="run-probe-1", entries=[entry], reason="probe once")
    asked = await RunApprovalService().request(requester, payload)
    await RunApprovalService().approve(approver, asked.id)
    token = mint_token(
        _setup.key,
        sub=service,
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
        principal_kind=PrincipalKind.SERVICE.value,
    )
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://testserver",
            headers={"Authorization": f"Bearer {token}", "Meho-Work-Ref": "run-probe-1"},
        ) as client:
            response = await client.post(f"/api/v1/targets/{_setup.name}/probe")
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.delete(await session.get(OperationPolicyOverride, rule.id))

    assert response.status_code == 200, response.text
    async with get_sessionmaker()() as session:
        uses = await session.scalars(select(AuditLog).where(AuditLog.path == "approval.decision"))
        mine = [use for use in uses if use.payload.get("run_approval_id") == str(asked.id)]
    assert len(mine) == 1


_MOVED = "kc-moved.test"


@pytest.mark.parametrize("path", ["rest", "operation"])
async def test_a_host_edit_before_the_key_check_probes_only_the_new_host(
    _setup: _Setup, path: str
) -> None:
    for host in (_HOST, _MOVED):
        for prefix in ("", "/auth"):
            url = f"https://{host}{prefix}/realms/meho/protocol/openid-connect/certs"
            _setup.router.get(url).mock(side_effect=_other_keys if not prefix else _plain_404)
    await _register_probe_op()
    before = await _row(_setup.name)

    answer = await _edit_while_the_probe_starts(
        before.id, {"host": _MOVED}, lambda: _PATHS[path](_setup)
    )

    assert getattr(answer, "status_code", answer) in (200, "ok")
    assert _FakeKeycloak.probed == [_MOVED]
    assert {call.request.url.host for call in _setup.router.calls} - {"keycloak.test"} == {_MOVED}
    after = await _row(_setup.name)
    assert (after.host, after.login_keys_other_address) == (_MOVED, f"https://{_MOVED}")


def _person(setup: _Setup) -> Operator:
    return Operator(
        sub=_SUB,
        name=None,
        email=None,
        raw_jwt=_token(setup.key),
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
    )


async def _edit_by_api(setup: _Setup, row_id: uuid.UUID) -> None:
    """A person changes the host: the change the PATCH route runs."""
    async with get_sessionmaker()() as session, session.begin():
        await update_target(setup.name, TargetUpdate(host=_MOVED), _person(setup), session)


async def _edit_by_direct_update(setup: _Setup, row_id: uuid.UUID) -> None:
    """A second connection changes the host with a direct database update."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(update(TargetORM).where(TargetORM.id == row_id).values(host=_MOVED))


@pytest.mark.parametrize(
    ("edit", "proof_after"),
    # A change through the API runs its own key check for the new host,
    # which clears the old result; a direct update leaves the stored proof.
    [(_edit_by_api, None), (_edit_by_direct_update, _PROOF)],
    ids=["api", "direct"],
)
async def test_an_edit_during_the_key_read_waits_and_lands_after_the_probe(
    _setup: _Setup, edit: Callable[[_Setup, uuid.UUID], Awaitable[None]], proof_after: str | None
) -> None:
    keys_read, go_on = asyncio.Event(), asyncio.Event()

    async def _keys_then_wait(request: httpx.Request) -> httpx.Response:
        keys_read.set()
        await go_on.wait()
        return _other_keys(request)

    _setup.serve(_keys_then_wait, _plain_404)
    await _register_probe_op()
    before = await _row(_setup.name)

    probe = asyncio.create_task(_operation(_setup))
    await asyncio.wait_for(keys_read.wait(), _WAIT_SECONDS)
    editing = asyncio.create_task(edit(_setup, before.id))
    for _ in range(200):
        if await _lock_waits():
            break
        await asyncio.sleep(0.05)
    assert await _lock_waits()  # the edit waits for the lock of the probe's key check
    assert not editing.done()
    go_on.set()
    await asyncio.wait_for(asyncio.gather(probe, editing), _WAIT_SECONDS)

    after = await _row(_setup.name)
    # The probe stored its proof for the address it read; at the new host it
    # counts for nothing, so the target is high risk.
    assert (after.host, after.login_keys_other_address) == (_MOVED, proof_after)
    assert is_high_risk(after) is True


async def test_a_target_that_never_answers_ends_not_checked_and_frees_the_row(
    _setup: _Setup,
) -> None:
    never = asyncio.Event()

    async def _no_answer(request: httpx.Request) -> httpx.Response:
        await never.wait()
        return _other_keys(request)

    _setup.serve(_no_answer, _no_answer)
    await _register_probe_op()
    async with get_sessionmaker()() as session, session.begin():
        marked = update(TargetORM).where(TargetORM.name == _setup.name)
        await session.execute(marked.values(high_risk=True, high_risk_source="meho"))
    before = await _row(_setup.name)

    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(_operation(_setup), _WAIT_SECONDS)
    took = asyncio.get_running_loop().time() - started

    assert 4.5 <= took < 15, took
    assert await _audit_login_keys(before.id) == ["not_checked"]
    after = await _row(_setup.name)
    assert _state(after) == _state(before)  # the stored result and the mark stay as they were
    # The row is free: an edit lands at once.
    await asyncio.wait_for(_edit_by_direct_update(_setup, before.id), 2)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("the target does not answer")


async def _make_keycloak(setup: _Setup) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await update_target(setup.name, TargetUpdate(product="keycloak"), _person(setup), session)


class _PausedLinux(_FakeKeycloak):
    """A product probe of another product that waits until the test lets it go on."""

    product = "linux"
    impl_id = "linux-fake"
    started: ClassVar[asyncio.Event | None] = None
    go_on: ClassVar[asyncio.Event | None] = None

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        assert _PausedLinux.started is not None and _PausedLinux.go_on is not None
        _PausedLinux.started.set()
        await _PausedLinux.go_on.wait()
        return await super().fingerprint(target, operator)


async def test_a_row_that_becomes_keycloak_during_another_products_probe_ends_high_risk(
    _setup: _Setup,
) -> None:
    register_connector_v2(product="linux", version="1.x", impl_id="linux-fake", cls=_PausedLinux)
    _PausedLinux.started, _PausedLinux.go_on = asyncio.Event(), asyncio.Event()
    _setup.serve(_unreachable, _unreachable)
    await _register_probe_op()
    async with get_sessionmaker()() as session, session.begin():
        linux = update(TargetORM).where(TargetORM.name == _setup.name)
        no_proof = {"login_keys_other_address": None, "login_keys_checked_at": None}
        await session.execute(linux.values(product="linux", **no_proof))
    row = await _row(_setup.name)

    probe = asyncio.create_task(_operation(_setup))
    await asyncio.wait_for(_PausedLinux.started.wait(), _WAIT_SECONDS)
    # A person makes it a Keycloak target while the Linux product probe runs.
    editing = asyncio.create_task(_make_keycloak(_setup))
    await asyncio.wait({editing}, timeout=5)  # it lands now, unless the row is held
    _PausedLinux.go_on.set()
    await asyncio.wait_for(asyncio.gather(probe, editing), _WAIT_SECONDS)

    after = await _row(_setup.name)
    assert (after.id, after.product) == (row.id, "keycloak")
    assert (after.login_keys_other_address, after.login_keys_checked_at) == (None, None)
    assert is_high_risk(after) is True
