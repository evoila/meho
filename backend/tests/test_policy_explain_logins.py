# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Explain for a real login gives the answer of the login's own call.

The policy gate decides once for the login as its token gives it, and once
for the login that :func:`login_operator` builds. Both must agree, also where
a stored grant changes the answer.
"""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx

from meho_backplane.auth.keycloak_admin import KeycloakAdminError
from meho_backplane.auth.operator import Operator, PrincipalKind, RoleGroup, TenantRole
from meho_backplane.auth.tenant_people import GroupPeople, Person, TenantPeople
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AddonPairing,
    AgentPermission,
    AgentPrincipal,
    MachineLogin,
    PrincipalBlock,
    ServicePrincipalGrant,
    Tenant,
)
from meho_backplane.policy import explain_logins
from meho_backplane.policy.explain import CallQuestion, explain_call
from meho_backplane.policy.explain_asker import ExplainInputError
from meho_backplane.policy.explain_logins import list_logins, login_operator

from . import _install_limits_helpers as h
from . import test_keycloak_admin as kc
from ._grant_rows import seed_grant_row
from ._install_limits_helpers import embedding_fixture  # noqa: F401
from ._targets_helpers import _settings_env  # noqa: F401

TENANT = h.TENANT
OTHER = uuid.UUID("00000000-0000-4000-8000-00000000c504")
READ, WRITE, CONNECTOR = "inslim.vm.list", "inslim.vm.restart", "inslim-1.x"
_ADMIN = h.person("admin-a", platform_admin=False)
_PERSON = Person(
    id="u-olga",
    username="olga",
    name="",
    enabled=True,
    service_login=False,
    several_groups=False,
    own_values=False,
)

pytestmark = pytest.mark.asyncio


def _addon(name: str, *, access: bool, tenant_id: uuid.UUID = TENANT) -> AddonPairing:
    return AddonPairing(
        tenant_id=tenant_id,
        name=name,
        keycloak_client_id=f"addon:{name}",
        keycloak_internal_id=name,
        service_account_sub=f"sub-{name}",
        owner_sub="admin-a",
        contract_version=1,
        addon_contract_version=1,
        addon_min_backplane_version=1,
        created_by_sub="admin-a",
        operations_access=access,
    )


def _agent(name: str, *, revoked: bool = False, tenant_id: uuid.UUID = TENANT) -> AgentPrincipal:
    return AgentPrincipal(
        tenant_id=tenant_id,
        name=name,
        keycloak_client_id=f"agent:{name}",
        keycloak_internal_id=name,
        owner_sub="admin-a",
        created_by_sub="admin-a",
        revoked=revoked,
    )


def _permission(principal: str, op_pattern: str, verdict: str) -> AgentPermission:
    return AgentPermission(
        tenant_id=TENANT,
        principal_sub=principal,
        op_pattern=op_pattern,
        target_scope="*",
        verdict=verdict,
        created_by_sub="admin-a",
    )


def _people(monkeypatch: pytest.MonkeyPatch, *people: Person, group: RoleGroup) -> AsyncMock:
    found = TenantPeople(
        by_role={kind: (GroupPeople("/g", people),) if kind is group else () for kind in RoleGroup},
        no_access=(),
        platform_admins=(),
    )
    reader = AsyncMock(return_value=found)
    monkeypatch.setattr(explain_logins, "read_tenant_people", reader)
    return reader


class _Realm:
    """The Keycloak admin client: the service account of client ``x`` has the id ``sa-x``."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    @classmethod
    def from_settings(cls) -> _Realm:
        return cls()

    async def __aenter__(self) -> _Realm:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def get_service_account_user_id(self, keycloak_internal_id: str) -> str:
        if self.error is not None:
            raise self.error
        return f"sa-{keycloak_internal_id}"


