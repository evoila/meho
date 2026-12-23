# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The operations access of a paired add-on changes in place, on the same login.

Through the real REST routes, the real dispatcher and the real approval
queue. Keycloak is a fake admin API that keeps the protocol mappers of each
client, so a token of the add-on carries the role Keycloak holds now.

* **On:** an Admin asks, an Admin approves in the web console, and the
  add-on's next token reaches the operations routes. Its login, read limits
  and standing grants are the same rows as before.
* **Off:** the operations routes answer 403 at once, also for a token that
  still has the Operator role.
* **Who:** a Reader, an Operator, a machine login and an add-on cannot ask; an
  Operator cannot approve, and an Admin cannot approve outside the web console.
* **Bad cases:** another tenant, a wrong body, a Keycloak failure at each
  step, and a pairing that changed while the request waited. Each leaves the
  add-on with no more access than before.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import select

from meho_backplane.auth.addon_routes import (
    NO_OPERATIONS_CODE,
    NO_OPERATIONS_MESSAGE,
    STALE_TOKEN_MESSAGE,
    _token_allowed_for_operations,
)
from meho_backplane.auth.keycloak_admin import KeycloakAdminClient, KeycloakAdminError
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.runner_principals import NAME_MAX_LENGTH
from meho_backplane.connectors.addon.ops import (
    ADDON_REGISTRY_CONNECTOR_ID,
    ADDON_SET_OPERATIONS_OP_ID,
    NEEDS_PERSON,
    REACHES_AFTER,
    STATE_KEY,
    addon_set_operations,
    register_addon_set_operations_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AddonPairing,
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
    ServicePrincipalGrant,
    ServicePrincipalReadScope,
    Tenant,
)
from meho_backplane.operations._preview import approved_preview_var
from meho_backplane.operations.addon_pairing import (
    AddonPairingChangedError,
    AddonPairingService,
    pairing_state,
)
from meho_backplane.operations.approval_queue import (
    UnauthorizedApprovalError,
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.approval_state_pin import state_changed_since_request
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.settings import get_settings
from tests._grant_rows import seed_grant_row
from tests._hard_to_undo_helpers import TENANT, finish, service_client, start
from tests._oidc_jwt_helpers import mint_token

_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007057")
_ADMIN_URL = "https://keycloak.test/admin/realms/meho"
#: A made-up secret of MEHO's Keycloak admin client: it must show up nowhere.
_ADMIN_SECRET = "made-up-" + "admin-value-314"
_NO_OPERATIONS = {"detail": NO_OPERATIONS_CODE, "message": NO_OPERATIONS_MESSAGE}
_STALE_TOKEN = {"detail": NO_OPERATIONS_CODE, "message": STALE_TOKEN_MESSAGE}


def _mapper(
    value: str, *, mapper_id: str = "m-role", access_token_claim: Any = "true"
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "claim.name": "tenant_role",
        "claim.value": value,
        "jsonType.label": "String",
    }
    if access_token_claim is not None:
        config["access.token.claim"] = access_token_claim
    return {
        "id": mapper_id,
        "name": "tenant-role-claim",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-hardcoded-claim-mapper",
        "config": config,
    }


class _FakeKeycloak:
    """The protocol mappers of each client, and the answers of the admin API."""

    def __init__(self) -> None:
        self.mappers: dict[str, Any] = {}
        self.get_status = 200
        self.put_status = 204
        self.puts: list[tuple[str, dict[str, Any]]] = []

    def add(self, internal_id: str, role: TenantRole) -> None:
        self.mappers[internal_id] = [
            {
                "id": "m-kind",
                "protocolMapper": "oidc-hardcoded-claim-mapper",
                "config": {"claim.name": "principal_kind", "claim.value": "service"},
            },
            _mapper(role.value),
        ]

    def role(self, internal_id: str) -> str:
        return str(self.mappers[internal_id][1]["config"]["claim.value"])

    def install(self, router: Any) -> None:
        router.post(url__regex=r".*/protocol/openid-connect/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        router.get(url__regex=rf"^{_ADMIN_URL}/clients/[^/]+/protocol-mappers/models$").mock(
            side_effect=self._get
        )
        router.put(url__regex=rf"^{_ADMIN_URL}/clients/[^/]+/protocol-mappers/models/[^/]+$").mock(
            side_effect=self._put
        )

    def _get(self, request: httpx.Request) -> httpx.Response:
        if self.get_status != 200:
            return httpx.Response(self.get_status)
        internal_id = request.url.path.split("/")[-3]
        if internal_id not in self.mappers:
            return httpx.Response(404)
        return httpx.Response(200, json=self.mappers[internal_id])

    def _put(self, request: httpx.Request) -> httpx.Response:
        if self.put_status not in (200, 204):
            return httpx.Response(self.put_status)
        parts = request.url.path.split("/")
        body = json.loads(request.content)
        self.puts.append((parts[-4], body))
        self.mappers[parts[-4]] = [
            body if entry["id"] == parts[-1] else entry for entry in self.mappers[parts[-4]]
        ]
        return httpx.Response(self.put_status)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", _ADMIN_URL)
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", _ADMIN_SECRET)
    start(monkeypatch)
    yield
    finish()


@pytest.fixture
def keycloak() -> _FakeKeycloak:
    return _FakeKeycloak()


@pytest.fixture
async def client(keycloak: _FakeKeycloak) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=TENANT, slug="set-ops", name="Set ops"))
        session.add(Tenant(id=_OTHER_TENANT, slug="set-ops-two", name="Set ops two"))
        await session.commit()
    await register_addon_set_operations_operation(embedding_service=embedding)
    async with service_client() as pair:
        keycloak.install(respx.mock)
        yield pair


