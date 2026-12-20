# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approved call runs only when the asker's role allows it now.

Four logins ask with the Operator role and wait: an agent login, a hosted
agent run of a person, a person's token and a service login. A person
approves. Then the call runs, in the agent's wait
(``resume_or_surface_awaiting_approval``), from an approvals surface
(``resume_dispatch_after_approval``) or as a re-run, and MEHO reads the
asker's role from a fake Keycloak (respx):

* the role dropped to Reader, or the asker has no role in the tenant (a
  person who is gone, a turned-off client, a role group or a fixed tenant
  of another tenant): nothing runs, the answer is the Reader refusal
  (``insufficient_role``), the audit row says so, and the request is ended:
  a second resumer runs nothing;
* the role did not drop: the call runs once;
* Keycloak fails or is too slow: nothing runs (``requester_role_not_read``),
  and the answer and the log hold no secret;
* no admin client set up: the role of the token counts, as before;
* the role is below the lowest role the operation needs: nothing runs;
* a refused request never runs again, also as a re-run, and a re-run
  reads the role again;
* the client read keeps to Keycloak's shapes: two fixed roles, a fixed role
  next to another mapper of the claim, an unknown role, a fixed role with
  no fixed tenant, a mapper kept out of the access token, two clients with
  one client id, a body that is not a list and ids that are no path segment.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, nullcontext
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
import structlog
from cryptography.fernet import Fernet
from sqlalchemy import select

from meho_backplane.agent.approval_wait import resume_or_surface_awaiting_approval
from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.broadcast import reset_broadcast_client_for_testing
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.operations.approval_queue import (
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.approval_rerun import (
    RerunNeedsNewApprovalError,
    RerunRefusal,
    RerunRightsRefusedError,
    _claim_rerun,
    rerun_failed_request,
)
from meho_backplane.operations.requester_role_now import (
    ASKER_ROLE_KEY,
    AskerRoleNow,
    RequesterRoleNotReadError,
    requester_role_now,
    with_role_now,
)
from meho_backplane.settings import get_settings
from tests._people_behind_helpers import give_agent_a_known_person, give_known_person

pytestmark = pytest.mark.asyncio

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a323")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b323")
_OP = "rolenowtest.change"
_CONNECTOR = "rolenowtest-1.x"
_KC = "https://keycloak.test"
_ADMIN_URL = f"{_KC}/admin/realms/meho"
_TOKEN_URL = f"{_KC}/realms/meho/protocol/openid-connect/token"
_FAKE_SECRET = "-".join(("made", "up", uuid.uuid4().hex))
_PERSON = "person-asker"
_SERVICE_USER = "service-user-of-svc"

#: The calls of the stand-in handler.
_RUNS: list[dict[str, Any]] = []