async def _add(*rows: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(rows)


@pytest.fixture(autouse=True)
async def _seeded(
    _settings_env: None,  # noqa: F811
    embedding: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await h.setup_ops(embedding)
    async with get_sessionmaker()() as session, session.begin():
        for tenant_id, slug in ((TENANT, "t-504-a"), (OTHER, "t-504-b")):
            await session.merge(Tenant(id=tenant_id, slug=slug, name=slug))
    _people(monkeypatch, _PERSON, group=RoleGroup.OPERATORS)
    monkeypatch.setattr(explain_logins, "KeycloakAdminClient", _Realm)


async def _answer(asker: Operator, op_id: str) -> tuple[Any, ...]:
    found = await explain_call(
        CallQuestion(asker=asker, me=False, connector_id=CONNECTOR, op_id=op_id)
    )
    assert found.status == "ok", found.error
    assert found.today is not None
    return found.answer, found.today.reason, found.approvers


def _token_login(sub: str, kind: PrincipalKind, client_id: str | None = None) -> Operator:
    """The login as its own token gives it."""
    return Operator(
        sub=sub,
        tenant_id=TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
        client_id=client_id,
        raw_jwt="header.payload.signature",
        token_checked=True,
    )


@pytest.mark.parametrize("op_id", [READ, WRITE])
@pytest.mark.parametrize(
    "who",
    ["person", "agent", "agent-refused", "agent-allowed", "agent-sub", "addon", "service", "plain"],
)
async def test_the_answer_is_the_one_of_the_real_login(who: str, op_id: str) -> None:
    await _add(
        _agent("a"),
        _agent("denied"),
        _agent("allowed"),
        _agent("sub"),
        _addon("x", access=True),
        MachineLogin(tenant_id=TENANT, sub="svc-1", kind="service"),
        MachineLogin(tenant_id=TENANT, sub="svc-2", kind="service"),
        _permission("agent:denied", "inslim.*", "deny"),
        _permission("agent:allowed", "inslim.*", "auto-execute"),
        # Both ids of one agent count: the client is allowed, its token's id is not.
        _permission("agent:sub", "inslim.*", "auto-execute"),
        _permission("sa-sub", WRITE, "deny"),
    )
    for sub in ("sub-x", "svc-1"):
        await seed_grant_row(
            model=ServicePrincipalGrant,
            tenant_id=TENANT,
            principal_sub=sub,
            op_id=WRITE,
            connector_id=CONNECTOR,
        )
    service, agent = PrincipalKind.SERVICE, PrincipalKind.AGENT
    login, groups, real, writes = {
        "person": ("u-olga", [], _token_login("u-olga", PrincipalKind.USER), "wait"),
        "agent": ("agent:a", [], _token_login("sa-a", agent, "agent:a"), "deny"),
        "agent-refused": (
            "agent:denied",
            [],
            _token_login("sa-denied", agent, "agent:denied"),
            "deny",
        ),
        "agent-allowed": (
            "agent:allowed",
            [],
            _token_login("sa-allowed", agent, "agent:allowed"),
            "wait",
        ),
        "agent-sub": ("agent:sub", [], _token_login("sa-sub", agent, "agent:sub"), "deny"),
        "addon": ("sub-x", [], _token_login("sub-x", service, "addon:x"), "run"),
        "service": ("svc-1", ["Operators"], _token_login("svc-1", service), "run"),
        "plain": ("svc-2", ["Operators"], _token_login("svc-2", service), "wait"),
    }[who]
    asked = await _answer(await login_operator(_ADMIN, login=login, groups=groups), op_id)
    assert asked == await _answer(real, op_id)
    if op_id == WRITE:
        assert asked[0] == writes


async def test_a_person_in_the_console_runs_what_waits_for_their_tool() -> None:
    answers = [
        (await _answer(await login_operator(_ADMIN, login="u-olga", via=via), WRITE))[0]
        for via in ("web", "token")
    ]
    assert answers == ["run", "wait"]


async def test_the_list_holds_only_logins_of_the_tenant() -> None:
    await _add(
        _agent("a"),
        _agent("gone", revoked=True),
        _agent("b", tenant_id=OTHER),
        _addon("x", access=False),
        _addon("y", access=True, tenant_id=OTHER),
        MachineLogin(tenant_id=TENANT, sub="svc-1", kind="service"),
        MachineLogin(tenant_id=TENANT, sub="sub-x", kind="service"),
        MachineLogin(tenant_id=TENANT, sub="runner-1", kind="runner"),
        MachineLogin(tenant_id=OTHER, sub="svc-2", kind="service"),
    )
    logins = await list_logins(_ADMIN)
    assert [m.id for m in logins.machines] == ["agent:a", "sub-x", "svc-1"]
    assert [p.id for p in logins.people] == ["u-olga"]
    assert logins.more_machines is False
    for login in ("agent:gone", "agent:b", "sub-y", "svc-2", "runner-1"):
        with pytest.raises(ExplainInputError, match="no such login in this tenant"):
            await login_operator(_ADMIN, login=login)


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"enabled": False}, "turned off"),
        ({"several_groups": True}, "more than one role entry"),
        ({"own_values": True}, "cannot tell its role"),
        ({"service_login": True}, "no such login"),
    ],
)
async def test_a_person_whose_role_is_not_sure_is_refused(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], text: str
) -> None:
    _people(monkeypatch, dataclasses.replace(_PERSON, **change), group=RoleGroup.ADMINS)
    with pytest.raises(ExplainInputError, match=text):
        await login_operator(_ADMIN, login="u-olga")