async def _pairing(
    keycloak: _FakeKeycloak,
    name: str = "ops",
    *,
    operations: bool = False,
    tenant: uuid.UUID = TENANT,
    sub: str | None = None,
) -> uuid.UUID:
    """A paired add-on, with the role Keycloak has for that choice."""
    internal_id = f"kc-{tenant.hex[-4:]}-{name}"
    keycloak.add(internal_id, TenantRole.OPERATOR if operations else TenantRole.READ_ONLY)
    row = AddonPairing(
        tenant_id=tenant,
        name=name,
        keycloak_client_id=f"addon:{name}" if tenant == TENANT else f"addon:{name}-two",
        keycloak_internal_id=internal_id,
        service_account_sub=sub or f"sa-{tenant.hex[-4:]}-{name}",
        owner_sub="owner",
        contract_version=1,
        addon_contract_version=1,
        addon_min_backplane_version=1,
        created_by_sub="person-admin",
        operations_access=operations,
    )
    async with get_sessionmaker()() as session:
        session.add(row)
        await session.commit()
        return row.id


async def _row(name: str = "ops", tenant: uuid.UUID = TENANT) -> AddonPairing:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(AddonPairing).where(
                    AddonPairing.name == name, AddonPairing.tenant_id == tenant
                )
            )
        ).scalar_one()


def _person(
    key: Any, role: TenantRole, *, tenant: uuid.UUID = TENANT, **claims: Any
) -> dict[str, str]:
    token = mint_token(
        key, sub="person-asks", tenant_role=role.value, tenant_id=str(tenant), **claims
    )
    return {"Authorization": f"Bearer {token}"}


async def _addon(
    key: Any,
    keycloak: _FakeKeycloak,
    name: str = "ops",
    *,
    iat: int | None = None,
) -> dict[str, str]:
    """A new token of the add-on: the role is the one Keycloak holds now."""
    row = await _row(name)
    extra: dict[str, Any] = {"client_id": row.keycloak_client_id}
    if iat is not None:
        extra["iat"] = iat
        extra["nbf"] = iat
    token = mint_token(
        key,
        sub=row.service_account_sub,
        tenant_role=keycloak.role(row.keycloak_internal_id),
        tenant_id=str(TENANT),
        principal_kind="service",
        extra_claims=extra,
    )
    return {"Authorization": f"Bearer {token}"}


