# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/links`` -- the evidence behind one line of the map.

An HTML fragment for ``#node-drawer``. It only reads: it has no form and no
button that changes something. A view names one line:

* ``?a=<group>&b=<group>``: all links between two targets. A group is a target
  id or ``unassigned``.
* ``?edge=<edge id>&edge=<edge id>``: these links, for a line inside a card.
  ``left_out=<number>`` says how many more the line has.

What is listed, and for whom, is in
:mod:`meho_backplane.topology.link_evidence`. A line of another tenant and one
that never existed look the same: 404. When the database cannot answer, the
route says 503, never an empty list.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.link_evidence import (
    MAX_LISTED_LINKS,
    LinksNotFoundError,
    read_links,
    read_links_between,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.templating import get_templates

__all__ = ["build_links_router"]

_log = structlog.get_logger(__name__)

_require_ui_operator_dep = Depends(require_ui_operator)

_GroupParam = uuid.UUID | Literal["unassigned"] | None

_FRESHNESS_WORDS: Final = {
    "observed": "Seen in a recent read",
    "old_observation": "Not seen in the last reads",
    "asserted": "Stays until a person removes it",
}


def build_links_router() -> APIRouter:
    """Construct the router with the one links route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        request: Request,
        a: Annotated[_GroupParam, Query(description="One group. Needs `b`.")] = None,
        b: Annotated[_GroupParam, Query(description="The other group.")] = None,
        edge: Annotated[
            list[uuid.UUID] | None,
            Query(max_length=MAX_LISTED_LINKS, description="Id of a link. Repeat it for more."),
        ] = None,
        left_out: Annotated[
            int, Query(ge=0, le=1_000_000, description="Links of the line that are not named.")
        ] = 0,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> HTMLResponse:
        """Each link behind one line: type, direction, source, last seen and evidence."""
        if edge:
            if a is not None or b is not None:
                raise HTTPException(422, detail="name_either_two_groups_or_edges")
        elif a is None or b is None or a == b:
            raise HTTPException(422, detail="name_either_two_groups_or_edges")
        status_code = 200
        found = None
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            if edge:
                found = await read_links(operator, set(edge))
            elif a is not None and b is not None:
                found = await read_links_between(operator, a, b)
        except LinksNotFoundError:
            status_code = 404
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_links_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_links_unavailable") from exc
        gone = len(set(edge)) - len(found.links) if edge and found else 0
        response = get_templates().TemplateResponse(
            request,
            "topology/_links_drawer.html",
            {
                "found": found,
                "gone": gone,
                "unlisted": left_out + (found.unlisted_count if found else 0),
                "freshness_words": _FRESHNESS_WORDS,
            },
            status_code=status_code,
        )
        set_no_store(response)
        return response

    router.add_api_route(
        "/ui/topology/links",
        _handler,
        methods=["GET"],
        name="ui_topology_links",
        response_class=HTMLResponse,
        responses={
            404: {
                "description": "No such link in the live graph this caller may see.",
                "content": {"text/html": {}},
            },
            503: {"description": "The database cannot answer. Nothing is known."},
        },
    )
    return router