async def test_a_reader_and_an_addon_without_access_have_no_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _people(monkeypatch, _PERSON, group=RoleGroup.READERS)
    await _add(_addon("x", access=False))
    for login in ("u-olga", "sub-x"):
        with pytest.raises(ExplainInputError, match="read_only"):
            await login_operator(_ADMIN, login=login)


async def test_a_blocked_login_is_refused_only_in_the_tenant_of_the_block() -> None:
    def _block(tenant_id: uuid.UUID) -> PrincipalBlock:
        return PrincipalBlock(
            sub="u-olga",
            scope=str(tenant_id),
            tenant_id=tenant_id,
            reason="made-up reason",
            blocked_by_sub="admin-b",
        )

    await _add(_block(OTHER))
    assert (await login_operator(_ADMIN, login="u-olga")).sub == "u-olga"
    await _add(_block(TENANT))
    with pytest.raises(ExplainInputError, match="blocked") as refused:
        await login_operator(_ADMIN, login="u-olga")
    assert "made-up reason" not in str(refused.value)


async def test_a_block_of_the_agents_own_token_id_counts() -> None:
    await _add(_agent("a"), _agent("b"))
    login = await login_operator(_ADMIN, login="agent:a")
    assert (login.sub, login.client_id) == ("sa-a", "agent:a")
    for blocked in ("sa-a", "agent:b"):
        await _add(
            PrincipalBlock(
                sub=blocked,
                scope=str(TENANT),
                tenant_id=TENANT,
                reason="made-up reason",
                blocked_by_sub="admin-b",
            )
        )
    for name in ("agent:a", "agent:b"):
        with pytest.raises(ExplainInputError, match="blocked"):
            await login_operator(_ADMIN, login=name)