async def _ask(
    client: tuple[httpx.AsyncClient, Any],
    wanted: Any,
    *,
    name: str = "ops",
    role: TenantRole = TenantRole.TENANT_ADMIN,
    tenant: uuid.UUID = TENANT,
) -> httpx.Response:
    ac, key = client
    return await ac.put(
        f"/api/v1/addons/pairings/{name}/operations-access",
        json={"operations_access": wanted},
        headers=_person(key, role, tenant=tenant),
    )


def _decider(
    role: TenantRole = TenantRole.TENANT_ADMIN,
    *,
    web: bool = True,
    tenant: uuid.UUID = TENANT,
) -> Operator:
    return Operator(
        sub="person-decides",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=tenant,
        tenant_role=role,
        principal_kind=PrincipalKind.USER,
        web_session=web,
    )


async def _approve(answer: httpx.Response, decider: Operator | None = None) -> Any:
    """Approve the waiting request of *answer* and run it, as the web console does."""
    assert answer.status_code == 202, answer.text
    decider = decider or _decider()
    async with get_sessionmaker()() as session:
        request = await approve_request(
            session, uuid.UUID(answer.json()["approval_request_id"]), operator=decider
        )
        await session.commit()
    return await resume_dispatch_after_approval(operator=decider, request=request)


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars().all())


async def _everything_stored() -> str:
    """Every approval request and audit row as text."""
    async with get_sessionmaker()() as session:
        audit = (await session.execute(select(AuditLog))).scalars().all()
    requests = await _requests()
    return json.dumps(
        [[row.path, row.payload] for row in audit]
        + [[row.params, row.proposed_effect] for row in requests],
        default=str,
    )


# ---------------------------------------------------------------------------
# On and off
# ---------------------------------------------------------------------------


