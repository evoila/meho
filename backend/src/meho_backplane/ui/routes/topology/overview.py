# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/overview`` -- totals of the whole estate as JSON.

The map draws at most 500 nodes; this answer counts all of them. The rules
are in :mod:`meho_backplane.topology.overview`. Only the fields of
:class:`~meho_backplane.topology.overview.TopologyOverview` leave MEHO: no
node or edge properties, no address and no secret reference of a target.

When the database cannot answer, the route says 503, never zero counts.
"""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.topology.overview import (
    GROUPS_CURSOR_PATTERN,
    LINKS_CURSOR_PATTERN,
    TopologyOverview,
    read_topology_overview,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator

__all__ = ["build_overview_router"]

_log = structlog.get_logger(__name__)

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)


def build_overview_router() -> APIRouter:
    """Construct the router with the one overview route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        response: Response,
        groups_cursor: Annotated[
            str | None,
            Query(
                pattern=GROUPS_CURSOR_PATTERN,
                description="`groups.next_cursor` of the answer before.",
            ),
        ] = None,
        links_cursor: Annotated[
            str | None,
            Query(
                pattern=LINKS_CURSOR_PATTERN,
                description="`links.next_cursor` of the answer before.",
            ),
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyOverview:
        """Exact totals per target, and the links between targets."""
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            overview = await read_topology_overview(
                operator, groups_cursor=groups_cursor, links_cursor=links_cursor
            )
        except (SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_overview_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_overview_unavailable") from exc
        set_no_store(response)
        return overview

    router.add_api_route(
        "/ui/topology/api/overview",
        _handler,
        methods=["GET"],
        name="ui_topology_overview",
        response_model=TopologyOverview,
        responses={503: {"description": "The database cannot answer. No total is known."}},
    )
    return router
