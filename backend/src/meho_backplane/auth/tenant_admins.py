# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Count the admins of one tenant, for the note on a change of rights.

A change of rights waits for a platform admin when it is in MEHO's own
login realm, in ``master`` or in the target's admin realm, or when MEHO could
not make sure that it is not (the approval card's ``login_realm`` fact is
true).
A platform admin who asked may approve it themselves, whatever way they
asked (:func:`~meho_backplane.operations.grant_approval.check_grant_approval`).
So one platform admin is enough. Only a change that sets the password of the
asker's own login needs a platform admin other than the person who asked. In
every other realm, the person who asked approves the change in the web
console, so it needs no other admin.

In MEHO's own login realm, in ``master`` and in the target's admin realm,
only a platform admin approves a change of rights. So the note counts the
platform admins on their own (:func:`platform_admin_ids`), next to all admins
(:func:`tenant_admin_ids`).

MEHO stores no list of people. :func:`tenant_admin_ids` reads them from
MEHO's own sign-in realm with the backplane's Keycloak admin client
(:class:`~meho_backplane.auth.keycloak_admin.KeycloakAdminClient`): the
enabled members of each group that gives the ``tenant_admin`` role in the
tenant, plus the members of each group that gives ``platform_admin``.
A member of a group that gives ``platform_admin`` counts as a platform
admin, unless their own ``platform_admin`` value is not ``true``. A person
who has the rights only from their own value is not counted, in line with
the guard for the last platform admin, which also counts only the people
who have the rights from a group.
Service accounts (logins of a client) are not counted: only a person may
approve a change of rights. A
group without these attributes takes them from its parent group, as
Keycloak does when it fills the login token. The groups and the members are
read page by page.

The answer is ``None`` ("not known") when MEHO cannot count:

* the admin client is not set up;
* a read fails, times out, is refused, or has an odd answer (also a group
  with no id);
* platform admins come from a realm role (``JWT_PLATFORM_ADMIN_ROLE_NAME``),
  which the group read cannot see;
* the realm has no admin group for the tenant, or the groups have no enabled
  member (for example the people come from a company login MEHO cannot read).

"Not known" never gives a warning. Only a count MEHO is sure of does:

* :func:`only_admin_note` at request time. The caller
  (:func:`~meho_backplane.operations.approval_queue.rights_change_note`)
  asks for it for every waiting change of rights. A sure count of zero
  gives the "no admin" note for each of them. The note that no platform
  admin can approve shows only for a change in MEHO's own login realm, in
  ``master`` or in the target's admin realm, or where MEHO could not make
  sure that it is not;
* the doctor line "second admin" of ``meho doctor``. It reads
  :func:`platform_admin_count` from ``GET /api/v1/tenants/platform-admins``,
  a route only an admin or a platform admin may call. It warns at zero
  platform admins. At one it only says that a second platform admin is good
  practice, in case the first one loses access.

``/api/v1/health`` reports :func:`admin_count` in
``approvals.rights_change_admins`` (tenant admins and platform admins
together). An answer is kept for :data:`_KEEP_S` seconds per tenant (a
failed read for :data:`_KEEP_FAILED_S` seconds), so the health answer, which
is called often, does not read Keycloak on every call.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import structlog

from meho_backplane.auth.claim_names import SERVICE_ACCOUNT_USERNAME_PREFIX
from meho_backplane.auth.keycloak_admin import (
    KeycloakAdminClient,
    KeycloakAdminNotConfiguredError,
    encode_path_segment,
)
from meho_backplane.auth.operator import RoleGroup, TenantRole
from meho_backplane.settings import Settings, get_settings

__all__ = [
    "LOGIN_REALM_APPROVER",
    "LOGIN_REALM_APPROVER_BASE",
    "NO_ADMIN",
    "NO_PLATFORM_ADMIN",
    "ONLY_ONE_ADMIN",
    "RIGHTS_CHANGE_GUIDE_URL",
    "CannotReadError",
    "RealmGroup",
    "admin_count",
    "gives_platform_admin",
    "is_service_account",
    "only_admin_note",
    "platform_admin_count",
    "platform_admin_ids",
    "read_attributes",
    "read_groups",
    "read_list",
    "read_members",
    "tenant_admin_ids",
]

#: The first part of the note, for a change that the person who asked can
#: never approve (it sets the password of the asker's own login).
LOGIN_REALM_APPROVER_BASE: Final[str] = (
    "A platform admin must approve this change. "
    "It is in MEHO's own login realm, in `master` or in the target's admin realm, "
    "or MEHO could not make sure that it is not."
)