async def test_on_keeps_the_login_its_read_limits_and_its_grants(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    pairing_id = await _pairing(keycloak)
    sub = (await _row()).service_account_sub
    scope = await ac.put(
        f"/api/v1/service-principals/read-scopes/{sub}",
        json={"entries": [{"target_name_pattern": "box-*"}]},
        headers=_person(key, TenantRole.OPERATOR),
    )
    assert scope.status_code == 200, scope.text
    await seed_grant_row(
        model=ServicePrincipalGrant,
        tenant_id=TENANT,
        principal_sub=sub,
        op_id="made.up",
        connector_id="made-1.x",
        target_id=None,
    )

    async def limits() -> tuple[list[Any], list[Any]]:
        async with get_sessionmaker()() as session:
            grants = (await session.execute(select(ServicePrincipalGrant))).scalars().all()
            scopes = (await session.execute(select(ServicePrincipalReadScope))).scalars().all()
        return [(g.id, g.principal_sub, g.op_id) for g in grants], [
            (s.id, s.principal_sub) for s in scopes
        ]

    before = await limits()
    assert before[0] and before[1]
    closed = await ac.get("/api/v1/targets", headers=await _addon(key, keycloak))
    assert (closed.status_code, closed.json()) == (403, _NO_OPERATIONS)

    answer = await _ask(client, True)
    assert answer.status_code == 202, answer.text
    assert answer.json()["op_id"] == ADDON_SET_OPERATIONS_OP_ID
    assert "an Admin approves it in the web console" in answer.json()["message"]
    # Nothing changes before the approval.
    assert (await _row()).operations_access is False
    assert keycloak.puts == []

    result = await _approve(answer)
    assert result.status == "ok", result
    assert result.result["operations_access"] is True
    assert result.result["login_sub"] == sub

    row = await _row()
    assert (row.id, row.service_account_sub, row.operations_access) == (pairing_id, sub, True)
    assert keycloak.role(row.keycloak_internal_id) == TenantRole.OPERATOR.value
    # Only the value of the one mapper changed; the rest of it was written back.
    assert keycloak.puts == [(row.keycloak_internal_id, _mapper("operator"))]
    assert await limits() == before
    opened = await ac.get("/api/v1/targets", headers=await _addon(key, keycloak))
    assert opened.status_code == 200, opened.text

    for path in ("/api/v1/addons/pairings/ops", "/api/v1/addons/pairings"):
        shown = (await ac.get(path, headers=_person(key, TenantRole.OPERATOR))).json()
        entry = shown["items"][0] if "items" in shown else shown
        assert entry["operations_access"] is True
        assert entry["service_account_sub"] == sub
    assert _ADMIN_SECRET not in await _everything_stored()


async def test_off_closes_the_operations_routes_at_once(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=True)
    old_token = await _addon(key, keycloak)
    assert (await ac.get("/api/v1/targets", headers=old_token)).status_code == 200

    result = await _approve(await _ask(client, False))
    assert result.status == "ok", result
    assert keycloak.role((await _row()).keycloak_internal_id) == TenantRole.READ_ONLY.value
    for headers in (old_token, await _addon(key, keycloak)):
        for path in ("/api/v1/targets", "/api/v1/operations/groups"):
            refused = await ac.get(path, headers=headers)
            assert (refused.status_code, refused.json()) == (403, _NO_OPERATIONS)
    alive = await ac.get("/api/v1/health/live", headers=old_token)
    assert alive.status_code == 200


async def test_pre_approval_reader_token_cannot_call_operations_routes_after_on(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=False)
    pre_on_token = await _addon(key, keycloak)

    result = await _approve(await _ask(client, True))
    assert result.status == "ok", result
    assert (await _row()).operations_access is True

    preview_body = _call(True)
    for method, path, body in (
        ("POST", "/api/v1/operations/preview", preview_body),
        ("GET", "/api/v1/targets", None),
        ("GET", "/api/v1/operations/groups", None),
    ):
        refused = await ac.request(method, path, json=body, headers=pre_on_token)
        assert (refused.status_code, refused.json()) == (403, _STALE_TOKEN)
    assert (await ac.get("/api/v1/health/live", headers=pre_on_token)).status_code == 200

    post_on_token = await _addon(key, keycloak)
    assert (await ac.get("/api/v1/targets", headers=post_on_token)).status_code == 200
    preview_ok = await ac.post(
        "/api/v1/operations/preview", json=preview_body, headers=post_on_token
    )
    assert preview_ok.status_code == 200, preview_ok.text


async def test_pre_off_operator_token_is_rejected_after_off_on_cycle(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=True)
    # Token issued before the off/on cycle: still unexpired and still carries
    # the Operator role, but its ``iat`` predates the latest pairing update.
    pre_off_token = await _addon(key, keycloak, iat=int(time.time()) - 10)
    assert (await _approve(await _ask(client, False))).status == "ok"
    assert (await _approve(await _ask(client, True))).status == "ok"

    preview_body = _call(True)
    for method, path, body in (
        ("POST", "/api/v1/operations/preview", preview_body),
        ("GET", "/api/v1/targets", None),
        ("GET", "/api/v1/operations/groups", None),
    ):
        refused = await ac.request(method, path, json=body, headers=pre_off_token)
        assert (refused.status_code, refused.json()) == (403, _STALE_TOKEN)
    assert (await ac.get("/api/v1/health/live", headers=pre_off_token)).status_code == 200

    # A freshly minted Operator token works, and keeps working after a heartbeat
    # (heartbeats stamp ``last_seen_at`` without bumping ``updated_at``).
    post_on_token = await _addon(key, keycloak)
    assert (await ac.get("/api/v1/targets", headers=post_on_token)).status_code == 200
    beat = await ac.post("/api/v1/addons/pairings/ops/heartbeat", headers=post_on_token)
    assert beat.status_code == 200, beat.text
    assert (await ac.get("/api/v1/targets", headers=post_on_token)).status_code == 200

    # Fail closed when a token carries no ``iat`` claim.
    row = await _row()
    no_iat = Operator(
        sub=row.service_account_sub or "sa-ops",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.SERVICE,
        token_iat=None,
    )
    assert _token_allowed_for_operations(no_iat, row) is False


@pytest.mark.parametrize("wanted", [True, False])
async def test_the_card_names_the_pairing_and_what_it_reaches_after(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, wanted: bool
) -> None:
    pairing_id = await _pairing(keycloak, operations=not wanted)
    assert (await _ask(client, wanted)).status_code == 202
    (request,) = await _requests()
    assert request.rights_change is True
    card = request.proposed_effect["preview"]
    assert card[STATE_KEY] == {
        "id": str(pairing_id),
        "name": "ops",
        "client_id": "addon:ops",
        "login_sub": (await _row()).service_account_sub,
        "operations_access": not wanted,
    }
    assert card["operations_access_after"] is wanted
    assert card["reaches_after"] == REACHES_AFTER[wanted]


# ---------------------------------------------------------------------------
# Who asks and who approves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", [TenantRole.READ_ONLY, TenantRole.OPERATOR])
async def test_a_reader_or_operator_cannot_ask(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, role: TenantRole
) -> None:
    await _pairing(keycloak)
    refused = await _ask(client, True, role=role)
    assert (refused.status_code, refused.json()["detail"]) == (403, "insufficient_role")
    # The same through the dispatcher, without the route.
    call = await call_operation(_decider(role, web=False), _call(True))
    assert call["status"] == "denied", call
    assert await _requests() == []


def _call(wanted: Any, name: str = "ops") -> dict[str, Any]:
    return {
        "connector_id": ADDON_REGISTRY_CONNECTOR_ID,
        "op_id": ADDON_SET_OPERATIONS_OP_ID,
        "params": {"name": name, "operations_access": wanted},
    }


@pytest.mark.parametrize("kind", ["service", "agent"])
async def test_a_machine_login_cannot_ask(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, kind: str
) -> None:
    ac, key = client
    await _pairing(keycloak)
    refused = await ac.put(
        "/api/v1/addons/pairings/ops/operations-access",
        json={"operations_access": True},
        headers=_person(key, TenantRole.TENANT_ADMIN, principal_kind=kind),
    )
    assert refused.status_code == 403, refused.text
    assert "human_principal_required" in refused.text
    machine = _decider(TenantRole.TENANT_ADMIN, web=False).model_copy(
        update={"principal_kind": PrincipalKind(kind)}
    )
    call = await call_operation(machine, _call(True))
    assert call["status"] == "denied", call
    assert NEEDS_PERSON in json.dumps(call)
    assert await _requests() == []


async def test_an_addon_cannot_ask_for_itself_or_for_another(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=True)
    await _pairing(keycloak, "plain")
    headers = await _addon(key, keycloak)
    route = await ac.put(
        "/api/v1/addons/pairings/plain/operations-access",
        json={"operations_access": True},
        headers=headers,
    )
    assert (route.status_code, route.json()["detail"]) == (403, "addon_route_closed")
    call = await ac.post("/api/v1/operations/call", json=_call(True, "plain"), headers=headers)
    assert call.json().get("status") == "denied", call.text
    assert await _requests() == []
    assert (await _row("plain")).operations_access is False


@pytest.mark.parametrize(
    "decider",
    [
        _decider(TenantRole.OPERATOR),
        _decider(TenantRole.READ_ONLY),
        _decider(TenantRole.TENANT_ADMIN, web=False),
    ],
    ids=["operator", "reader", "admin-on-the-command-line"],
)
async def test_only_an_admin_in_the_web_console_approves(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, decider: Operator
) -> None:
    await _pairing(keycloak)
    answer = await _ask(client, True)
    with pytest.raises(UnauthorizedApprovalError):
        await _approve(answer, decider)
    assert (await _row()).operations_access is False
    assert keycloak.puts == []


async def test_the_operation_is_a_change_of_rights_that_always_waits(
    client: tuple[httpx.AsyncClient, Any],
) -> None:
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.op_id == ADDON_SET_OPERATIONS_OP_ID
                )
            )
        ).scalar_one()
    assert (row.safety_level, row.requires_approval, row.changes_rights) == (
        "dangerous",
        True,
        True,
    )


