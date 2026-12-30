# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The first tab of Settings: ``GET /ui/settings/general``.

It says which MEHO is running: the version, the build, the chart and the
connector packages, the readiness checks, and the settings that change what an
agent sees. Read only, and it holds nothing of a tenant. ``GET /version`` and
``GET /ready`` give the same values without a login, so every signed-in person
may read the page.

A failed check can name a host in its text. Only a tenant admin sees that text
here; others see that the check failed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from meho_backplane.health import readiness_snapshot
from meho_backplane.settings import get_settings
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.templating import get_templates
from meho_backplane.version import agent_switches, deployed_version_label, version

__all__ = ["GENERAL_PATH", "build_date", "build_settings_general_router"]

GENERAL_PATH: Final[str] = "/ui/settings/general"

#: How long the page waits for the checks; the answer then says that they timed out.
_CHECKS_TIMEOUT_S: Final[float] = 3.0

_require_ui_session_dep = Depends(require_ui_session)


def build_date(raw: str) -> datetime | None:
    """The build date of ``GET /version`` as a UTC time; ``None`` when it is not one."""
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def build_settings_general_router() -> APIRouter:
    """Construct the General & Deploy page :class:`APIRouter`."""
    router = APIRouter(tags=["ui-settings"])

    async def _page(
        request: Request,
        session_ctx: UISessionContext = _require_ui_session_dep,
    ) -> HTMLResponse:
        """``GET /ui/settings/general``."""
        release = await version()
        readiness = await readiness_snapshot(timeout_s=_CHECKS_TIMEOUT_S)
        context: dict[str, object] = {
            "page_title": "General & Deploy",
            "active_surface": "general",
            "version_label": deployed_version_label(),
            "release": release,
            "built_at": build_date(release.build_date),
            "readiness": readiness,
            "switches": agent_switches(get_settings()),
            "is_tenant_admin": await ui_roles.is_ui_tenant_admin(session_ctx),
        }
        return get_templates().TemplateResponse(request, "settings/general.html", context)

    router.add_api_route(
        GENERAL_PATH,
        _page,
        methods=["GET"],
        name="ui_settings_general",
        response_class=HTMLResponse,
        # A console page, no part of the API that the clients are made from.
        include_in_schema=False,
    )
    return router
