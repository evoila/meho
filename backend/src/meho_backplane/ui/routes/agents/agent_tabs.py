# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The tabs of one agent next to its overview: Runs, Identity and Grants.

* ``GET /ui/agents/{name}/runs`` -- the runs of this agent (operator).
* ``GET /ui/agents/{name}/identity`` -- the login it acts as (operator).
* ``GET /ui/agents/{name}/grants`` -- what that login may do now (tenant
  admin, like every other page about grants).

Each tab first reads the agent in the tenant of the session, so the name of an
agent of another tenant is a 404 on every tab.

A database that cannot answer is an error page here, never an empty tab: "no
grants" or "no such login" would be a wrong statement about what the agent may do.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select

from meho_backplane.agents.live_grants import load_live_grants
from meho_backplane.agents.schemas import AgentDefinitionRead
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentDefinition, AgentPrincipal
from meho_backplane.db.timestamps import as_utc
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.agents.grants.operator import resolve_grants_admin_or_403
from meho_backplane.ui.routes.agents.grants.views import verdict_badge_class
from meho_backplane.ui.routes.agents.operator import OperatorRoleProbe, resolve_role_probe
from meho_backplane.ui.routes.agents.runs.operator import resolve_run_reader
from meho_backplane.ui.routes.agents.runs.pages import MAX_OFFSET, read_runs_page
from meho_backplane.ui.routes.agents.views import (
    agent_context,
    fetch_agent_or_404,
    validate_name,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["AGENTS_PER_LOGIN", "LoginAgents", "agents_by_login", "register_agent_tab_routes"]

#: The most agent names read for one login. With more, the page says how many.
AGENTS_PER_LOGIN: Final[int] = 20

_require_operator_dep = Depends(require_ui_operator)
_role_probe_dep = Depends(resolve_role_probe)
_run_reader_dep = Depends(resolve_run_reader)
_grants_admin_dep = Depends(resolve_grants_admin_or_403)


@dataclass(frozen=True, slots=True)
class LoginAgents:
    """The agents that act as one login: the first names, and how many there are."""

    names: tuple[str, ...] = ()
    total: int = 0


async def agents_by_login(
    tenant_id: uuid.UUID, logins: Collection[str], *, leave_out: str | None = None
) -> dict[str, LoginAgents]:
    """The agents that act as each of *logins*, within *tenant_id*.

    At most :data:`AGENTS_PER_LOGIN` names come back for a login; ``total``
    counts all of them. A login without an agent is not in the answer.
    *leave_out* is the name of an agent to skip, also in the count.
    """
    if not logins:
        return {}
    row = AgentDefinition
    ranked = select(
        row.identity_ref.label("login"),
        row.name.label("name"),
        func.row_number().over(partition_by=row.identity_ref, order_by=row.name).label("place"),
        func.count().over(partition_by=row.identity_ref).label("total"),
    ).where(row.tenant_id == tenant_id, row.identity_ref.in_(logins))
    if leave_out is not None:
        ranked = ranked.where(row.name != leave_out)
    first = ranked.subquery()
    names: dict[str, list[str]] = {}
    totals: dict[str, int] = {}
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(first.c.login, first.c.name, first.c.total)
            .where(first.c.place <= AGENTS_PER_LOGIN)
            .order_by(first.c.login, first.c.place)
        )
        for login, name, total in result.all():
            names.setdefault(login, []).append(name)
            totals[login] = total
    return {login: LoginAgents(tuple(found), totals[login]) for login, found in names.items()}


async def _login_of(tenant_id: uuid.UUID, client_id: str) -> dict[str, object] | None:
    """The registered principal with *client_id*, also a revoked one.

    Only what the page shows is read; the internal id of Keycloak is not.
    """
    row = AgentPrincipal
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(row.name, row.owner_sub, row.created_by_sub, row.revoked, row.created_at).where(
                row.tenant_id == tenant_id, row.keycloak_client_id == client_id
            )
        )
        found = result.mappings().one_or_none()
    if found is None:
        return None
    return {**found, "created_at": as_utc(found["created_at"])}


def _render(
    request: Request,
    session_ctx: UISessionContext,
    agent: AgentDefinitionRead,
    *,
    tab: str,
    can_write: bool,
    context: dict[str, object],
) -> HTMLResponse:
    """Render one tab under the header that all tabs of an agent share."""
    # For the buttons of the header: Edit, Disable and Delete.
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    response = get_templates().TemplateResponse(
        request,
        f"agents/tab_{tab}.html",
        {
            "active_surface": "agents",
            "csrf_token": csrf_token,
            "agent": agent_context(agent, can_write=can_write),
            "agent_tab": tab,
            **context,
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


async def _runs_tab(
    request: Request,
    name: str,
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    session_ctx: UISessionContext = _require_operator_dep,
    role_probe: OperatorRoleProbe = _role_probe_dep,
    operator: Operator = _run_reader_dep,
) -> HTMLResponse:
    """``GET /ui/agents/{name}/runs`` -- the runs of one agent, newest first."""
    validate_name(name)
    agent = await fetch_agent_or_404(session_ctx, name)
    page = await read_runs_page(
        operator, f"/ui/agents/{agent.name}/runs", offset=offset, agent_name=agent.name
    )
    return _render(
        request,
        session_ctx,
        agent,
        tab="runs",
        can_write=role_probe.is_tenant_admin,
        context=page,
    )


async def _identity_tab(
    request: Request,
    name: str,
    session_ctx: UISessionContext = _require_operator_dep,
    role_probe: OperatorRoleProbe = _role_probe_dep,
) -> HTMLResponse:
    """``GET /ui/agents/{name}/identity`` -- the login the agent acts as."""
    validate_name(name)
    agent = await fetch_agent_or_404(session_ctx, name)
    tenant_id = session_ctx.tenant_id
    login = await _login_of(tenant_id, agent.identity_ref)
    others = await agents_by_login(tenant_id, [agent.identity_ref], leave_out=agent.name)
    return _render(
        request,
        session_ctx,
        agent,
        tab="identity",
        can_write=role_probe.is_tenant_admin,
        context={
            "login": login,
            "other_agents": others.get(agent.identity_ref, LoginAgents()),
        },
    )


async def _grants_tab(
    request: Request,
    name: str,
    session_ctx: UISessionContext = _require_operator_dep,
    operator: Operator = _grants_admin_dep,
) -> HTMLResponse:
    """``GET /ui/agents/{name}/grants`` -- the live grants of the agent's login."""
    del operator  # gate only; the read takes the tenant of the session.
    validate_name(name)
    agent = await fetch_agent_or_404(session_ctx, name)
    live = await load_live_grants(session_ctx.tenant_id, agent.identity_ref)
    return _render(
        request,
        session_ctx,
        agent,
        tab="grants",
        can_write=True,
        context={"live": live, "verdict_badge_class": verdict_badge_class},
    )


def register_agent_tab_routes(router: APIRouter) -> None:
    """Add the three tab routes to *router*."""
    for path, handler, route_name in (
        ("runs", _runs_tab, "ui_agents_runs_tab"),
        ("identity", _identity_tab, "ui_agents_identity_tab"),
        ("grants", _grants_tab, "ui_agents_grants_tab"),
    ):
        router.add_api_route(
            f"/ui/agents/{{name}}/{path}",
            handler,
            methods=["GET"],
            name=route_name,
            response_class=HTMLResponse,
        )