# ---------------------------------------------------------------------------
# Another tenant and wrong input
# ---------------------------------------------------------------------------


async def test_another_tenant_cannot_ask_and_its_addon_of_the_same_name_is_untouched(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    await _pairing(keycloak, "only-one")
    missing = await _ask(client, True, name="only-one", tenant=_OTHER_TENANT)
    assert (missing.status_code, missing.json()["detail"]) == (404, "addon_not_paired")
    call = await call_operation(
        _decider(TenantRole.TENANT_ADMIN, web=False, tenant=_OTHER_TENANT), _call(True, "only-one")
    )
    assert call["status"] != "awaiting_approval", call
    assert await _requests() == []

    await _pairing(keycloak)
    await _pairing(keycloak, tenant=_OTHER_TENANT)
    result = await _approve(await _ask(client, True))
    assert result.status == "ok", result
    assert (await _row()).operations_access is True
    other = await _row(tenant=_OTHER_TENANT)
    assert other.operations_access is False
    assert keycloak.role(other.keycloak_internal_id) == TenantRole.READ_ONLY.value


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"operations_access": None},
        {"operations_access": "yes"},
        {"operations_access": 1},
        {"operations_access": True, "name": "other"},
    ],
)
async def test_a_wrong_body_is_refused(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, body: dict[str, Any]
) -> None:
    ac, key = client
    await _pairing(keycloak)
    refused = await ac.put(
        "/api/v1/addons/pairings/ops/operations-access",
        json=body,
        headers=_person(key, TenantRole.TENANT_ADMIN),
    )
    assert refused.status_code == 422, refused.text
    assert await _requests() == []