#: Who approves a waiting change of rights in MEHO's own login realm, in
#: ``master`` or in the target's admin realm, or where MEHO could not make
#: sure that it is not: the first part of the note. An answer about an approved request
#: leaves it out.
LOGIN_REALM_APPROVER: Final[str] = (
    f"{LOGIN_REALM_APPROVER_BASE} A platform admin who asked for it may approve it themselves."
)

#: The sentence a person reads when MEHO found no other platform admin in the tenant.
ONLY_ONE_ADMIN: Final[str] = "MEHO found no other platform admin in this tenant."

#: The sentence a person reads when MEHO found no platform admin in the tenant.
NO_PLATFORM_ADMIN: Final[str] = "MEHO found no platform admin in this tenant."

#: The sentence a person reads when the tenant has no admin who could approve at all.
NO_ADMIN: Final[str] = "This tenant has no admin."

#: The guide part that explains who approves a change of rights.
RIGHTS_CHANGE_GUIDE_URL: Final[str] = (
    "https://evoila.github.io/meho/latest/guides/approvals-and-break-glass/#changes-of-rights"
)

#: The whole read gives up after this many seconds.
_READ_TIMEOUT_S = 5.0

#: A count is kept this many seconds per admin URL and tenant.
_KEEP_S = 60.0

#: "Not known" is kept only this many seconds.
_KEEP_FAILED_S = 5.0

#: Groups or members read per page.
_PAGE_SIZE: Final[int] = 100

#: The most pages read for one list before the count is "not known".
_MAX_PAGES: Final[int] = 20

#: The most groups read in the whole group tree before the count is "not known".
_MAX_GROUPS: Final[int] = 1000


@dataclass(frozen=True)
class _Admins:
    """The admins of one tenant: everyone, and the platform admins among them.

    *every_id_read* is false when a group member had no id, or an id of only
    spaces. The count skips such a member, and the platform admins are then
    not known.
    """

    everyone: frozenset[str]
    platform: frozenset[str]
    every_id_read: bool = True


#: The kept answers: (admin URL, tenant) -> (when read, in monotonic seconds; the admins).
_kept: dict[tuple[str, uuid.UUID], tuple[float, _Admins | None]] = {}


class CannotReadError(Exception):
    """The read could not give a sure answer; the arg says why."""


@dataclass(frozen=True)
class RealmGroup:
    """One group of MEHO's sign-in realm.

    *attributes* are the group's own ones; a missing one comes from the
    nearest parent group, as Keycloak fills the token.

    *tenant_entries* are the ``meho_tenant`` values of the group and of all
    its parent groups. The mapper of that claim joins the values of every
    level (``aggregate.attrs``) and keeps an equal text once.
    """

    id: str
    path: str
    attributes: Mapping[str, Any]
    tenant_entries: frozenset[str]


def _values(attributes: Mapping[str, Any], key: str) -> list[str]:
    raw = attributes.get(key)
    if not isinstance(raw, list):
        return []
    return [v.strip() for v in raw if isinstance(v, str)]


def _same_tenant(value: str, tenant_id: uuid.UUID) -> bool:
    try:
        return uuid.UUID(value) == tenant_id
    except ValueError:
        return False


def gives_platform_admin(attributes: Mapping[str, Any]) -> bool:
    """Whether a group with these (inherited) attributes makes its members platform admins."""
    return any(v.lower() == "true" for v in _values(attributes, "platform_admin"))


def _gives_admin(attributes: Mapping[str, Any], tenant_id: uuid.UUID) -> bool:
    """Whether a group with these (inherited) attributes makes its members admins of the tenant."""
    if gives_platform_admin(attributes):
        return True
    for entry in _values(attributes, "meho_tenant"):
        parts = entry.split(":")
        if len(parts) == 3 and _same_tenant(parts[0], tenant_id) and parts[2] == RoleGroup.ADMINS:
            return True
    return TenantRole.TENANT_ADMIN.value in _values(attributes, "tenant_role") and any(
        _same_tenant(v, tenant_id) for v in _values(attributes, "tenant_id")
    )


def read_attributes(row: Mapping[str, Any], what: str) -> dict[str, list[str]]:
    """The attributes of a group or a login; a missing field is none, an odd shape raises.

    Keycloak answers an object that holds a list of texts for each name. Any
    other shape could hide a role, so it is not skipped.
    """
    raw = row.get("attributes", {})
    if not isinstance(raw, dict) or not all(
        isinstance(values, list) and all(isinstance(v, str) for v in values)
        for values in raw.values()
    ):
        raise CannotReadError(f"the attributes of a {what} have an odd shape")
    return raw


