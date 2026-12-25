# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who is in which role group of one tenant, for the console page of the same name.

MEHO stores no list of people. :func:`read_tenant_people` reads the groups
and their members from MEHO's own sign-in realm, with the same readers as
the count of the admins (:mod:`meho_backplane.auth.tenant_admins`).

:func:`role_of_group` says what one group gives in one tenant. It uses the
functions of the sign-in (:mod:`meho_backplane.auth.jwt`), so a group that
sign-in does not take, such as ``MEHO-SA-Operators``, shows as a group with
no access and never as an Operator.

The answer is the group a person is in. A value on the person's own login
can win over the group, and a person with two role entries for the tenant
cannot sign in, also when both give the same role: the page marks both
(:class:`Person`). The entries are joined as Keycloak joins them for the
token: those of the login, of its groups and of their parent groups, each
text once. So two groups with the same text are one entry.

Platform admins act in every tenant, and one can also be in a role group of
the tenant. The caller says whether the viewer may see who they are
(``show_platform_admins``). If not, they are in no part of the answer.

A read that fails, is too slow, is refused or has an odd answer raises
:class:`PeopleNotReadError`. It never gives a part of the list.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from typing import Any, Final, Literal

import structlog

from meho_backplane.auth.current_tenant import entries_of_doubled_tenants
from meho_backplane.auth.jwt import (
    bad_entries_of_listed_tenants,
    parse_tenant_entry,
    retired_role_groups,
)
from meho_backplane.auth.keycloak_admin import (
    KeycloakAdminClient,
    KeycloakAdminNotConfiguredError,
)
from meho_backplane.auth.operator import RoleGroup, group_grant
from meho_backplane.auth.tenant_admins import (
    CannotReadError,
    RealmGroup,
    gives_platform_admin,
    is_service_account,
    read_attributes,
    read_groups,
    read_members,
)
from meho_backplane.settings import Settings, get_settings

__all__ = [
    "NO_ACCESS",
    "GroupPeople",
    "PeopleNotReadError",
    "Person",
    "TenantPeople",
    "read_tenant_people",
    "role_of_group",
]

#: The whole read gives up after this many seconds.
_READ_TIMEOUT_S: Final[float] = 15.0

#: The group names the tenant, but gives its members no role in it.
NO_ACCESS: Final = "no_access"

#: The attributes that can give a role. A person's own value can win over the group's.
_ROLE_ATTRIBUTES: Final = ("meho_tenant", "tenant_id", "tenant_role", "platform_admin")


class PeopleNotReadError(Exception):
    """MEHO has no list of the people.

    * ``read_failed``: a read failed or its answer was odd.
    * ``not_set_up``: there is no Keycloak admin client.
    * ``platform_admins_not_known``: a realm role gives platform admin rights
      too. The group reader does not see who has it, so MEHO cannot leave
      the platform admins out for a viewer who may not see them.
    """

    def __init__(
        self,
        reason: Literal["read_failed", "not_set_up", "platform_admins_not_known"] = "read_failed",
    ) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Person:
    """One member of a group.

    * ``several_groups``: has more than one role entry for the tenant, also
      with the same role, or is also in a group of the tenant that gives
      another role or no access. Sign-in refuses this login.
    * ``own_values``: the login has a role value of its own, which can win
      over the value of the group.
    """

    id: str
    username: str
    name: str
    enabled: bool
    service_login: bool
    several_groups: bool
    own_values: bool


@dataclass(frozen=True)
class GroupPeople:
    """One group and its direct members, by username."""

    path: str
    people: tuple[Person, ...]


@dataclass(frozen=True)
class TenantPeople:
    """The groups of one tenant by role, those with no access, and the platform admins.

    ``platform_admins`` is empty when the caller asked to leave them out.
    """

    by_role: Mapping[RoleGroup, tuple[GroupPeople, ...]]
    no_access: tuple[GroupPeople, ...]
    platform_admins: tuple[GroupPeople, ...]


def _texts(attributes: Mapping[str, Any], key: str) -> list[str]:
    raw = attributes.get(key)
    return [v for v in raw if isinstance(v, str)] if isinstance(raw, list) else []


def _flat_role(group: RealmGroup, tenant_id: uuid.UUID) -> RoleGroup | Literal["no_access"] | None:
    """The role from ``tenant_id`` and ``tenant_role``: a realm without ``meho_tenant``."""
    tenants: set[uuid.UUID | None] = set()
    for value in _texts(group.attributes, "tenant_id"):
        try:
            tenants.add(uuid.UUID(value))
        except ValueError:
            tenants.add(None)
    if tenant_id not in tenants:
        return None
    roles = set(_texts(group.attributes, "tenant_role"))
    retired = retired_role_groups([group.path], group.tenant_entries)
    if retired or len(tenants) > 1 or len(roles) != 1:
        return NO_ACCESS
    return next((kind for kind in RoleGroup if group_grant(kind).role in roles), NO_ACCESS)


def _refused_entries(raw: Set[str], tenant_id: uuid.UUID) -> bool:
    """Whether sign-in refuses a login with the ``meho_tenant`` values *raw* for this tenant.

    That is two good entries of the tenant, or a good one and one that MEHO
    cannot read.
    """
    entries = [e for e in map(parse_tenant_entry, raw) if e and e.tenant_id == tenant_id]
    return bool(entries) and bool(
        entries_of_doubled_tenants(entries) or bad_entries_of_listed_tenants(raw, {tenant_id})
    )