async def test_an_overlong_name_is_refused(
    client: tuple[httpx.AsyncClient, Any],
) -> None:
    ac, key = client
    long_name = "a" * (NAME_MAX_LENGTH + 1)
    refused = await ac.put(
        f"/api/v1/addons/pairings/{long_name}/operations-access",
        json={"operations_access": True},
        headers=_person(key, TenantRole.TENANT_ADMIN),
    )
    assert refused.status_code == 422, refused.text
    assert await _requests() == []


async def test_an_addon_that_is_not_paired_answers_404(
    client: tuple[httpx.AsyncClient, Any],
) -> None:
    missing = await _ask(client, True, name="nobody")
    assert (missing.status_code, missing.json()["detail"]) == (404, "addon_not_paired")
    assert await _requests() == []


# ---------------------------------------------------------------------------
# Failures leave the add-on closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("get_status", "put_status"), [(500, 204), (404, 204), (200, 403)])
async def test_on_that_fails_in_keycloak_opens_nothing(
    client: tuple[httpx.AsyncClient, Any],
    keycloak: _FakeKeycloak,
    get_status: int,
    put_status: int,
) -> None:
    await _pairing(keycloak)
    answer = await _ask(client, True)
    keycloak.get_status, keycloak.put_status = get_status, put_status
    result = await _approve(answer)
    assert result.status == "error", result
    assert "still has no access to operations" in str(result.extras), result
    row = await _row()
    assert row.operations_access is False
    assert keycloak.role(row.keycloak_internal_id) == TenantRole.READ_ONLY.value
    assert _ADMIN_SECRET not in await _everything_stored() + str(result)


async def test_repeated_on_that_fails_in_keycloak_keeps_existing_access_and_reports_it(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=True)
    existing_token = await _addon(key, keycloak)
    assert (await ac.get("/api/v1/targets", headers=existing_token)).status_code == 200

    answer = await _ask(client, True)
    keycloak.get_status = 500
    result = await _approve(answer)
    assert result.status == "error", result
    assert "still has operations access" in str(result.extras), result
    assert "still has no access" not in str(result.extras), result
    assert (await _row()).operations_access is True
    assert (await ac.get("/api/v1/targets", headers=existing_token)).status_code == 200