@pytest.mark.parametrize(
    "error", [KeycloakAdminError("HTTP 403"), TimeoutError(), ValueError("not JSON")]
)
async def test_an_agent_whose_token_id_cannot_be_read_gets_no_answer(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The client id in place of the real id could miss a denial, so the question is refused."""
    await _add(_agent("a"))
    monkeypatch.setattr(_Realm, "from_settings", lambda: _Realm(error))
    with pytest.raises(ExplainInputError, match="cannot read the login id of this agent"):
        await login_operator(_ADMIN, login="agent:a")
    # The list needs no such read.
    assert [m.id for m in (await list_logins(_ADMIN)).machines] == ["agent:a"]


@pytest.mark.parametrize("raw_id", [None, 123, True, {}, ["sa-a"], "", "  "])
async def test_an_agent_whose_token_id_is_no_text_gets_no_answer(
    monkeypatch: pytest.MonkeyPatch, raw_id: object
) -> None:
    """The real Keycloak client: a broken id is never asked about as ``"None"`` or ``"123"``."""
    await _add(_agent("a"))
    monkeypatch.setattr(_Realm, "from_settings", kc._client)
    with respx.mock as realm:
        kc._mock_token(realm)
        account = realm.get(f"{kc._ADMIN_URL}/clients/a/service-account-user")
        account.respond(200, json={"id": raw_id})
        with pytest.raises(ExplainInputError, match="cannot read the login id of this agent"):
            await login_operator(_ADMIN, login="agent:a")
        account.respond(200, json={"id": "sa-a"})
        assert (await login_operator(_ADMIN, login="agent:a")).sub == "sa-a"


async def test_a_long_list_is_cut_and_says_so_and_a_cut_login_can_be_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(explain_logins, "_MOST_LISTED", 2)
    await _add(*(_agent(name) for name in "abc"), _addon("x", access=True))
    logins = await list_logins(_ADMIN)
    assert [m.id for m in logins.machines] == ["agent:a", "agent:b", "sub-x"]
    assert logins.more_machines is True
    assert (await login_operator(_ADMIN, login="agent:c")).client_id == "agent:c"


async def test_one_question_reads_the_machines_and_the_people_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _people(monkeypatch, _PERSON, group=RoleGroup.OPERATORS)
    machines = AsyncMock(wraps=explain_logins._machines)
    monkeypatch.setattr(explain_logins, "_machines", machines)
    await login_operator(_ADMIN, login="u-olga")
    assert (machines.await_count, reader.await_count) == (1, 1)


async def test_a_service_login_needs_groups_and_a_known_role_takes_none() -> None:
    await _add(MachineLogin(tenant_id=TENANT, sub="svc-1", kind="service"))
    with pytest.raises(ExplainInputError, match="Name its login groups too"):
        await login_operator(_ADMIN, login="svc-1")
    with pytest.raises(ExplainInputError, match="Leave the login groups empty"):
        await login_operator(_ADMIN, login="u-olga", groups=["Admins"])


async def test_only_a_platform_admin_reads_the_platform_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _people(monkeypatch, _PERSON, group=RoleGroup.OPERATORS)
    await list_logins(_ADMIN)
    await list_logins(h.person("admin-p"))
    assert [c.kwargs["show_platform_admins"] for c in reader.await_args_list] == [False, True]
    reader.return_value = dataclasses.replace(
        reader.return_value, platform_admins=(GroupPeople("/p", (_PERSON,)),)
    )
    login = await login_operator(h.person("admin-p"), login="u-olga")
    assert (login.platform_admin, login.tenant_role) == (True, TenantRole.OPERATOR)


async def test_a_service_login_in_the_platform_group_gets_no_platform_admin_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform admin fact counts for a person only, also when Keycloak lists a machine."""
    reader = _people(monkeypatch, _PERSON, group=RoleGroup.OPERATORS)
    machine = dataclasses.replace(_PERSON, id="svc-1", service_login=True)
    reader.return_value = dataclasses.replace(
        reader.return_value, platform_admins=(GroupPeople("/p", (machine,)),)
    )
    platform_admin = h.person("admin-p")
    assert [p.id for p in (await list_logins(platform_admin)).people] == ["u-olga"]
    await _add(MachineLogin(tenant_id=TENANT, sub="svc-1", kind="service"))
    login = await login_operator(platform_admin, login="svc-1", groups=["Admins"])
    assert (login.platform_admin, login.principal_kind) == (False, PrincipalKind.SERVICE)
