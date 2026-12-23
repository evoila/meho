# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/focus`` -- the graph around one node, as JSON.

``?node=<node id>&mode=blast_radius`` asks what depends on the node,
``&mode=dependencies`` what the node depends on. ``&direction=`` names the side
itself, or ``both``. The rules and the limits are in
:mod:`meho_backplane.topology.focus`.

A node of another tenant and one that never existed look the same: 404. When
the database cannot answer, the route says 503, never an empty graph.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import StringConstraints
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.db.models.topology import (
    KIND_SLUG_MAX_LENGTH,
    KIND_SLUG_MIN_LENGTH,
    KIND_SLUG_PATTERN,
)
from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.focus import (
    DEFAULT_FOCUS_HOPS,
    MAX_FOCUS_HOPS,
    FocusDirection,
    FocusMode,
    FocusNodeNotFoundError,
    TopologyFocus,
    read_focus,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator

__all__ = ["build_focus_router"]

_log = structlog.get_logger(__name__)

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)

_MAX_RELATIONS = 20

_EdgeKind = Annotated[
    str,
    StringConstraints(
        pattern=KIND_SLUG_PATTERN,
        min_length=KIND_SLUG_MIN_LENGTH,
        max_length=KIND_SLUG_MAX_LENGTH,
    ),
]


def build_focus_router() -> APIRouter:
    """Construct the router with the one focus route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        response: Response,
        node: Annotated[uuid.UUID, Query(description="Id of the node to start at.")],
        mode: Annotated[
            FocusMode,
            Query(description="`blast_radius` looks downstream, `dependencies` upstream."),
        ],
        direction: Annotated[
            FocusDirection | None,
            Query(description="Names the side itself, whatever the mode."),
        ] = None,
        hops: Annotated[int, Query(ge=1, le=MAX_FOCUS_HOPS)] = DEFAULT_FOCUS_HOPS,
        relation: Annotated[
            list[_EdgeKind] | None,
            Query(
                min_length=1,
                max_length=_MAX_RELATIONS,
                description="Follow only edges of this kind. Repeat it for more kinds.",
            ),
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyFocus:
        """What a node depends on, what depends on it, and why."""
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            focus = await read_focus(
                operator,
                node,
                mode=mode,
                direction=direction,
                hops=hops,
                relations=relation,
            )
        except FocusNodeNotFoundError as exc:
            raise HTTPException(status_code=404, detail="topology_node_not_found") from exc
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_focus_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_focus_unavailable") from exc
        set_no_store(response)
        return focus

    router.add_api_route(
        "/ui/topology/api/focus",
        _handler,
        methods=["GET"],
        name="ui_topology_focus",
        response_model=TopologyFocus,
        responses={
            404: {"description": "The node is not in this tenant's live graph."},
            503: {"description": "The database cannot answer. Nothing is known."},
        },
    )
    return router