def role_of_group(
    group: RealmGroup, tenant_id: uuid.UUID
) -> RoleGroup | Literal["no_access"] | None:
    """The role *group* gives in the tenant; ``None`` when it does not name the tenant."""
    raw = group.tenant_entries
    if _refused_entries(raw, tenant_id):
        return NO_ACCESS
    entries = [entry for entry in map(parse_tenant_entry, raw) if entry is not None]
    for entry in entries:
        if entry.tenant_id == tenant_id:
            return entry.group
    # Sign-in reads the flat values only when no entry of the list is good.
    role = None if entries else _flat_role(group, tenant_id)
    if role is None and bad_entries_of_listed_tenants(raw, {tenant_id}):
        return NO_ACCESS
    return role


def _person(user: Mapping[str, Any], *, several_groups: bool) -> Person:
    username = user.get("username")
    if not isinstance(username, str) or not username:
        raise CannotReadError("a group member has no username")
    names = (user.get("firstName"), user.get("lastName"))
    own = read_attributes(user, "group member")
    return Person(
        id=_user_id(user),
        username=username,
        name=" ".join(n.strip() for n in names if isinstance(n, str) and n.strip()),
        enabled=user.get("enabled") is not False,
        service_login=is_service_account(user),
        several_groups=several_groups,
        own_values=any(own.get(key) for key in _ROLE_ATTRIBUTES),
    )


def _user_id(user: Mapping[str, Any]) -> str:
    user_id = user.get("id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise CannotReadError("a group member has no id")
    return user_id


def _with_people(
    groups: Iterable[tuple[RealmGroup, list[dict[str, Any]]]], several: frozenset[str]
) -> tuple[GroupPeople, ...]:
    return tuple(
        GroupPeople(
            group.path,
            tuple(
                sorted(
                    (_person(u, several_groups=_user_id(u) in several) for u in members),
                    key=lambda person: person.username.casefold(),
                )
            ),
        )
        for group, members in sorted(groups, key=lambda item: item[0].path.casefold())
    )


async def _people(
    kc: KeycloakAdminClient, tenant_id: uuid.UUID, *, show_platform_admins: bool
) -> TenantPeople:
    by_role: dict[str, list[tuple[RealmGroup, list[dict[str, Any]]]]] = defaultdict(list)
    platform: list[tuple[RealmGroup, list[dict[str, Any]]]] = []
    platform_ids: set[str] = set()
    roles_of: dict[str, set[str]] = defaultdict(set)
    entries_of: dict[str, set[str]] = defaultdict(set)
    for group in await read_groups(kc):
        role = role_of_group(group, tenant_id)
        is_platform = gives_platform_admin(group.attributes)
        if role is None and not is_platform:
            continue
        members = await read_members(kc, group)
        # A value on the person's own login gives these rights too.
        platform_ids.update(
            _user_id(user)
            for user in members
            if is_platform or gives_platform_admin(read_attributes(user, "group member"))
        )
        if is_platform:
            platform.append((group, members))
        if role is not None:
            by_role[role].append((group, members))
            for user in members:
                roles_of[_user_id(user)].add(role)
                # Sign-in does not read the tenant list of a machine login.
                if not is_service_account(user):
                    own = read_attributes(user, "group member").get("meho_tenant", [])
                    entries_of[_user_id(user)].update(group.tenant_entries, own)
    if not show_platform_admins:
        platform = []
        for groups in by_role.values():
            groups[:] = [
                (group, [user for user in members if _user_id(user) not in platform_ids])
                for group, members in groups
            ]
    several = frozenset(
        user_id
        for user_id, roles in roles_of.items()
        if len(roles) > 1 or _refused_entries(entries_of[user_id], tenant_id)
    )
    return TenantPeople(
        by_role={kind: _with_people(by_role[kind], several) for kind in RoleGroup},
        no_access=_with_people(by_role[NO_ACCESS], several),
        platform_admins=_with_people(platform, several),
    )


async def read_tenant_people(
    tenant_id: uuid.UUID, *, show_platform_admins: bool, settings: Settings | None = None
) -> TenantPeople:
    """Read the role groups of the tenant and the platform admins, with every member.

    With *show_platform_admins* false, no platform admin is in the answer,
    also not as a member of a role group of the tenant.

    Raises :class:`PeopleNotReadError` when MEHO cannot read all of them.
    """
    settings = settings or get_settings()
    if settings.jwt_platform_admin_role_name and not show_platform_admins:
        raise PeopleNotReadError("platform_admins_not_known")
    try:
        kc = KeycloakAdminClient.from_settings(settings)
    except KeycloakAdminNotConfiguredError as exc:
        raise PeopleNotReadError("not_set_up") from exc
    try:
        async with asyncio.timeout(_READ_TIMEOUT_S), kc:
            return await _people(kc, tenant_id, show_platform_admins=show_platform_admins)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, CannotReadError) else None
        structlog.get_logger(__name__).warning(
            "tenant_people_not_read", error_class=type(exc).__name__, reason=reason
        )
        raise PeopleNotReadError from exc