async def _handler(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    _RUNS.append(params)
    return {"executed": True}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", f"{_KC}/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("BROADCAST_REDIS_URL", "redis://broadcast.test:6379")
    for name in ("KEYCLOAK_ADMIN_URL", "KEYCLOAK_ADMIN_CLIENT_ID", "KEYCLOAK_DISCOVERY_URL"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()
    _RUNS.clear()
    yield
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()


@pytest.fixture(autouse=True)
async def _operation(_settings_env: None) -> AsyncIterator[None]:
    from meho_backplane.connectors.base import Connector
    from meho_backplane.connectors.registry import clear_registry, register_connector_v2
    from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
    from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches

    reset_dispatcher_caches()
    clear_registry()

    class _Stand(Connector):
        product = "rolenowtest"
        version = "1.x"
        impl_id = "rolenowtest"
        priority = 10

        async def fingerprint(self, host: str, port: int | None) -> FingerprintResult:
            return FingerprintResult(
                probe=ProbeResult(reachable=True, probe_method="none"),
                product="rolenowtest",
                version="1.x",
            )

        async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
            raise NotImplementedError

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:  # type: ignore[override]
            raise NotImplementedError

    register_connector_v2(product="rolenowtest", version="", impl_id="", cls=_Stand)
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_typed_operation(
        product="rolenowtest",
        version="1.x",
        impl_id="rolenowtest",
        op_id=_OP,
        handler=_handler,
        summary="A stand-in change that waits for approval.",
        description="Test.",
        parameter_schema={"type": "object"},
        requires_approval=True,
        when_to_use=None,
        embedding_service=embedding,
    )
    yield
    reset_dispatcher_caches()
    clear_registry()


def _keycloak_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", _ADMIN_URL)
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", _FAKE_SECRET)
    get_settings.cache_clear()


def _login(kind: str, tenant_id: uuid.UUID = _TENANT_A) -> Operator:
    """The login of each kind of asker, all with the Operator role in their token."""
    principal, sub, client = {
        "agent": (PrincipalKind.AGENT, "agent-asker", "agent:asker"),
        "hosted": (PrincipalKind.USER, _PERSON, None),
        "person": (PrincipalKind.USER, _PERSON, None),
        "service": (PrincipalKind.SERVICE, "service-asker", "svc-asker"),
    }[kind]
    return Operator(
        sub=sub,
        name=kind,
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=principal,
        client_id=client,
        token_checked=True,
    )


def _in_run(kind: str) -> AbstractContextManager[None]:
    return actor_delegation("agent:hosted") if kind == "hosted" else nullcontext()


def _role_group(role: str, tenant_id: uuid.UUID = _TENANT_A) -> dict[str, Any]:
    return {
        "id": f"g-{role}",
        "name": f"MEHO-{role}",
        "attributes": {"meho_tenant": [f"{tenant_id}:main:{role}"]},
    }


def _fixed(claim: str, value: str) -> dict[str, Any]:
    return {
        "protocolMapper": "oidc-hardcoded-claim-mapper",
        "config": {"claim.name": claim, "claim.value": value},
    }


def _realm(
    router: respx.MockRouter,
    kind: str,
    role: str,
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    state: str = "here",
) -> None:
    """The fake realm: the asker has *role* (``Readers``, ``Operators``) in *tenant_id*.

    *state* is ``here``, ``gone`` (no such person or client) or ``turned-off``.
    """
    router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
    if kind == "agent":
        client = {
            "id": "c-agent",
            "clientId": "agent:asker",
            "enabled": state != "turned-off",
            "protocolMappers": [
                _fixed("tenant_id", str(tenant_id)),
                _fixed("tenant_role", "read_only" if role == "Readers" else "operator"),
            ],
        }
        found = [] if state == "gone" else [client]
        router.get(f"{_ADMIN_URL}/clients").mock(return_value=httpx.Response(200, json=found))
        return
    user = _PERSON
    if kind == "service":
        client = {
            "id": "c-svc",
            "clientId": "svc-asker",
            "enabled": True,
            "serviceAccountsEnabled": True,
            "protocolMappers": [],
        }
        router.get(f"{_ADMIN_URL}/clients").mock(return_value=httpx.Response(200, json=[client]))
        router.get(f"{_ADMIN_URL}/clients/c-svc/service-account-user").mock(
            return_value=httpx.Response(200, json={"id": _SERVICE_USER, "username": "sa"})
        )
        user = _SERVICE_USER
    person = {"id": user, "username": user, "enabled": state != "turned-off"}
    router.get(f"{_ADMIN_URL}/users/{user}").mock(
        return_value=httpx.Response(404 if state == "gone" else 200, json=person)
    )
    router.get(f"{_ADMIN_URL}/users/{user}/groups").mock(
        return_value=httpx.Response(200, json=[_role_group(role, tenant_id)])
    )


def _reviewer(asker: Operator) -> Operator:
    """The person who approves, an Admin in the asker's tenant."""
    return asker.model_copy(
        update={
            "sub": "reviewer-person",
            "principal_kind": PrincipalKind.USER,
            "tenant_role": TenantRole.TENANT_ADMIN,
            "client_id": None,
            "web_session": True,
        }
    )


async def _request(awaiting: dict[str, Any]) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        row = await session.get(
            ApprovalRequest, uuid.UUID(awaiting["extras"]["approval_request_id"])
        )
    assert row is not None
    return row


def _unsaved_request(asker: Operator) -> ApprovalRequest:
    """A request of *asker* with no record of who asked, for the read alone."""
    return ApprovalRequest(
        tenant_id=asker.tenant_id,
        principal_sub=asker.sub,
        principal_kind=asker.principal_kind.value,
        op_id=_OP,
        proposed_effect={},
    )


async def _ask_and_approve(asker: Operator, kind: str) -> dict[str, Any]:
    """The asker's call waits; a person approves it. The waiting answer is given back."""
    from meho_backplane.operations import dispatch

    await give_known_person(asker)
    if kind == "hosted":
        await give_agent_a_known_person(asker.tenant_id, "agent:hosted")
    with _in_run(kind):
        first = await dispatch(
            operator=asker, connector_id=_CONNECTOR, op_id=_OP, target=None, params={"x": 1}
        )
    assert first.status == "awaiting_approval", first
    async with get_sessionmaker()() as session:
        await approve_request(
            session,
            uuid.UUID(first.extras["approval_request_id"]),
            operator=_reviewer(asker),
            params=None,
        )
        await session.commit()
    return first.model_dump(mode="json")


async def _wait(asker: Operator, kind: str, awaiting: dict[str, Any]) -> dict[str, Any]:
    with _in_run(kind):
        return await resume_or_surface_awaiting_approval(
            operator=asker,
            call_arguments={
                "connector_id": _CONNECTOR,
                "op_id": _OP,
                "params": {"x": 1},
                "target": None,
            },
            awaiting_envelope=awaiting,
            timeout_seconds=2.0,
        )


async def _refusal_rows(request_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(select(AuditLog).where(AuditLog.path == "approval.resume"))
        ).all()
    return [row for row in rows if str(row.payload.get("approval_request_id")) == request_id]


async def _assert_refused_and_ended(
    answer: dict[str, Any], awaiting: dict[str, Any], asker: Operator, kind: str, code: str
) -> None:
    assert _RUNS == []
    assert answer["extras"]["error_code"] == code, answer
    assert answer["extras"]["execution_outcome"] == "not_started"
    request_id = awaiting["extras"]["approval_request_id"]
    rows = await _refusal_rows(request_id)
    assert [row.payload["reason_code"] for row in rows] == [code]
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, uuid.UUID(request_id))
    assert row is not None and row.resumed_at is not None
    # A second resumer finds the request ended and runs nothing.
    again = await _wait(asker, kind, awaiting)
    assert again["status"] != "ok"
    assert _RUNS == []


_KINDS = ["agent", "hosted", "person", "service"]


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_role_that_dropped_to_reader_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    asker = _login(kind)
    awaiting = await _ask_and_approve(asker, kind)
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, kind, "Readers")
        answer = await _wait(asker, kind, awaiting)
    assert answer["status"] == "denied"
    assert "You have the Reader role. A Reader cannot ask for changes" in answer["error"]
    await _assert_refused_and_ended(answer, awaiting, asker, kind, "insufficient_role")


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_role_that_did_not_drop_runs_the_call_once(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    asker = _login(kind)
    awaiting = await _ask_and_approve(asker, kind)
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, kind, "Operators")
        answer = await _wait(asker, kind, awaiting)
    assert answer["status"] == "ok", answer
    assert _RUNS == [{"x": 1}]


