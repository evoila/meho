# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find a node of the topology graph and open the tree down to it, as JSON.

* ``GET /ui/topology/api/search?q=<text>`` -- the nodes that match, with the
  nodes each one is inside of.
* ``GET /ui/topology/api/branch?node=<node id>`` -- the branch down to one node.

The rules and the limits are in :mod:`meho_backplane.topology.search`. A node
that the caller may not see and one that never existed look the same: 404. When
the database cannot answer, both routes say 503, never an empty list.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.search import (
    DEFAULT_MATCHES,
    MAX_MATCHES,
    MAX_QUERY_LENGTH,
    InvalidSearchCursorError,
    InvalidSearchTextError,
    NodeNotVisibleError,
    TopologyBranch,
    TopologySearchPage,
    read_branch,
    search_topology,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator

__all__ = ["build_search_router"]

_log = structlog.get_logger(__name__)

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)

_UNAVAILABLE: dict[int | str, dict[str, Any]] = {
    503: {"description": "The database cannot answer. Nothing is known."}
}


@contextmanager
def _unavailable_as_503(session_ctx: UISessionContext) -> Iterator[None]:
    try:
        yield
    except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
        # The error text can hold the search text, so only its class is logged.
        _log.warning(
            "ui_topology_search_unavailable",
            tenant_id=str(session_ctx.tenant_id),
            error_class=type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="topology_search_unavailable") from exc


def build_search_router() -> APIRouter:
    """Construct the router with the search route and the branch route."""
    router = APIRouter(tags=["ui-topology"])

    async def _search(
        response: Response,
        q: Annotated[
            str,
            Query(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description="A name, IP, MAC, FQDN, UUID or node id, or a part of one.",
            ),
        ],
        limit: Annotated[int, Query(ge=1, le=MAX_MATCHES)] = DEFAULT_MATCHES,
        cursor: Annotated[
            uuid.UUID | None, Query(description="`next_cursor` of the page before.")
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologySearchPage:
        """The nodes of the whole estate that match a text, and where each one is."""
        with _unavailable_as_503(session_ctx):
            try:
                # The full login: a service login may have a read scope.
                operator = await lift_ui_operator(session_ctx)
                found = await search_topology(operator, q, limit=limit, cursor=cursor)
            except InvalidSearchTextError as exc:
                raise HTTPException(status_code=422, detail="topology_search_text") from exc
            except InvalidSearchCursorError as exc:
                raise HTTPException(status_code=400, detail="topology_cursor_invalid") from exc
        set_no_store(response)
        return found

    async def _branch(
        response: Response,
        node: Annotated[uuid.UUID, Query(description="The id of the node to open the tree to.")],
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyBranch:
        """The branch from the top of a group down to one node."""
        with _unavailable_as_503(session_ctx):
            try:
                operator = await lift_ui_operator(session_ctx)
                branch = await read_branch(operator, node)
            except NodeNotVisibleError as exc:
                raise HTTPException(status_code=404, detail="topology_node_not_found") from exc
        set_no_store(response)
        return branch

    router.add_api_route(
        "/ui/topology/api/search",
        _search,
        methods=["GET"],
        name="ui_topology_search",
        response_model=TopologySearchPage,
        responses={
            400: {"description": "The cursor is not a match of this search. Start again."},
            **_UNAVAILABLE,
        },
    )
    router.add_api_route(
        "/ui/topology/api/branch",
        _branch,
        methods=["GET"],
        name="ui_topology_branch",
        response_model=TopologyBranch,
        responses={
            404: {"description": "The node is not in the live graph this caller may see."},
            **_UNAVAILABLE,
        },
    )
    return router
