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
  ``operator`` role;
* **paired add-ons**, with the role of their operations access;
* **service logins** that MEHO has seen. MEHO does not store their role, so
  the question must name the login groups too.

A login whose role MEHO cannot tell is refused with the reason: a guessed
role could give an answer that the real call does not get. An agent or a
service login that MEHO does not know is not in the list.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from sqlalchemy import select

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


@dataclass(frozen=True)
class KnownLogin:
    """One login of the tenant. *role* is ``None`` when MEHO does not know it.

    *refusal* says why the login cannot be asked for, else it is empty.
    """

    sub: str
    label: str
    kind: PrincipalKind
    role: TenantRole | None
    client_id: str | None = None
    platform_admin: bool = False
    approver: bool = False
    self_approver: bool = False
    refusal: str = ""


@dataclass(frozen=True)
class TenantLogins:
    """The logins of one tenant. *people_not_read* says why the people are missing, else empty."""

    machines: list[KnownLogin]
    people: list[KnownLogin] = field(default_factory=list)
    people_not_read: str = ""


async def _machines(caller: Operator) -> list[KnownLogin]:
    """The agents, the paired add-ons and the service logins of the caller's tenant."""
    tenant_id = caller.tenant_id
    async with get_sessionmaker()() as session:
        agents = await session.scalars(
            select(AgentPrincipal)
            .where(AgentPrincipal.tenant_id == tenant_id, AgentPrincipal.revoked.is_(False))
            .order_by(AgentPrincipal.name)
        )
        found = [
            KnownLogin(
                # An agent grant names the client id.
                sub=agent.keycloak_client_id,
                label=agent.name,
                kind=PrincipalKind.AGENT,
                role=TenantRole.OPERATOR,
                client_id=agent.keycloak_client_id,
            )
            for agent in agents
        ]
        addons = await session.scalars(
            select(AddonPairing)
            .where(
                AddonPairing.tenant_id == tenant_id, AddonPairing.service_account_sub.is_not(None)
            )
            .order_by(AddonPairing.name)
        )
        found += [
            KnownLogin(
                sub=str(addon.service_account_sub),
                label=addon.name,
                kind=PrincipalKind.SERVICE,
                role=TenantRole.OPERATOR if addon.operations_access else TenantRole.READ_ONLY,
                client_id=addon.keycloak_client_id,
            )
            for addon in addons
        ]
        known = {login.sub for login in found}
        seen = await session.scalars(
            select(MachineLogin.sub)
            .where(
                MachineLogin.tenant_id == tenant_id,
                MachineLogin.kind == PrincipalKind.SERVICE.value,
            )
            .order_by(MachineLogin.sub)
        )
        found += [
            KnownLogin(sub=sub, label=sub, kind=PrincipalKind.SERVICE, role=None)
            for sub in seen
            if sub not in known
        ]
    return found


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
            sub=person.id,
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
                sub=person.id,
                label=person.username,
                kind=PrincipalKind.USER,
                role=grant.role,
                platform_admin=person.id in platform,
                approver=grant.approver,
                self_approver=grant.self_approval,
                refusal=_person_refusal(person),
            )
    return sorted(logins.values(), key=lambda login: login.label.casefold())


async def list_logins(caller: Operator) -> TenantLogins:
    """The logins of the caller's tenant. When the people cannot be read, the answer says so."""
    machines = await _machines(caller)
    try:
        found = await read_tenant_people(
            caller.tenant_id, show_platform_admins=caller.platform_admin
        )
    except PeopleNotReadError:
        return TenantLogins(machines, people_not_read=_PEOPLE_NOT_READ)
    return TenantLogins(machines, _people(found))


async def _find(caller: Operator, login: str) -> KnownLogin:
    """The login of the caller's tenant with the id *login*, read now."""
    for machine in await _machines(caller):
        if machine.sub == login:
            return machine
    logins = await list_logins(caller)
    if logins.people_not_read:
        raise ExplainInputError(logins.people_not_read)
    for person in logins.people:
        if person.sub == login:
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
    if await is_principal_blocked(
        known.sub, caller.tenant_id, agent_name=known.client_id, max_age=0.0
    ):
        raise ExplainInputError(_BLOCKED)
    if known.role is None:
        if not groups:
            raise ExplainInputError(_NEEDS_GROUPS)
        made_up = what_if_operator(caller, groups=groups, principal="service", via=None)
        return made_up.model_copy(update={"sub": known.sub, "client_id": known.client_id})
    if groups:
        raise ExplainInputError(_ROLE_KNOWN)
    if known.role is TenantRole.READ_ONLY and not known.platform_admin:
        raise ExplainInputError(_READER)
    person = known.kind is PrincipalKind.USER
    in_console = person and via == "web"
    return Operator(
        sub=known.sub,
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