def _inherit(own: Mapping[str, list[str]], parent: Mapping[str, Any]) -> dict[str, Any]:
    """The group's own attributes; a missing or empty one comes from the parent group."""
    return {**parent, **{key: values for key, values in own.items() if values}}


def _group_path(group_id: str, part: str) -> str:
    """The path of one list of a group. An id that is not one path part raises."""
    return f"/groups/{encode_path_segment(group_id, what='group id')}/{part}"


async def read_list(kc: KeycloakAdminClient, path: str, **params: str) -> list[dict[str, Any]]:
    """Every row of a list, page by page; a failed or odd read raises."""
    rows: list[dict[str, Any]] = []
    for _ in range(_MAX_PAGES):
        status, body = await kc.read(
            path, {**params, "first": str(len(rows)), "max": str(_PAGE_SIZE)}
        )
        if status != 200 or not isinstance(body, list):
            raise CannotReadError(f"GET {path} answered HTTP {status}")
        if not all(isinstance(row, dict) for row in body):
            raise CannotReadError(f"GET {path} answered a row that is not an object")
        rows.extend(body)
        if len(body) < _PAGE_SIZE:
            return rows
    raise CannotReadError(f"GET {path} has too many pages")


async def read_groups(kc: KeycloakAdminClient) -> list[RealmGroup]:
    """Every group of the realm, at any level, with the attributes it gives its members."""
    found: list[RealmGroup] = []
    todo: list[tuple[str, dict[str, Any], frozenset[str]]] = [("/groups", {}, frozenset())]
    while todo:
        path, parent_attributes, parent_entries = todo.pop()
        for group in await read_list(kc, path, briefRepresentation="false"):
            if len(found) >= _MAX_GROUPS:
                raise CannotReadError("the realm has too many groups")
            group_id = group.get("id")
            if not isinstance(group_id, str) or not group_id.strip():
                raise CannotReadError("a group has no id")
            own = read_attributes(group, "group")
            attributes = _inherit(own, parent_attributes)
            entries = parent_entries.union(own.get("meho_tenant", []))
            name = group.get("path") or group.get("name")
            found.append(RealmGroup(group_id, str(name or group_id), attributes, entries))
            if group.get("subGroupCount", 1) != 0:
                todo.append((_group_path(group_id, "children"), attributes, entries))
    return found


async def read_members(kc: KeycloakAdminClient, group: RealmGroup) -> list[dict[str, Any]]:
    """Every direct member of *group*, with their own attributes."""
    return await read_list(kc, _group_path(group.id, "members"), briefRepresentation="false")


async def _admin_groups(
    kc: KeycloakAdminClient, tenant_id: uuid.UUID
) -> list[tuple[RealmGroup, bool]]:
    """Every group, at any level, that makes its members admins of the tenant.

    Each row is the group and whether the group gives platform admin rights.
    """
    return [
        (group, gives_platform_admin(group.attributes))
        for group in await read_groups(kc)
        if _gives_admin(group.attributes, tenant_id)
    ]


def is_service_account(user: Mapping[str, Any]) -> bool:
    """Whether *user* is the login of a client (a service account), not a person.

    Only a person may approve a change of rights, so a service account in an
    admin group is not counted. Keycloak names it ``service-account-<client>``;
    the sign-in reads the same prefix.
    """
    username = user.get("username")
    return isinstance(username, str) and username.startswith(SERVICE_ACCOUNT_USERNAME_PREFIX)


def _own_value_gives_platform_admin(user: Mapping[str, Any]) -> bool:
    """Whether the person's own ``platform_admin`` value, if any, keeps the group's rights.

    At sign-in the person's own value wins over the group value. A person with
    no own value takes the group value.
    """
    attributes = user.get("attributes")
    if not isinstance(attributes, Mapping) or "platform_admin" not in attributes:
        return True
    raw = attributes["platform_admin"]
    values = raw if isinstance(raw, list) else [raw]
    return all(isinstance(v, str) and v.casefold() == "true" for v in values)


async def _admins(kc: KeycloakAdminClient, tenant_id: uuid.UUID) -> _Admins:
    ids: set[str] = set()
    platform: set[str] = set()
    every_id_read = True
    for group, gives_platform in await _admin_groups(kc, tenant_id):
        for user in await read_members(kc, group):
            user_id = user.get("id")
            if not isinstance(user_id, str) or not user_id.strip():
                every_id_read = False
                continue
            if user.get("enabled") is not False and not is_service_account(user):
                ids.add(user_id.casefold())
                if gives_platform and _own_value_gives_platform_admin(user):
                    platform.add(user_id.casefold())
    return _Admins(frozenset(ids), frozenset(platform), every_id_read)


