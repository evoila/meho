# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/scheduler`` -- the schedules and event triggers of the tenant.

Initiative #1824 (G10.8 Autonomous execution control plane), Task #1826
(T6). The route serves two response shapes from one handler (mirroring
:mod:`meho_backplane.ui.routes.connectors.list_view`):

* **Full page** (normal browser navigation) -- the ``scheduler/list.html``
  page extending ``base.html``.
* **HTMX fragment** (``HX-Request: true``) -- the
  ``scheduler/_table_rows.html`` partial so a filter change re-renders
  only the table body.

The list is read at ``operator`` role: it calls the in-process
:class:`~meho_backplane.scheduler.service.SchedulerAdminService` (the same
service the Bearer ``GET /api/v1/scheduler/triggers`` route uses) rather
than the REST surface, because a browser carrying only the BFF session
cookie cannot authenticate the Bearer route. Tenant scoping is
non-overrideable -- the service's first WHERE clause is the session's
``tenant_id``; no query parameter carries a tenant id (cross-tenant
``tenant_filter`` is platform_admin-only and needs the tenant selector,
out of scope for this task).

URL contract::

    GET /ui/scheduler
        [?kind=cron|one_off|event
         &status=active|paused|cancelled|fired
         &work_ref=<ticket id, checked with the shared rule>
         &offset=<start of the page>]

Out-of-enum ``kind`` / ``status`` -> 422 (the ``StrEnum`` query validator
at the HTTP boundary). The names of the agents on the page are read in one
query. A page has :data:`PAGE_SIZE` rows and says when older ones follow.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final
from urllib.parse import urlencode

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentDefinition
from meho_backplane.scheduler.check_source import describe_check_source_filter
from meho_backplane.scheduler.schemas import ScheduledTriggerRead
from meho_backplane.scheduler.service import SchedulerAdminService
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.query_filters import EMPTY_STR_TO_NONE
from meho_backplane.ui.routes.scheduler.operator import (
    OperatorRoleProbe,
    resolve_role_probe,
)
from meho_backplane.ui.routes.scheduler.views import (
    KIND_LABELS,
    KindFilterValue,
    StatusFilterValue,
    project_trigger_to_view,
)
from meho_backplane.ui.routes.work_ref_form import (
    filter_work_ref,
    mark_work_ref_refused,
    refused_filter_text,
)
from meho_backplane.ui.templating import get_templates
from meho_backplane.work_ref import WorkRefError

__all__ = ["PAGE_SIZE", "build_list_router"]

#: Triggers on one page.
PAGE_SIZE: Final = 50
#: The last row a page can start at. A person who needs more uses a filter.
_MAX_OFFSET: Final = 10_000

#: Module-level ``Depends`` closures -- ruff B008 idiom (no function calls
#: in default argument positions), matching the connectors / memory routes.
_require_operator_dep = Depends(require_ui_operator)
_role_probe_dep = Depends(resolve_role_probe)


def _is_htmx_request(request: Request) -> bool:
    """Return ``True`` when HTMX issued the request (``HX-Request: true``).

    HTMX 2 sets ``HX-Request: true`` on every fetch its directives drive
    (https://htmx.org/reference/#request_headers). The handler branches on
    this header to decide between the full page (browser nav) and the
    table-rows fragment (filter swap). Case-insensitive per the HTTP spec.
    """
    return request.headers.get("hx-request", "").lower() == "true"


async def _rows(
    tenant_id: uuid.UUID, triggers: list[ScheduledTriggerRead]
) -> list[dict[str, object]]:
    """The rows of the page, with the names of their agents, Sensors and Dashboards."""
    async with get_sessionmaker()() as session:
        found = await session.execute(
            sa.select(AgentDefinition.id, AgentDefinition.name).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.id.in_({t.agent_definition_id for t in triggers}),
            )
        )
        names = {row.id: row.name for row in found}
        return [
            project_trigger_to_view(
                trigger,
                agent_names=names,
                starts_on=await describe_check_source_filter(
                    session, tenant_id, trigger.event_filter
                ),
            )
            for trigger in triggers
        ]


