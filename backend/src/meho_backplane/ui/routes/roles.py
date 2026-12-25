# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Console pages of the roles: ``GET /ui/roles`` and ``GET /ui/roles/people``.

Both pages only read.

* **Roles** (an Operator and higher): the four default roles and what each
  may do. The login groups come from
  :func:`~meho_backplane.auth.operator.group_grant`, who approves from
  :func:`~meho_backplane.policy.approve_rule.may_approve` with the stored
  policy of the install and the tenant. A changed table or policy file
  changes the page. When the approvals part of a stored policy cannot be
  read, only a Platform Admin approves: the page shows that and says why.
* **People and roles** (a person who is an Admin): who is in which role
  group of the current tenant, read from MEHO's own sign-in realm
  (:mod:`meho_backplane.auth.tenant_people`). Only a Platform Admin sees
  the names of the platform admins, because they act in every tenant: for
  another Admin they are left out of every group. When a realm role gives
  platform admin rights too, MEHO cannot tell them apart, so another Admin
  gets ``403`` and no list. When MEHO cannot read all people, the page
  answers ``503`` with the reason and shows no list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse

from meho_backplane.auth.operator import RoleGroup, group_grant
from meho_backplane.auth.tenant_people import (
    PeopleNotReadError,
    TenantPeople,
    read_tenant_people,
)
from meho_backplane.operations.approval_queue import approver_role_of, load_approve_policy
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy.approvals_part import ROLES, Role, Stricter
from meho_backplane.policy.approve_rule import may_approve
from meho_backplane.settings import get_settings
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import (
    UISessionContext,
    require_ui_admin_person,
    require_ui_operator,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["RoleRow", "build_roles_router", "role_rows"]

_operator = Depends(require_ui_operator)
_admin_person = Depends(require_ui_admin_person)

#: The end of the name of the group that gives the platform admin rights.
_PLATFORM_GROUP: Final[str] = "Platform-Admins"


@dataclass(frozen=True)
class RoleRow:
    """One role: its login groups, and what it may do.

    ``approves`` has one yes or no per risk level, in the order of ``LEVELS``.
    """

    name: Role
    groups: tuple[str, ...]
    asks_for_changes: bool
    approves: tuple[bool, ...]
    changes_rights: bool
    every_tenant: bool


def role_rows(stricter: Stricter) -> list[RoleRow]:
    """The four default roles, the lowest first, from the tables the checks read."""
    roles = {kind: group_grant(kind).role for kind in RoleGroup}
    rows: list[RoleRow] = []
    for name in ROLES:
        platform = name == "Platform Admin"
        kinds = [k for k, r in roles.items() if approver_role_of(r, platform_admin=False) == name]
        rows.append(
            RoleRow(
                name=name,
                groups=(_PLATFORM_GROUP,) if platform else tuple(k.value for k in kinds),
                asks_for_changes=name != "Reader",
                approves=tuple(
                    may_approve(name, level, relation="other_person", stricter=stricter).yes
                    for level in LEVELS
                ),
                changes_rights=name in ("Admin", "Platform Admin"),
                every_tenant=platform,
            )
        )
    return rows


async def _roles_page(request: Request, session: UISessionContext = _operator) -> HTMLResponse:
    """The four default roles, with the stored policy of the current tenant."""
    viewer = ui_roles.role_probe(await ui_roles.resolve_ui_operator(session))
    policy = await load_approve_policy(session.tenant_id)
    return get_templates().TemplateResponse(
        request,
        "roles/index.html",
        {
            "active_surface": "roles",
            "is_admin": viewer.is_tenant_admin,
            "levels": LEVELS,
            "rows": role_rows(policy.stricter("")),
            "policy_not_readable": policy.not_readable_in(),
        },
    )


async def _people_page(request: Request, session: UISessionContext = _admin_person) -> HTMLResponse:
    """Who is in which role group of the current tenant."""
    operator = await ui_roles.lift_ui_operator(session)
    people: TenantPeople | None = None
    not_read = ""
    answer = status.HTTP_200_OK
    try:
        people = await read_tenant_people(
            operator.tenant_id, show_platform_admins=operator.platform_admin
        )
    except PeopleNotReadError as exc:
        not_read = exc.reason
        answer = (
            status.HTTP_403_FORBIDDEN
            if exc.reason == "platform_admins_not_known"
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
    sections = [
        (approver_role_of(group_grant(kind).role, platform_admin=False), people.by_role[kind])
        for kind in RoleGroup
        if people is not None
    ]
    return get_templates().TemplateResponse(
        request,
        "roles/people.html",
        {
            "active_surface": "roles",
            "people": people,
            "sections": sections,
            "not_read": not_read,
            "platform_admin": operator.platform_admin,
            "platform_admin_role": get_settings().jwt_platform_admin_role_name,
        },
        status_code=answer,
    )


def build_roles_router() -> APIRouter:
    """The two pages (a factory, like its siblings)."""
    router = APIRouter(tags=["ui-roles"])
    for path, endpoint in (("/ui/roles", _roles_page), ("/ui/roles/people", _people_page)):
        router.add_api_route(
            path,
            endpoint,
            methods=["GET"],
            response_class=HTMLResponse,
            # HTML for the browser; it stays out of the API file and the Go client.
            include_in_schema=False,
        )
    return router