async def test_off_that_fails_in_keycloak_still_closes_and_a_new_request_finishes(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    ac, key = client
    await _pairing(keycloak, operations=True)
    token = await _addon(key, keycloak)
    answer = await _ask(client, False)
    keycloak.put_status = 500
    result = await _approve(answer)
    assert result.status == "error", result
    assert "routes are closed" in str(result.extras), result
    row = await _row()
    assert row.operations_access is False
    assert keycloak.role(row.keycloak_internal_id) == TenantRole.OPERATOR.value
    refused = await ac.get("/api/v1/targets", headers=token)
    assert (refused.status_code, refused.json()) == (403, _NO_OPERATIONS)

    keycloak.put_status = 204
    result = await _approve(await _ask(client, False))
    assert result.status == "ok", result
    assert keycloak.role(row.keycloak_internal_id) == TenantRole.READ_ONLY.value


async def test_no_keycloak_admin_client_opens_nothing(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _pairing(keycloak)
    answer = await _ask(client, True)
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", "")
    get_settings.cache_clear()
    result = await _approve(answer)
    assert result.status == "error", result
    assert "not set up" in str(result.extras), result
    assert (await _row()).operations_access is False


@pytest.mark.parametrize("change", ["paired_anew", "unpaired", "choice"])
async def test_an_approved_change_runs_only_on_the_pairing_of_the_card(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, change: str
) -> None:
    await _pairing(keycloak)
    answer = await _ask(client, True)
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(AddonPairing))).scalar_one()
        if change == "choice":
            row.operations_access = True
        else:
            await session.delete(row)
        await session.commit()
    if change == "paired_anew":
        await _pairing(keycloak, sub="sa-new")
    decider = _decider()
    async with get_sessionmaker()() as session:
        request = await approve_request(
            session, uuid.UUID(answer.json()["approval_request_id"]), operator=decider
        )
        await session.commit()
    assert await state_changed_since_request(decider, request, None, _call(True)["params"])

    result = await resume_dispatch_after_approval(operator=decider, request=request)
    assert result.status == "denied", result
    assert keycloak.puts == []
    if change == "paired_anew":
        assert (await _row()).operations_access is False


@pytest.mark.parametrize("wanted", [True, False])
async def test_the_change_compares_the_locked_pairing_with_the_card_once_more(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak, wanted: bool
) -> None:
    """A pairing made anew between the check before the run and the run is not changed."""
    await _pairing(keycloak, operations=not wanted)
    card = {**pairing_state(await _row()), "id": str(uuid.uuid4()), "login_sub": "sa-old"}
    with pytest.raises(AddonPairingChangedError):
        await AddonPairingService().set_operations_access(TENANT, "ops", wanted, expected=card)
    assert (await _row()).operations_access is not wanted
    assert keycloak.puts == []


async def test_a_run_with_a_card_that_shows_no_pairing_changes_nothing(
    client: tuple[httpx.AsyncClient, Any], keycloak: _FakeKeycloak
) -> None:
    await _pairing(keycloak)
    token = approved_preview_var.set((ADDON_SET_OPERATIONS_OP_ID, {"result_if_run": "fails"}))
    try:
        with pytest.raises(ValueError, match="shows no pairing"):
            await addon_set_operations(_decider(), None, _call(True)["params"])
    finally:
        approved_preview_var.reset(token)
    assert (await _row()).operations_access is False
    assert keycloak.puts == []