async def _render(
    request: Request,
    *,
    kind: KindFilterValue | None,
    status_filter: StatusFilterValue | None,
    work_ref: str | None,
    session_ctx: UISessionContext,
    is_tenant_admin: bool,
    offset: int = 0,
    work_ref_error: str | None = None,
) -> HTMLResponse:
    """Render the list page or the table-rows fragment.

    Both branches receive the same context shape so the fragment template
    and the full-page template stay interchangeable. With *work_ref_error*
    (a refused ticket id search value) the list is empty, shows that text
    and answers 422.
    """
    rows: list[dict[str, object]] = []
    has_more = False
    if work_ref_error is None:
        found = await SchedulerAdminService().list_(
            session_ctx.tenant_id,
            kind=kind.value if kind is not None else None,
            status=status_filter.value if status_filter is not None else None,
            work_ref=work_ref or None,
            limit=PAGE_SIZE + 1,
            offset=offset,
        )
        has_more = len(found) > PAGE_SIZE
        rows = await _rows(session_ctx.tenant_id, list(found[:PAGE_SIZE]))

    filters = {
        "kind": kind.value if kind is not None else "",
        "status": status_filter.value if status_filter is not None else "",
        "work_ref": work_ref or "",
    }

    def page_url(start: int) -> str:
        kept = {name: value for name, value in filters.items() if value}
        return f"/ui/scheduler?{urlencode(kept | {'offset': start})}"

    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context: dict[str, object] = {
        "page_title": "Schedules & Triggers",
        "active_surface": "scheduler",
        "rows": rows,
        "offset": offset,
        "prev_url": page_url(max(offset - PAGE_SIZE, 0)) if offset else None,
        "next_url": (
            page_url(offset + PAGE_SIZE) if has_more and offset + PAGE_SIZE <= _MAX_OFFSET else None
        ),
        "has_more": has_more,
        "kind_labels": KIND_LABELS,
        "status_options": [s.value for s in StatusFilterValue],
        "kind_filter": filters["kind"],
        "status_filter": filters["status"],
        "work_ref_filter": work_ref or "",
        "work_ref_error": work_ref_error,
        "csrf_token": csrf_token,
        # tenant_admin gate for the "Create trigger" button + per-row
        # "Cancel" affordance. The create / cancel routes re-check the role
        # server-side via ``resolve_operator_or_403``; the template hides
        # the affordance from operators who can't use it. Fails soft to
        # ``False`` (button hidden) on a transient JWT-validation hiccup.
        "is_tenant_admin": is_tenant_admin,
    }
    template_name = (
        "scheduler/_table_rows.html" if _is_htmx_request(request) else "scheduler/list.html"
    )
    response = get_templates().TemplateResponse(request, template_name, context)
    if work_ref_error is not None:
        mark_work_ref_refused(response)
    set_csrf_cookie(response, csrf_token)
    return response


def build_list_router() -> APIRouter:
    """Construct the scheduler-list :class:`APIRouter`.

    Factory function (not a module-level constant) so a test app can
    construct parallel routers without sharing route state -- the chassis
    convention every surface router follows. Registers the single
    ``GET /ui/scheduler`` route serving both the full page and the HTMX
    fragment from one handler.
    """
    router = APIRouter(tags=["ui-scheduler"])

    async def _handler(
        request: Request,
        kind: Annotated[KindFilterValue | None, EMPTY_STR_TO_NONE, Query()] = None,
        status: Annotated[StatusFilterValue | None, EMPTY_STR_TO_NONE, Query()] = None,
        work_ref: str | None = Query(default=None),
        offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
        session_ctx: UISessionContext = _require_operator_dep,
        role_probe: OperatorRoleProbe = _role_probe_dep,
    ) -> HTMLResponse:
        """Serve ``GET /ui/scheduler``. See module docstring for the URL contract."""
        try:
            checked = filter_work_ref(work_ref)
        except WorkRefError as exc:
            return await _render(
                request,
                kind=kind,
                status_filter=status,
                work_ref=work_ref,
                session_ctx=session_ctx,
                is_tenant_admin=role_probe.is_tenant_admin,
                work_ref_error=refused_filter_text(exc),
            )
        return await _render(
            request,
            kind=kind,
            status_filter=status,
            work_ref=checked,
            session_ctx=session_ctx,
            is_tenant_admin=role_probe.is_tenant_admin,
            offset=offset,
        )

    router.add_api_route(
        "/ui/scheduler",
        _handler,
        methods=["GET"],
        name="ui_scheduler_list",
        response_class=HTMLResponse,
    )
    return router
