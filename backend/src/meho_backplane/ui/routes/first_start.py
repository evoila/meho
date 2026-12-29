# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""First-start checks page: ``GET /ui/first-start``.

Shows the same list as ``GET /api/v1/first-start``
(:mod:`meho_backplane.first_start`). Read-only. It needs the admin role of
the tenant, or a platform admin; others get 403. The page asks only for a
console session; the same admin check as the API decides who sees the list. It names the systems of
the signed-in tenant that did not answer (of all tenants for a platform
admin), and it passes the signed-in person to the checks, so a system whose
login is in Vault is read with that person's token. It shares the runs and
the kept list of the API route.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from meho_backplane.first_start import (
    ADMIN_PERSON_REQUIRED,
    first_start_list,
    may_see_first_start,
)
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.templating import get_templates

__all__ = ["build_first_start_router"]

_require_ui_session_dep = Depends(require_ui_session)


def build_first_start_router() -> APIRouter:
    """Construct the first-start page :class:`APIRouter`."""
    router = APIRouter(tags=["ui-first-start"])

    async def _page(
        request: Request,
        session_ctx: UISessionContext = _require_ui_session_dep,
    ) -> HTMLResponse:
        """``GET /ui/first-start``."""
        operator = await ui_roles.resolve_ui_operator(session_ctx)
        if operator is None or not may_see_first_start(operator):
            raise HTTPException(status_code=403, detail=ADMIN_PERSON_REQUIRED)
        result = await first_start_list(operator)
        context: dict[str, object] = {
            "page_title": "First-start checks",
            "active_surface": "get-started",
            "result": result,
        }
        return get_templates().TemplateResponse(request, "first_start/index.html", context)

    router.add_api_route(
        "/ui/first-start",
        _page,
        methods=["GET"],
        name="ui_first_start",
        response_class=HTMLResponse,
    )
    return router
