# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The real logins of a tenant that the explain form can ask for.

A made-up login (:func:`~meho_backplane.policy.explain_asker.what_if_operator`)
has no grants. A real one has: a standing grant, a run approval, a read scope
or an agent grant can change the answer. So :func:`login_operator` builds the
login with the id and the kind its token has, and the policy gate finds what
MEHO stored for it. MEHO never signs in as the login: it has no token.

Every login comes from the caller's own tenant:

* **people** of the tenant's role groups, read from the sign-in realm
  (:func:`~meho_backplane.auth.tenant_people.read_tenant_people`). Only a
  Platform Admin sees the platform admins;
* **agents** that MEHO registered and nobody revoked. An agent acts with the
  ``operator`` role. Its token has the id of a service account, which MEHO
  reads from Keycloak when somebody asks for the agent;
* **paired add-ons**, with the role of their operations access;
* **service logins** that MEHO has seen. MEHO does not store their role, so
  the question must name the login groups too.

A login whose role MEHO cannot tell is refused with the reason: a guessed
role could give an answer that the real call does not get. An agent or a
service login that MEHO does not know is not in the list.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import structlog
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.keycloak_admin import KeycloakAdminClient
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole, group_grant
from meho_backplane.auth.principal_block import is_principal_blocked
from meho_backplane.auth.tenant_people import (
    PeopleNotReadError,
    Person,
    TenantPeople,
    read_tenant_people,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AddonPairing, AgentPrincipal, MachineLogin
from meho_backplane.policy.explain_asker import ExplainInputError, what_if_operator

__all__ = ["KnownLogin", "TenantLogins", "list_logins", "login_operator"]

_log = structlog.get_logger(__name__)

#: At most this many agents, add-ons and service logins are listed, of each kind.
_MOST_LISTED: Final[int] = 500

#: The read of one agent's service account gives up after this many seconds.
_READ_TIMEOUT_S: Final[float] = 10.0

_NOT_FOUND: Final[str] = "MEHO knows no such login in this tenant. Choose one from the list."
_BLOCKED: Final[str] = "This login is blocked, so MEHO refuses each of its calls."
_READER: Final[str] = (
    "This login has the read_only role. A read_only login cannot call operations, so there "
    "is no call to explain."
)
_NEEDS_GROUPS: Final[str] = (
    "MEHO does not store the role of this service login. Name its login groups too, and "
    "choose the login again."
)
_ROLE_KNOWN: Final[str] = "MEHO knows the role of this login. Leave the login groups empty."
_PEOPLE_NOT_READ: Final[str] = (
    "MEHO cannot read the people of this tenant from Keycloak now, so it cannot ask for a person."
)
_AGENT_NOT_READ: Final[str] = (
    "MEHO cannot read the login id of this agent from Keycloak now, so it cannot tell which "
    "grants and blocks count for it."
)


@dataclass(frozen=True)
class KnownLogin:
    """One login of the tenant. *role* is ``None`` when MEHO does not know it.

    *id* is the ``sub`` of the login's token, but for an agent the client
    id: :func:`_token_sub` reads its ``sub`` with *keycloak_internal_id*.
    *refusal* says why the login cannot be asked for, else it is empty.
    """

    id: str
    label: str
    kind: PrincipalKind
    role: TenantRole | None
    client_id: str | None = None
    keycloak_internal_id: str = ""
    platform_admin: bool = False
    approver: bool = False
    self_approver: bool = False
    refusal: str = ""


@dataclass(frozen=True)
class TenantLogins:
    """The logins of one tenant.

    *people_not_read* says why the people are missing, else it is empty.
    *more_machines* is true when *machines* does not hold all of them.
    """

    machines: list[KnownLogin]
    people: list[KnownLogin] = field(default_factory=list)
    people_not_read: str = ""
    more_machines: bool = False


async def _rows(session: AsyncSession, stmt: Select[Any]) -> tuple[list[Any], bool]:
    """At most :data:`_MOST_LISTED` rows of *stmt*, and whether there are more."""
    rows = list(await session.scalars(stmt.limit(_MOST_LISTED + 1)))
    return rows[:_MOST_LISTED], len(rows) > _MOST_LISTED


async def _machines(caller: Operator, login: str | None = None) -> tuple[list[KnownLogin], bool]:
    """The agents, the paired add-ons and the service logins of the caller's tenant.

    With *login*, only the one with that id. The second answer is true when
    there are more of one kind than :data:`_MOST_LISTED`.
    """
    tenant_id = caller.tenant_id
    agents = select(AgentPrincipal).where(
        AgentPrincipal.tenant_id == tenant_id, AgentPrincipal.revoked.is_(False)
    )
    paired = (AddonPairing.tenant_id == tenant_id, AddonPairing.service_account_sub.is_not(None))
    addons = select(AddonPairing).where(*paired)
    seen = select(MachineLogin.sub).where(
        MachineLogin.tenant_id == tenant_id,
        MachineLogin.kind == PrincipalKind.SERVICE.value,
        # A paired add-on is in the list already, with its role.
        MachineLogin.sub.not_in(select(AddonPairing.service_account_sub).where(*paired)),
    )
    if login is not None:
        agents = agents.where(AgentPrincipal.keycloak_client_id == login)
        addons = addons.where(AddonPairing.service_account_sub == login)
        seen = seen.where(MachineLogin.sub == login)
    async with get_sessionmaker()() as session:
        agent_rows, more_agents = await _rows(session, agents.order_by(AgentPrincipal.name))
        addon_rows, more_addons = await _rows(session, addons.order_by(AddonPairing.name))
        subs, more_subs = await _rows(session, seen.order_by(MachineLogin.sub))
    found = [
        KnownLogin(
            id=agent.keycloak_client_id,
            label=agent.name,
            kind=PrincipalKind.AGENT,
            role=TenantRole.OPERATOR,
            client_id=agent.keycloak_client_id,
            keycloak_internal_id=agent.keycloak_internal_id,
        )
        for agent in agent_rows
    ]
    found += [
        KnownLogin(
            id=str(addon.service_account_sub),
            label=addon.name,
            kind=PrincipalKind.SERVICE,
            role=TenantRole.OPERATOR if addon.operations_access else TenantRole.READ_ONLY,
            client_id=addon.keycloak_client_id,
        )
        for addon in addon_rows
    ]
    found += [KnownLogin(id=sub, label=sub, kind=PrincipalKind.SERVICE, role=None) for sub in subs]
    return found, more_agents or more_addons or more_subs


async def _token_sub(known: KnownLogin) -> str:
    """The ``sub`` in the token of *known*, so grants and blocks of that id count.

    MEHO stores only the client of an agent. Its token has the id of the
    client's service account, which Keycloak knows. When it cannot be read,
    the question is refused: the client id in its place could miss a denial.
    """
    if known.kind is not PrincipalKind.AGENT:
        return known.id
    try:
        async with asyncio.timeout(_READ_TIMEOUT_S), KeycloakAdminClient.from_settings() as kc:
            return await kc.get_service_account_user_id(known.keycloak_internal_id)
    except Exception as exc:
        _log.warning("explain_agent_login_not_read", error_class=type(exc).__name__)
        raise ExplainInputError(_AGENT_NOT_READ) from exc


def _person_refusal(person: Person) -> str:
    """Why MEHO cannot tell what the real login of *person* gets, or ``""``."""
    if not person.enabled:
        return "This login is turned off in Keycloak, so it cannot sign in."
    if person.several_groups:
        return "This login has more than one role entry for this tenant, so it cannot sign in."
    if person.own_values:
        return (
            "This login has a role value of its own in Keycloak, which can win over its group. "
            "MEHO cannot tell its role."
        )
    return ""


def _people(found: TenantPeople) -> list[KnownLogin]:
    """The people of *found*, by username; a platform admin counts as one in every group."""
    platform = {person.id: person for group in found.platform_admins for person in group.people}
    logins = {
        person.id: KnownLogin(
            id=person.id,
            label=person.username,
            kind=PrincipalKind.USER,
            role=TenantRole.TENANT_ADMIN,
            platform_admin=True,
            refusal=_person_refusal(person),
        )
        for person in platform.values()
        if not person.service_login
    }
    for kind, groups in found.by_role.items():
        grant = group_grant(kind)
        for person in (person for group in groups for person in group.people):
            if person.service_login:
                continue
            logins[person.id] = KnownLogin(
                id=person.id,
                label=person.username,
                kind=PrincipalKind.USER,
                role=grant.role,
                platform_admin=person.id in platform,
                approver=grant.approver,
                self_approver=grant.self_approval,
                refusal=_person_refusal(person),
            )
    return sorted(logins.values(), key=lambda login: login.label.casefold())


async def _tenant_people(caller: Operator) -> list[KnownLogin]:
    """The people of the caller's tenant; raises ``PeopleNotReadError``."""
    return _people(
        await read_tenant_people(caller.tenant_id, show_platform_admins=caller.platform_admin)
    )


async def list_logins(caller: Operator) -> TenantLogins:
    """The logins of the caller's tenant. When the people cannot be read, the answer says so."""
    machines, more = await _machines(caller)
    try:
        people = await _tenant_people(caller)
    except PeopleNotReadError:
        return TenantLogins(machines, more_machines=more, people_not_read=_PEOPLE_NOT_READ)
    return TenantLogins(machines, people, more_machines=more)


async def _find(caller: Operator, login: str) -> KnownLogin:
    """The login of the caller's tenant with the id *login*, read now."""
    machines, _ = await _machines(caller, login)
    if machines:
        return machines[0]
    try:
        people = await _tenant_people(caller)
    except PeopleNotReadError as exc:
        raise ExplainInputError(_PEOPLE_NOT_READ) from exc
    for person in people:
        if person.id == login:
            return person
    raise ExplainInputError(_NOT_FOUND)


async def login_operator(
    caller: Operator,
    *,
    login: str,
    groups: Sequence[str] = (),
    via: Literal["web", "token"] | None = None,
) -> Operator:
    """The login *login* of the caller's tenant, as its own call would have it.

    *groups* gives the role of a service login whose role MEHO does not
    know. *via* counts only for a person: the web console, or a tool with
    the person's token (the default).

    Raises :class:`~meho_backplane.policy.explain_asker.ExplainInputError`
    for a login of another tenant, a blocked login, a login with the
    ``read_only`` role and a login whose role MEHO cannot tell.
    """
    known = await _find(caller, login)
    if known.refusal:
        raise ExplainInputError(known.refusal)
    sub = await _token_sub(known)
    if await is_principal_blocked(sub, caller.tenant_id, agent_name=known.client_id, max_age=0.0):
        raise ExplainInputError(_BLOCKED)
    if known.role is None:
        if not groups:
            raise ExplainInputError(_NEEDS_GROUPS)
        made_up = what_if_operator(caller, groups=groups, principal="service", via=None)
        return made_up.model_copy(update={"sub": sub, "client_id": known.client_id})
    if groups:
        raise ExplainInputError(_ROLE_KNOWN)
    if known.role is TenantRole.READ_ONLY and not known.platform_admin:
        raise ExplainInputError(_READER)
    person = known.kind is PrincipalKind.USER
    in_console = person and via == "web"
    return Operator(
        sub=sub,
        tenant_id=caller.tenant_id,
        tenant_role=known.role,
        principal_kind=known.kind,
        client_id=known.client_id,
        platform_admin=known.platform_admin,
        approver=known.approver,
        self_approver=known.self_approver,
        web_session=in_console,
        raw_jwt="",
        in_code_kind="person" if in_console else ("personal_agent" if person else "service_agent"),
    )
