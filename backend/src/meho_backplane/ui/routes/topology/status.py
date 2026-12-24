# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/status`` -- health and freshness as JSON, for polling.

A view names the nodes and groups it shows (``?node=<id>&group=<id>``, both
may repeat) and gets their status, plus the counts of the whole tenant. The
rules are in :mod:`meho_backplane.topology.estate_status`.

The limits keep the answer small and the URL under the 8 kB that a common
proxy accepts. A call over a limit gets 422; nothing is cut off silently. A
view with more nodes on screen sends more calls.

An id of another tenant and an id that never existed look the same: both are
in ``missing_nodes`` / ``missing_groups``. When the database cannot answer,
the route says 503, never a status with zero counts.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.topology.estate_status import TopologyStatus, read_topology_status
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator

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
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyStatus:
        """Health, discovery freshness and sensor gaps of the tenant and the named nodes."""
        try:
            status = await read_topology_status(
                session_ctx.tenant_id, node_ids=node, group_ids=group
            )
        except (SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_status_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_status_unavailable") from exc
        set_no_store(response)
        return status

    router.add_api_route(
        "/ui/topology/api/status",
        _handler,
        methods=["GET"],
        name="ui_topology_status",
        response_model=TopologyStatus,
        responses={503: {"description": "The database cannot answer. No status is known."}},
    )
    return router