# ---------------------------------------------------------------------------
# The Keycloak call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"error": "x"}),
        httpx.Response(200, json=["x"]),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[_mapper("operator"), _mapper("read_only", mapper_id="m-2")]),
        httpx.Response(200, json=[{**_mapper("operator"), "protocolMapper": "oidc-script-mapper"}]),
        httpx.Response(200, json=[{**_mapper("operator"), "id": ""}]),
        httpx.Response(200, json=[{**_mapper("operator"), "config": None}]),
        httpx.Response(200, json=[_mapper("operator", access_token_claim=None)]),
        httpx.Response(200, json=[_mapper("operator", access_token_claim="false")]),
        httpx.Response(200, json=[_mapper("operator", access_token_claim=False)]),
        httpx.Response(200, json=[_mapper("operator", access_token_claim="")]),
        httpx.Response(403),
        httpx.Response(302),
    ],
    ids=[
        "not-json",
        "no-list",
        "no-objects",
        "no-mapper",
        "two-mappers",
        "other-type",
        "no-id",
        "no-config",
        "missing-access-token-claim",
        "false-str-access-token-claim",
        "false-bool-access-token-claim",
        "empty-access-token-claim",
        "forbidden",
        "redirect",
    ],
)
async def test_an_unclear_mapper_answer_writes_nothing(answer: httpx.Response) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=r".*/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        router.get(url__regex=r".*/protocol-mappers/models$").mock(return_value=answer)
        put = router.put(url__regex=r".*").mock(return_value=httpx.Response(204))
        async with KeycloakAdminClient.from_settings() as kc:
            with pytest.raises(KeycloakAdminError) as raised:
                await kc.set_client_tenant_role("kc-1", "read_only")
    assert put.called is False
    assert _ADMIN_SECRET not in str(raised.value)


@pytest.mark.parametrize("claim_flag", ["true", "TRUE", True])
async def test_enabled_access_token_claim_mapper_writes(claim_flag: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=r".*/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        router.get(url__regex=r".*/protocol-mappers/models$").mock(
            return_value=httpx.Response(
                200, json=[_mapper("operator", access_token_claim=claim_flag)]
            )
        )
        put = router.put(url__regex=r".*/protocol-mappers/models/m-role$").mock(
            return_value=httpx.Response(204)
        )
        async with KeycloakAdminClient.from_settings() as kc:
            await kc.set_client_tenant_role("kc-1", "read_only")
    assert put.called is True


@pytest.mark.parametrize("method", ["get", "put"])
async def test_a_network_error_is_a_keycloak_error(method: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=r".*/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        slow = httpx.ReadTimeout("slow")
        router.get(url__regex=r".*/protocol-mappers/models$").mock(
            side_effect=slow
            if method == "get"
            else [httpx.Response(200, json=[_mapper("operator")])]
        )
        router.put(url__regex=r".*/protocol-mappers/models/m-role$").mock(side_effect=slow)
        async with KeycloakAdminClient.from_settings() as kc:
            with pytest.raises(KeycloakAdminError, match="network error"):
                await kc.set_client_tenant_role("kc-1", "read_only")


@pytest.mark.parametrize(
    "bad_mapper_id",
    [".", "..", "a/b", "a\\b", "%2e%2e", "%2F", "m\x00role", "m\x7frole"],
)
async def test_invalid_mapper_id_is_rejected_before_put(bad_mapper_id: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=r".*/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        router.get(url__regex=r".*/protocol-mappers/models$").mock(
            return_value=httpx.Response(200, json=[_mapper("operator", mapper_id=bad_mapper_id)])
        )
        put = router.put(url__regex=r".*").mock(return_value=httpx.Response(204))
        async with KeycloakAdminClient.from_settings() as kc:
            with pytest.raises(KeycloakAdminError, match="single path segment"):
                await kc.set_client_tenant_role("kc-1", "read_only")
    assert put.called is False


@pytest.mark.parametrize(
    "bad_client_id",
    ["", ".", "..", "../other", "a/b", "a\\b", "%2e%2e", "%2F", "kc\x00id", "kc\n1"],
)
async def test_invalid_client_id_is_rejected_before_get(bad_client_id: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=r".*/token$").mock(
            return_value=httpx.Response(200, json={"access_token": "admin-tok"})
        )
        get = router.get(url__regex=r".*").mock(return_value=httpx.Response(200, json=[]))
        put = router.put(url__regex=r".*").mock(return_value=httpx.Response(204))
        async with KeycloakAdminClient.from_settings() as kc:
            with pytest.raises(KeycloakAdminError, match="single path segment"):
                await kc.set_client_tenant_role(bad_client_id, "read_only")
    assert get.called is False
    assert put.called is False
