# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/status`` -- health and freshness as JSON, for polling.

A view names the nodes and groups it shows (``?node=<id>&group=<id>``, both
may repeat) and gets their status, plus the counts of the whole tenant. The
rules are in :mod:`meho_backplane.topology.estate_status`.

``?structure=true`` also gives the structure mark of the estate as the caller
may see it (:mod:`meho_backplane.topology.structure`). The estate page keeps
the mark it was made with. When the two differ, the map on the screen is out of
date. ``?cursor=`` is the cursor of that page.

The limits keep the answer small and the URL under the 8 kB that a common
proxy accepts. A call over a limit gets 422; nothing is cut off silently. A
view with more nodes on screen sends more calls.

The numbers and the names are about what the caller may see
(:mod:`meho_backplane.topology.visibility`). An id that the caller may not see,
an id of another tenant and an id that never existed look the same: all are in
``missing_nodes`` / ``missing_groups``. When the database cannot answer,
the route says 503, never a status with zero counts.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.estate_status import TopologyStatus, read_topology_status
from meho_backplane.topology.overview import GROUPS_CURSOR_PATTERN
from meho_backplane.topology.structure import read_estate
from meho_backplane.topology.visibility import read_node_visibility
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator

__all__ = ["MAX_STATUS_GROUPS", "MAX_STATUS_NODES", "build_status_router"]

_log = structlog.get_logger(__name__)

#: Most nodes and groups one call may name.
MAX_STATUS_NODES: Final[int] = 100
MAX_STATUS_GROUPS: Final[int] = 50

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)


def build_status_router() -> APIRouter:
    """Construct the router with the one status route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        response: Response,
        node: Annotated[list[uuid.UUID], Query(default_factory=list, max_length=MAX_STATUS_NODES)],
        group: Annotated[
            list[uuid.UUID | Literal["unassigned"]],
            Query(default_factory=list, max_length=MAX_STATUS_GROUPS),
        ],
        structure: Annotated[
            bool, Query(description="Also give the structure mark of the estate page.")
        ] = False,
        cursor: Annotated[
            str | None,
            Query(
                pattern=GROUPS_CURSOR_PATTERN,
                description="The cursor of the estate page. Only for the structure mark.",
            ),
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyStatus:
        """Health, freshness and sensor gaps of what the caller may see, and of the named nodes."""
        mark: str | None = None
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            if structure:
                mark = (await read_estate(operator, cursor=cursor)).structure
            status = await read_topology_status(
                operator.tenant_id,
                visibility=await read_node_visibility(operator),
                node_ids=node,
                group_ids=group,
            )
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_status_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_status_unavailable") from exc
        set_no_store(response)
        return status.model_copy(update={"structure": mark})

    router.add_api_route(
        "/ui/topology/api/status",
        _handler,
        methods=["GET"],
        name="ui_topology_status",
        response_model=TopologyStatus,
        responses={503: {"description": "The database cannot answer. No status is known."}},
    )
    return router