async def _read(settings: Settings, tenant_id: uuid.UUID) -> _Admins | None:
    """Read the admins of the tenant; ``None`` when MEHO cannot count them. Never raises."""
    if settings.jwt_platform_admin_role_name:
        return None
    try:
        kc = KeycloakAdminClient.from_settings(settings)
    except KeycloakAdminNotConfiguredError:
        return None
    try:
        async with asyncio.timeout(_READ_TIMEOUT_S), kc:
            admins = await _admins(kc, tenant_id)
    except Exception as exc:
        structlog.get_logger(__name__).info(
            "tenant_admin_count_unknown", error_class=type(exc).__name__
        )
        return None
    return admins if admins.everyone else None


async def _tenant_admins(tenant_id: uuid.UUID, settings: Settings | None = None) -> _Admins | None:
    settings = settings or get_settings()
    key = (settings.keycloak_admin_url, tenant_id)
    kept = _kept.get(key)
    if kept is not None:
        keep = _KEEP_S if kept[1] is not None else _KEEP_FAILED_S
        if time.monotonic() - kept[0] < keep:
            return kept[1]
    admins = await _read(settings, tenant_id)
    _kept[key] = (time.monotonic(), admins)
    return admins


async def tenant_admin_ids(
    tenant_id: uuid.UUID, settings: Settings | None = None
) -> frozenset[str] | None:
    """The Keycloak user ids (lower case) of the tenant's admins, or ``None`` when not known.

    Tenant admins and platform admins together.
    """
    admins = await _tenant_admins(tenant_id, settings)
    return None if admins is None else admins.everyone


async def platform_admin_ids(
    tenant_id: uuid.UUID, settings: Settings | None = None
) -> frozenset[str] | None:
    """The user ids (lower case) of the tenant's platform admins, or ``None`` when not known."""
    admins = await _tenant_admins(tenant_id, settings)
    return None if admins is None or not admins.every_id_read else admins.platform


async def admin_count(tenant_id: uuid.UUID) -> int | None:
    """How many admins the tenant has (tenant and platform admins); ``None`` when not known."""
    ids = await tenant_admin_ids(tenant_id)
    return None if ids is None else len(ids)


async def platform_admin_count(tenant_id: uuid.UUID) -> int | None:
    """How many platform admins the tenant has; ``None`` when not known."""
    ids = await platform_admin_ids(tenant_id)
    return None if ids is None else len(ids)


async def only_admin_note(
    tenant_id: uuid.UUID,
    requester_sub: str,
    *,
    login_realm: bool = True,
    asker_never_approves: bool = False,
) -> str | None:
    """The note for a waiting change of rights no admin could approve, else ``None``.

    The caller asks for every waiting change of rights. *login_realm* is
    true when a platform admin must approve it: it is in MEHO's own login
    realm, in ``master`` or in the target's admin realm, or MEHO could not
    make sure that it is not.

    * No admin at all: :data:`NO_ADMIN`, for every change of rights. It has
      no sentence about who must approve, because one more admin alone
      would not be enough.
    * *login_realm* is true and MEHO finds no platform admin in the tenant:
      :data:`LOGIN_REALM_APPROVER` and :data:`NO_PLATFORM_ADMIN`. A platform
      admin who asked may approve it themselves, so the person who asked
      counts like any other platform admin.
    * With *asker_never_approves* (the change sets the password of the
      asker's own login) the person who asked does not count, and the note
      says :data:`LOGIN_REALM_APPROVER_BASE` and :data:`ONLY_ONE_ADMIN` when
      MEHO finds no other platform admin.
    * ``None`` when a platform admin who may approve is found, when
      *login_realm* is false, and when the count is not known (also when a
      group member has no id): then MEHO says nothing new.
    """
    admins = await _tenant_admins(tenant_id)
    if admins is None or not admins.every_id_read:
        return None
    if not admins.everyone:
        return f"{NO_ADMIN} See {RIGHTS_CHANGE_GUIDE_URL}"
    refused = {requester_sub.casefold()} if asker_never_approves else set()
    if not login_realm or admins.platform - refused:
        return None
    if asker_never_approves:
        return f"{LOGIN_REALM_APPROVER_BASE} {ONLY_ONE_ADMIN} See {RIGHTS_CHANGE_GUIDE_URL}"
    return f"{LOGIN_REALM_APPROVER} {NO_PLATFORM_ADMIN} See {RIGHTS_CHANGE_GUIDE_URL}"
