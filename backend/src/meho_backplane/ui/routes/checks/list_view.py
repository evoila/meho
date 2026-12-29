# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/checks`` -- the "Health & Sensors" page.

From the top: how many Sensors are in each state, the check dashboards, and the
Sensors with their filters. The worst comes first everywhere.

::

    GET /ui/checks
        [?q=<words> &state=critical|degraded|unknown|skip|ok
         &status=active|paused &cadence_kind=interval|cron &composed=yes|no
         &page=<number> &dashboards=all]

A filter value that nobody knows does not filter, so an old link still opens the
page. With ``HX-Request`` the answer is the list of Sensors plus the part above
it (swapped out of band): a changed filter and the refresh every 30 seconds use
it. The filter form is in neither part, so a refresh takes no text from a person
who types.

``GET /ui/sensors`` was a page of its own. It leads to this one with its filters.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Final, cast, get_args
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from meho_backplane.checks.assertions import CheckState
from meho_backplane.checks.health import (
    WORST_FIRST,
    SensorFilter,
    read_health,
    read_sensors,
)
from meho_backplane.checks.schemas import SensorCadenceFilter, SensorStatusFilter
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.routes.checks.views import project_sensor_to_row, state_badge_class
from meho_backplane.ui.templating import get_templates

__all__ = ["PAGE_SIZE", "build_list_router"]

#: Sensors on one page.
PAGE_SIZE: Final = 50
#: Dashboards that show at once; a link shows the others.
_DASHBOARDS: Final = 6
_MAX_TEXT: Final = 200

#: State -> what the tile says, and the colour of its dot.
_TILES: Final[dict[CheckState, tuple[str, str]]] = {
    "critical": ("Critical", "bg-error"),
    "degraded": ("Degraded", "bg-warning"),
    "unknown": ("No current answer", "bg-base-content/40"),
    "skip": ("Paused or skipped", "bg-base-content/40"),
    "ok": ("OK", "bg-success"),
}
_ALLOWED: Final[dict[str, tuple[str, ...]]] = {
    "state": WORST_FIRST,
    "status": get_args(SensorStatusFilter),
    "cadence_kind": get_args(SensorCadenceFilter),
    "composed": ("yes", "no"),
}

_Text = Annotated[str, Query(max_length=_MAX_TEXT)]
_require_operator_dep = Depends(require_ui_operator)


def _url(params: dict[str, str], **changed: str) -> str:
    query = urlencode({k: v for k, v in (params | changed).items() if v})
    return f"/ui/checks?{query}" if query else "/ui/checks"


def _is_fragment(request: Request) -> bool:
    """htmx asks for the lists only. For a page of the browser history it wants all."""
    headers = request.headers
    return (
        headers.get("hx-request", "").lower() == "true"
        and headers.get("hx-history-restore-request", "").lower() != "true"
    )


async def _context(
    session_ctx: UISessionContext, params: dict[str, str], page: int
) -> dict[str, Any]:
    now = datetime.now(UTC)
    health = await read_health(session_ctx.tenant_id, now)
    wanted = SensorFilter(
        text=params["q"],
        state=cast("CheckState | None", params["state"] or None),
        status=params["status"] or None,
        cadence_kind=params["cadence_kind"] or None,
        composed=cast(Any, params["composed"] or None),
    )
    found = [sensor for sensor in health.sensors if wanted.matches(sensor)]
    pages = max(1, -(-len(found) // PAGE_SIZE))
    # A refresh of the last page after its Sensors are gone shows the new last page.
    page = min(page, pages)
    shown = found[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    full = await read_sensors(session_ctx.tenant_id, [sensor.id for sensor in shown])
    dashboards = health.dashboards
    if not params["dashboards"]:
        dashboards = dashboards[:_DASHBOARDS]
    return {
        "page_title": "Health & Sensors",
        "active_surface": "checks",
        "read_at": now,
        "tiles": [
            {
                "state": state,
                "label": label,
                "dot": dot,
                "count": health.counts[state],
                "url": _url(params, state="" if params["state"] == state else state) + "#sensors",
            }
            for state, (label, dot) in _TILES.items()
        ],
        "dashboards": [
            {
                "id": str(item.dashboard.id),
                "name": item.dashboard.name,
                "description": item.dashboard.description,
                "state": item.dashboard.state,
                "state_badge": state_badge_class(item.dashboard.state),
                "member_count": item.dashboard.member_count,
                "sensors": [(s, item.sensors[s]) for s in WORST_FIRST if item.sensors[s]],
            }
            for item in dashboards
        ],
        "dashboard_total": len(health.dashboards),
        "all_dashboards_url": _url(params, dashboards="all"),
        "rows": [
            project_sensor_to_row(full[sensor.id])
            | {
                "state": sensor.state,
                "state_badge": state_badge_class(sensor.state),
                "dashboards": [(str(i), name) for i, name in sensor.dashboards],
            }
            for sensor in shown
            if sensor.id in full
        ],
        "found": len(found),
        "total": len(health.sensors),
        "first": (page - 1) * PAGE_SIZE + 1,
        "page": page,
        "pages": pages,
        "page_url": lambda number: _url(params, page=str(number)) + "#sensors",
        "refresh_url": _url(params, page=str(page) if page > 1 else ""),
        "params": params,
        "state_choices": [(state, label) for state, (label, _) in _TILES.items()],
    }


def build_list_router() -> APIRouter:
    """The route of the page, and the redirect from the old Sensor page."""
    router = APIRouter(tags=["ui-checks"])

    async def _handler(
        request: Request,
        q: _Text = "",
        state: _Text = "",
        status: _Text = "",
        cadence_kind: _Text = "",
        composed: _Text = "",
        dashboards: _Text = "",
        page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
        session_ctx: UISessionContext = _require_operator_dep,
    ) -> HTMLResponse:
        """Serve ``GET /ui/checks``. See the module text."""
        raw = {
            "state": state,
            "status": status,
            "cadence_kind": cadence_kind,
            "composed": composed,
        }
        params = {
            "q": q.strip(),
            **{name: value if value in _ALLOWED[name] else "" for name, value in raw.items()},
            "dashboards": "all" if dashboards == "all" else "",
        }
        fragment = _is_fragment(request)
        context = await _context(session_ctx, params, page) | {"fragment": fragment}
        template = "checks/_lists.html" if fragment else "checks/list.html"
        return get_templates().TemplateResponse(request, template, context)

    async def _old_sensor_page(
        status: _Text = "",
        cadence_kind: _Text = "",
        session_ctx: UISessionContext = _require_operator_dep,
    ) -> RedirectResponse:
        """``GET /ui/sensors`` -- the Sensors are on the health page now."""
        del session_ctx  # gate only: a Reader gets the refusal, as before.
        params = {"status": status, "cadence_kind": cadence_kind}
        known = {name: value for name, value in params.items() if value in _ALLOWED[name]}
        return RedirectResponse(_url(known) + "#sensors", status_code=307)

    router.add_api_route(
        "/ui/checks",
        _handler,
        methods=["GET"],
        name="ui_checks_list",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/sensors",
        _old_sensor_page,
        methods=["GET"],
        name="ui_sensors_list",
        response_class=RedirectResponse,
        status_code=307,
    )
    return router
