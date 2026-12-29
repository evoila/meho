# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/agents/runs`` -- the cross-agent run-history list.

Initiative #1824 (G10.8 Agents console), Task #1830 (T3). A scannable
index of the tenant's agent runs, newest-first, filterable by ``agent``,
``status`` and ``work_ref``, 50 on a page -- the console face of ``meho agent runs`` / ``GET
/api/v1/agents/runs``. One handler serves two response shapes (mirroring
:mod:`meho_backplane.ui.routes.connectors.list_view` /
:mod:`meho_backplane.ui.routes.scheduler.list_view`):

* **Full page** (browser navigation) -- the ``agents/runs/list.html`` page
  extending ``base.html``, the "Runs" tab of the Agents workspace.
* **HTMX fragment** (``HX-Request: true``) -- the
  ``agents/runs/_runs_table.html`` partial so a filter change re-renders
  only the table and its page links.

The list reads at ``operator`` role via the in-process
:class:`~meho_backplane.agent.invocation.AgentInvoker` (the same
``list_runs`` the Bearer ``GET /api/v1/agents/runs`` route calls) rather
than the REST surface, because a browser carrying only the BFF session
cookie cannot authenticate the Bearer route. Tenant scoping is
non-overrideable -- the invoker's ``list_runs`` keys every query on the
synthesised operator's ``tenant_id``; no query parameter carries a tenant
id (cross-tenant runs are invisible).

URL contract::

    GET /ui/agents/runs
        [?status=pending|running|awaiting_approval|succeeded|failed|cancelled
         &work_ref=<ticket id, checked with the shared rule>
         &agent=<whole name of an agent>
         &offset=<runs to skip, 0 to 10000>]

An out-of-enum ``status`` -> 422 (the ``StrEnum`` query validator at the
HTTP boundary). The list never exposes ``system_prompt`` / ``toolset`` /
approval params -- the summary projection the invoker returns carries none
of them.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import AgentRunStatus
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.query_filters import EMPTY_STR_TO_NONE
from meho_backplane.ui.routes.agents.runs.operator import resolve_run_reader
from meho_backplane.ui.routes.agents.runs.pages import (
    MAX_OFFSET,
    empty_runs_page,
    read_runs_page,
)
from meho_backplane.ui.routes.work_ref_form import (
    filter_work_ref,
    mark_work_ref_refused,
    refused_filter_text,
)
from meho_backplane.ui.templating import get_templates
from meho_backplane.work_ref import WorkRefError

__all__ = ["build_runs_list_router"]

#: The longest agent name a definition can have.
_AGENT_NAME_MAX = 128

_require_session_dep = Depends(require_ui_session)
_run_reader_dep = Depends(resolve_run_reader)


def _is_htmx_request(request: Request) -> bool:
    """Return ``True`` when HTMX issued the request (``HX-Request: true``).

    HTMX 2 sets ``HX-Request: true`` on every fetch its directives drive
    (https://htmx.org/reference/#request_headers). The handler branches on
    this header to decide between the full page (browser nav) and the
    table fragment (filter swap). Case-insensitive per the HTTP spec.
    """
    return request.headers.get("hx-request", "").lower() == "true"


async def _render(
    request: Request,
    *,
    status_filter: AgentRunStatus | None,
    work_ref: str | None,
    agent: str | None,
    offset: int,
    session_ctx: UISessionContext,
    operator: Operator,
    work_ref_error: str | None = None,
) -> HTMLResponse:
    """Render the runs list page or the table fragment.

    Both branches receive the same context shape so the fragment template
    and the full-page template stay interchangeable. With *work_ref_error*
    (a refused ticket id search value) the list is empty, shows that text
    and answers 422.
    """
    page = empty_runs_page()
    if work_ref_error is None:
        page = await read_runs_page(
            operator,
            "/ui/agents/runs",
            offset=offset,
            agent_name=agent,
            status=status_filter,
            work_ref=work_ref or None,
            link_agent=True,
        )

    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context: dict[str, object] = {
        "page_title": "Agent runs",
        "active_surface": "agent-runs",
        **page,
        "status_options": [s.value for s in AgentRunStatus],
        "status_filter": status_filter.value if status_filter is not None else "",
        "work_ref_filter": work_ref or "",
        "agent_filter": agent or "",
        "work_ref_error": work_ref_error,
        "csrf_token": csrf_token,
    }
    template_name = (
        "agents/runs/_runs_table.html" if _is_htmx_request(request) else "agents/runs/list.html"
    )
    response = get_templates().TemplateResponse(request, template_name, context)
    if work_ref_error is not None:
        mark_work_ref_refused(response)
    set_csrf_cookie(response, csrf_token)
    return response


def build_runs_list_router() -> APIRouter:
    """Construct the agent-runs-list :class:`APIRouter`.

    Factory function (chassis convention) so a test app can construct
    parallel routers without sharing route state. Registers the single
    ``GET /ui/agents/runs`` route serving both the full page and the HTMX
    fragment from one handler. The umbrella router includes this **before**
    the agents-definition router so the literal ``/ui/agents/runs`` segment
    is matched before the definition surface's ``/ui/agents/{name}`` would
    bind ``"runs"`` as a name.
    """
    router = APIRouter(tags=["ui-agents"])

    async def _handler(
        request: Request,
        status: Annotated[AgentRunStatus | None, EMPTY_STR_TO_NONE, Query()] = None,
        work_ref: str | None = Query(default=None),
        agent: str = Query(default="", max_length=_AGENT_NAME_MAX, pattern=r"^[^\x00]*$"),
        offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
        session_ctx: UISessionContext = _require_session_dep,
        operator: Operator = _run_reader_dep,
    ) -> HTMLResponse:
        """Serve ``GET /ui/agents/runs``. See module docstring for the URL contract."""
        try:
            checked = filter_work_ref(work_ref)
        except WorkRefError as exc:
            return await _render(
                request,
                status_filter=status,
                work_ref=work_ref,
                agent=agent.strip() or None,
                offset=0,
                session_ctx=session_ctx,
                operator=operator,
                work_ref_error=refused_filter_text(exc),
            )
        return await _render(
            request,
            status_filter=status,
            work_ref=checked,
            agent=agent.strip() or None,
            offset=offset,
            session_ctx=session_ctx,
            operator=operator,
        )

    router.add_api_route(
        "/ui/agents/runs",
        _handler,
        methods=["GET"],
        name="ui_agents_runs_list",
        response_class=HTMLResponse,
    )
    return router
