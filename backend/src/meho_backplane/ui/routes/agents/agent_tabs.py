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
from collections.abc import Iterable

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from meho_backplane.agents.live_grants import load_live_grants
from meho_backplane.agents.schemas import AgentDefinitionRead
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentDefinition, AgentPrincipal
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

__all__ = ["agents_by_login", "register_agent_tab_routes"]

_require_operator_dep = Depends(require_ui_operator)
_role_probe_dep = Depends(resolve_role_probe)
_run_reader_dep = Depends(resolve_run_reader)
_grants_admin_dep = Depends(resolve_grants_admin_or_403)


async def agents_by_login(tenant_id: uuid.UUID, logins: Iterable[str]) -> dict[str, list[str]]:
    """The names of the agents that act as each of *logins*, within *tenant_id*."""
    found: dict[str, list[str]] = {}
    row = AgentDefinition
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(row.identity_ref, row.name)
            .where(row.tenant_id == tenant_id, row.identity_ref.in_(list(logins)))
            .order_by(row.name)
        )
        for login, name in result.all():
            found.setdefault(login, []).append(name)
    return found


async def _login_of(tenant_id: uuid.UUID, client_id: str) -> AgentPrincipal | None:
    """The registered principal with *client_id*, also a revoked one."""
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(AgentPrincipal).where(
                AgentPrincipal.tenant_id == tenant_id,
                AgentPrincipal.keycloak_client_id == client_id,
            )
        )
        return result.scalar_one_or_none()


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
    names = (await agents_by_login(tenant_id, [agent.identity_ref])).get(agent.identity_ref, [])
    return _render(
        request,
        session_ctx,
        agent,
        tab="identity",
        can_write=role_probe.is_tenant_admin,
        context={
            "login": login,
            "other_agents": [other for other in names if other != agent.name],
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