@pytest.mark.parametrize(
    ("kind", "state", "role_tenant"),
    [
        pytest.param("person", "gone", _TENANT_A, id="person-gone"),
        pytest.param("person", "turned-off", _TENANT_A, id="person-turned-off"),
        pytest.param("person", "here", _TENANT_B, id="person-of-another-tenant"),
        pytest.param("agent", "gone", _TENANT_A, id="client-gone"),
        pytest.param("agent", "turned-off", _TENANT_A, id="client-turned-off"),
        pytest.param("agent", "here", _TENANT_B, id="client-of-another-tenant"),
        pytest.param("service", "here", _TENANT_B, id="service-user-of-another-tenant"),
    ],
)
async def test_no_role_in_the_tenant_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, kind: str, state: str, role_tenant: uuid.UUID
) -> None:
    asker = _login(kind)
    awaiting = await _ask_and_approve(asker, kind)
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, kind, "Operators", tenant_id=role_tenant, state=state)
        answer = await _wait(asker, kind, awaiting)
    await _assert_refused_and_ended(answer, awaiting, asker, kind, "insufficient_role")


async def _slow(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(1)
    return httpx.Response(200, json=[])


@pytest.mark.parametrize("failure", ["500", "403", "too-slow", "not-json"])
async def test_a_read_that_fails_runs_nothing_and_shows_no_secret(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    asker = _login("agent")
    awaiting = await _ask_and_approve(asker, "agent")
    _keycloak_on(monkeypatch)
    if failure == "too-slow":
        monkeypatch.setattr("meho_backplane.operations.requester_role_now._READ_TIMEOUT_S", 0.05)
    answers = {
        "500": httpx.Response(500, text=f"boom {_FAKE_SECRET}"),
        "403": httpx.Response(403, text="no"),
        "too-slow": _slow,
        "not-json": httpx.Response(200, json={"clients": []}),
    }
    with structlog.testing.capture_logs() as logs, respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        answer_of = answers[failure]
        if callable(answer_of):
            router.get(f"{_ADMIN_URL}/clients").mock(side_effect=answer_of)
        else:
            router.get(f"{_ADMIN_URL}/clients").mock(return_value=answer_of)
        answer = await _wait(asker, "agent", awaiting)
    assert answer["status"] == "error"
    assert "MEHO cannot read the role of the login that asked" in answer["error"]
    assert _FAKE_SECRET not in str(answer) and _FAKE_SECRET not in str(logs)
    rows = await _refusal_rows(awaiting["extras"]["approval_request_id"])
    assert _FAKE_SECRET not in str([row.payload for row in rows])
    await _assert_refused_and_ended(answer, awaiting, asker, "agent", "requester_role_not_read")


async def test_with_no_admin_client_the_token_role_counts() -> None:
    asker = _login("person")
    awaiting = await _ask_and_approve(asker, "person")
    with respx.mock(assert_all_called=True):
        answer = await _wait(asker, "person", awaiting)
    assert answer["status"] == "ok", answer
    assert _RUNS == [{"x": 1}]


@pytest.mark.parametrize(
    ("mappers", "found"),
    [
        pytest.param(
            [_fixed("tenant_role", "operator"), _fixed("tenant_role", "read_only")],
            None,
            id="two-fixed-roles",
        ),
        pytest.param(
            [
                _fixed("tenant_role", "operator"),
                {
                    "protocolMapper": "oidc-usermodel-attribute-mapper",
                    "config": {"claim.name": "tenant_role"},
                },
            ],
            None,
            id="fixed-role-and-another-mapper",
        ),
        pytest.param([_fixed("tenant_role", "boss")], None, id="unknown-role"),
        pytest.param(
            [_fixed("tenant_role", "operator"), _fixed("tenant_id", "x")], None, id="bad-tenant"
        ),
        pytest.param(
            [_fixed("tenant_role", "tenant_admin"), _fixed("tenant_id", str(_TENANT_A))],
            "Admin",
            id="fixed-admin",
        ),
        pytest.param([_fixed("tenant_role", "operator")], None, id="fixed-role-and-no-tenant"),
        pytest.param(
            [
                _fixed("tenant_role", "operator"),
                _fixed("tenant_id", str(_TENANT_A)),
                {
                    "protocolMapper": "oidc-usermodel-attribute-mapper",
                    "config": {"claim.name": "tenant_id"},
                },
            ],
            None,
            id="fixed-tenant-and-another-mapper",
        ),
        pytest.param(
            [
                _fixed("tenant_role", "tenant_admin"),
                _fixed("tenant_id", str(_TENANT_A)),
                {
                    "protocolMapper": "oidc-hardcoded-claim-mapper",
                    "config": {
                        "claim.name": "tenant_role",
                        "claim.value": "operator",
                        "access.token.claim": "false",
                    },
                },
            ],
            "Admin",
            id="mapper-out-of-the-access-token",
        ),
        pytest.param(
            [
                {
                    **_fixed("tenant_role", "operator"),
                    "config": {
                        "claim.name": "tenant_role",
                        "claim.value": "operator",
                        "access.token.claim": "false",
                    },
                },
                _fixed("tenant_id", str(_TENANT_A)),
            ],
            None,
            id="only-role-mapper-out-of-the-access-token",
        ),
        pytest.param([], None, id="no-mapper-and-no-service-account"),
    ],
)
async def test_the_client_read_keeps_to_keycloaks_shapes(
    monkeypatch: pytest.MonkeyPatch, mappers: list[dict[str, Any]], found: str | None
) -> None:
    _keycloak_on(monkeypatch)
    client = {"id": "c-1", "clientId": "agent:asker", "enabled": True, "protocolMappers": mappers}
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        router.get(f"{_ADMIN_URL}/clients").mock(return_value=httpx.Response(200, json=[client]))
        asker = _login("agent")
        assert await requester_role_now(asker, _unsaved_request(asker)) == found


async def test_two_clients_with_one_client_id_is_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keycloak_on(monkeypatch)
    client = {"id": "c-1", "clientId": "agent:asker", "enabled": True}
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        router.get(f"{_ADMIN_URL}/clients").mock(
            return_value=httpx.Response(200, json=[client, {**client, "id": "c-2"}])
        )
        asker = _login("agent")
        with pytest.raises(RequesterRoleNotReadError):
            await requester_role_now(asker, _unsaved_request(asker))


async def test_a_machine_login_with_no_client_id_has_no_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        clients = router.get(f"{_ADMIN_URL}/clients")
        login = _login("service").model_copy(update={"client_id": None})
        assert await requester_role_now(login, _unsaved_request(login)) is None
    assert clients.call_count == 0


@pytest.mark.parametrize("kind", _KINDS)
async def test_an_approve_in_the_console_reads_the_askers_role_too(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The run right after an approve (console, CLI, REST) refuses a Reader asker.

    The login that runs is the person who approved; the asker comes from
    the request.
    """
    asker = _login(kind)
    awaiting = await _ask_and_approve(asker, kind)
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, kind, "Readers")
        result = await resume_dispatch_after_approval(
            operator=_reviewer(asker), request=await _request(awaiting)
        )
    assert result.status == "denied", result
    assert result.extras["error_code"] == "insufficient_role"
    await _assert_refused_and_ended(
        result.model_dump(mode="json"), awaiting, asker, kind, "insufficient_role"
    )


async def test_an_approve_in_the_console_runs_when_the_role_did_not_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asker = _login("agent")
    awaiting = await _ask_and_approve(asker, "agent")
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "agent", "Operators")
        result = await resume_dispatch_after_approval(
            operator=_reviewer(asker), request=await _request(awaiting)
        )
    assert result.status == "ok", result
    assert _RUNS == [{"x": 1}]


async def test_a_role_below_the_operations_lowest_role_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Admin who asked for an Admin-only operation and is an Operator now runs nothing."""
    from meho_backplane.operations import role_floors

    monkeypatch.setitem(role_floors._FLOORS, _OP, TenantRole.TENANT_ADMIN)
    asker = _login("person").model_copy(update={"tenant_role": TenantRole.TENANT_ADMIN})
    awaiting = await _ask_and_approve(asker, "person")
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Operators")
        answer = await _wait(asker, "person", awaiting)
    assert answer["status"] == "denied", answer
    assert "needs the Admin role; your role is Operator" in answer["error"]
    await _assert_refused_and_ended(answer, awaiting, asker, "person", "insufficient_role")


def test_the_wait_runs_with_no_more_than_the_role_read_now() -> None:
    admin = _login("person").model_copy(
        update={"tenant_role": TenantRole.TENANT_ADMIN, "platform_admin": True}
    )
    lowered = with_role_now(admin, AskerRoleNow(read=True, role="Operator"))
    assert lowered.tenant_role is TenantRole.OPERATOR
    assert lowered.platform_admin is False
    kept = with_role_now(admin, AskerRoleNow(read=True, role="Platform Admin"))
    assert kept.tenant_role is TenantRole.TENANT_ADMIN and kept.platform_admin is True
    # The read never raises the role of the token.
    operator = _login("person")
    assert with_role_now(operator, AskerRoleNow(read=True, role="Admin")).tenant_role is (
        TenantRole.OPERATOR
    )
    assert with_role_now(operator, AskerRoleNow(read=False)) is operator


async def test_a_refused_request_is_never_run_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the refusal, a re-run by the asker is refused, also when the role is back."""
    asker = _login("person")
    awaiting = await _ask_and_approve(asker, "person")
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Readers")
        answer = await _wait(asker, "person", awaiting)
    assert answer["extras"][ASKER_ROLE_KEY] == "insufficient_role"
    request_id = uuid.UUID(awaiting["extras"]["approval_request_id"])
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Operators")
        with pytest.raises(RerunNeedsNewApprovalError) as refused:
            await rerun_failed_request(operator=asker, request_id=request_id)
    assert refused.value.reason is RerunRefusal.ASKER_ROLE_REFUSED
    # The claim of a re-run is not taken either, whatever reads the row.
    assert await _claim_rerun(asker, await _request(awaiting)) is None
    assert _RUNS == []


async def _failed_run(awaiting: dict[str, Any]) -> uuid.UUID:
    """The approved request ran and failed before it sent anything."""
    from datetime import UTC, datetime

    request_id = uuid.UUID(awaiting["extras"]["approval_request_id"])
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        row.resumed_at = datetime.now(UTC)
        row.resume_result = {
            "status": "error",
            "op_id": _OP,
            "error": "boom",
            "extras": {"execution_outcome": "not_started"},
        }
        await session.commit()
    return request_id


@pytest.mark.parametrize("kind", ["person", "agent"])
async def test_a_rerun_reads_the_role_again(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    asker = _login(kind)
    request_id = await _failed_run(await _ask_and_approve(asker, kind))
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, kind, "Readers")
        with pytest.raises(RerunRightsRefusedError) as refused:
            await rerun_failed_request(operator=asker, request_id=request_id)
    assert "insufficient_role" in refused.value.reason
    assert _RUNS == []
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
    # The re-run is refused; the request stays failed and may run later.
    assert row is not None and row.resume_result["error"] == "boom"


async def test_a_rerun_whose_role_read_fails_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asker = _login("agent")
    request_id = await _failed_run(await _ask_and_approve(asker, "agent"))
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        router.get(f"{_ADMIN_URL}/clients").mock(
            return_value=httpx.Response(500, text=f"boom {_FAKE_SECRET}")
        )
        with pytest.raises(RerunRightsRefusedError) as refused:
            await rerun_failed_request(operator=asker, request_id=request_id)
    assert "requester_role_not_read" in refused.value.reason
    assert _FAKE_SECRET not in str(refused.value)
    assert _RUNS == []


async def test_a_rerun_runs_when_the_role_did_not_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    asker = _login("person")
    request_id = await _failed_run(await _ask_and_approve(asker, "person"))
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Operators")
        outcome = await rerun_failed_request(operator=asker, request_id=request_id)
    assert outcome.result.status == "ok", outcome
    assert _RUNS == [{"x": 1}]


def _service_client(mappers: list[dict[str, Any]], client_uuid: str = "c-svc") -> dict[str, Any]:
    return {
        "id": client_uuid,
        "clientId": "svc-asker",
        "enabled": True,
        "serviceAccountsEnabled": True,
        "protocolMappers": mappers,
    }


async def test_a_service_account_of_a_client_fixed_to_another_tenant_has_no_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keycloak_on(monkeypatch)
    asker = _login("service")
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        router.get(f"{_ADMIN_URL}/clients").mock(
            return_value=httpx.Response(
                200, json=[_service_client([_fixed("tenant_id", str(_TENANT_B))])]
            )
        )
        account = router.get(f"{_ADMIN_URL}/clients/c-svc/service-account-user")
        assert await requester_role_now(asker, _unsaved_request(asker)) is None
    assert account.call_count == 0


async def test_a_service_account_is_never_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sign-in never makes a machine login a platform admin, so the read does not either."""
    _keycloak_on(monkeypatch)

    async def _always(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr("meho_backplane.operations.approver_role_now._platform_admin", _always)
    service, person = _login("service"), _login("person")
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "service", "Operators")
        assert await requester_role_now(service, _unsaved_request(service)) == "Operator"
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Operators")
        assert await requester_role_now(person, _unsaved_request(person)) == "Platform Admin"


@pytest.mark.parametrize("bad_id", ["", ".", "..", "a/b", "a%2Fb", "a\\b", "a\nb", 7])
async def test_an_id_that_is_no_path_segment_is_a_failed_read(
    monkeypatch: pytest.MonkeyPatch, bad_id: Any
) -> None:
    _keycloak_on(monkeypatch)
    asker = _login("service")
    with respx.mock(assert_all_called=False) as router:
        router.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        router.get(f"{_ADMIN_URL}/clients").mock(
            return_value=httpx.Response(200, json=[_service_client([], client_uuid=bad_id)])
        )
        with pytest.raises(RequesterRoleNotReadError):
            await requester_role_now(asker, _unsaved_request(asker))
        # The service account user's id is checked the same way.
        router.get(f"{_ADMIN_URL}/clients").mock(
            return_value=httpx.Response(200, json=[_service_client([])])
        )
        router.get(f"{_ADMIN_URL}/clients/c-svc/service-account-user").mock(
            return_value=httpx.Response(200, json={"id": bad_id})
        )
        with pytest.raises(RequesterRoleNotReadError):
            await requester_role_now(asker, _unsaved_request(asker))
    # A person's id is checked too.
    person = _login("person").model_copy(update={"sub": "..", "client_id": None})
    with pytest.raises(RequesterRoleNotReadError):
        await requester_role_now(person, _unsaved_request(person))


async def test_a_refusal_after_a_sent_step_says_the_outcome_is_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asker = _login("person")
    awaiting = await _ask_and_approve(asker, "person")
    monkeypatch.setattr(
        "meho_backplane.operations.requester_role_now.earlier_step_sent", lambda request: True
    )
    _keycloak_on(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        _realm(router, "person", "Readers")
        answer = await _wait(asker, "person", awaiting)
    assert answer["extras"]["execution_outcome"] == "uncertain"
    assert answer["extras"]["retry"] is False
    assert "A part of the operation may have run." in answer["error"]
    assert _RUNS == []
