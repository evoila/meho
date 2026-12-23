# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/expand`` -- what is inside a group or a node, as JSON.

A view names one thing to open: ``?group=<target id>``, ``?group=unassigned``
or ``?parent=<node id>``. The rules, the limits and the cursor are in
:mod:`meho_backplane.topology.expand`.

A group or node of another tenant and one that never existed look the same:
404. When the database cannot answer, the route says 503, never an empty list.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.expand import (
    DEFAULT_EXPAND_NODES,
    MAX_EXPAND_NODES,
    InvalidExpandCursorError,
    PlaceNotFoundError,
    TopologyExpansion,
    read_expansion,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator

__all__ = ["build_expand_router"]

_log = structlog.get_logger(__name__)

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)


def build_expand_router() -> APIRouter:
    """Construct the router with the one expand route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        response: Response,
        group: Annotated[uuid.UUID | Literal["unassigned"] | None, Query()] = None,
        parent: Annotated[uuid.UUID | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_EXPAND_NODES)] = DEFAULT_EXPAND_NODES,
        cursor: Annotated[str | None, Query(min_length=1, max_length=1024)] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyExpansion:
        """One page of the nodes inside a group or a node, with their edges."""
        if (group is None) == (parent is None):
            raise HTTPException(status_code=422, detail="name_either_group_or_parent")
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            expansion = await read_expansion(
                operator, group=group, parent_id=parent, limit=limit, cursor=cursor
            )
        except InvalidExpandCursorError as exc:
            raise HTTPException(status_code=400, detail="topology_cursor_invalid") from exc
        except PlaceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="topology_place_not_found") from exc
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_expand_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_expand_unavailable") from exc
        set_no_store(response)
        return expansion

    router.add_api_route(
        "/ui/topology/api/expand",
        _handler,
        methods=["GET"],
        name="ui_topology_expand",
        response_model=TopologyExpansion,
        responses={
            400: {"description": "The cursor was changed, or is for another group or node."},
            404: {"description": "The group or node is not in this tenant's live graph."},
            503: {"description": "The database cannot answer. Nothing is known."},
        },
    )
    return router
