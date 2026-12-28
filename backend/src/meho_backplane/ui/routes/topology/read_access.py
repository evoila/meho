# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What the signed-in caller may see, and the answer when that cannot be read.

Shared by the table, the node drawer, and the timeline, history and diff pages.
The address of the old graph uses :data:`UNREADABLE` too. When the target view or the database
cannot answer, nothing is known about the caller's nodes, so these pages say 503.
They never show an empty list instead, and never a list without the limit.
"""

from __future__ import annotations

from typing import Final

import structlog
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import NO_STORE_HEADERS, set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.visibility import NodeVisibility, read_node_visibility
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.templating import get_templates

__all__ = ["UNREADABLE", "nodes_seen_by", "unavailable"]

_log = structlog.get_logger(__name__)

#: The errors that mean "nothing is known". An :class:`OSError` is a database
#: that cannot be reached.
UNREADABLE: Final = (NoTargetViewError, SQLAlchemyError, OSError)


async def nodes_seen_by(session_ctx: UISessionContext) -> NodeVisibility:
    """The nodes the caller of this session may see. A failed read raises."""
    # The full login: a service login may have a read scope.
    return await read_node_visibility(await lift_ui_operator(session_ctx))


def unavailable(
    request: Request, session_ctx: UISessionContext, exc: Exception, *, page: bool
) -> HTMLResponse:
    """The 503 for *exc*, one of :data:`UNREADABLE`.

    A whole *page* says it in the console frame. For a part of a page this
    raises, and htmx keeps what the page already shows.
    """
    # The error text can hold the search text, so only its class is logged.
    _log.warning(
        "ui_topology_read_unavailable",
        tenant_id=str(session_ctx.tenant_id),
        error_class=type(exc).__name__,
    )
    if not page:
        raise HTTPException(
            status_code=503, detail="topology_unavailable", headers=NO_STORE_HEADERS
        ) from exc
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    response = get_templates().TemplateResponse(
        request,
        "topology/unavailable.html",
        {"page_title": "Topology", "active_surface": "topology", "csrf_token": csrf_token},
        status_code=503,
    )
    set_csrf_cookie(response, csrf_token)
    return set_no_store(response)
