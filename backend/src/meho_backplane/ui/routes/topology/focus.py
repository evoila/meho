# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/focus`` -- one part of the graph, as JSON.

``mode`` is the question, and each has its own parameters and its own answer:

* ``blast_radius`` and ``dependencies`` with ``node=<node id>``: what depends on
  the node, or what it depends on. ``direction=`` names the side itself, or
  ``both``. See :mod:`meho_backplane.topology.focus`.
* ``path`` with ``node=<node id>&to=<node id>``: how the two are connected. See
  :mod:`meho_backplane.topology.focus_path`.
* ``unhealthy``: every node with a failure, and what it is on. See
  :mod:`meho_backplane.topology.focus_unhealthy`.

A parameter that the mode does not use gets 422, so a wrong call never looks
like an answer. A node of another tenant and one that never existed look the
same: 404. When the database cannot answer, the route says 503, never an empty
graph; ``topology_health_unavailable`` says that the sensor health is what
could not be read.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.auth.operator import Operator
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
    FocusNodeNotFoundError,
    TopologyFocus,
    read_focus,
)
from meho_backplane.topology.focus_path import (
    DEFAULT_PATH_HOPS,
    MAX_PATH_HOPS,
    FocusPath,
    read_path,
)
from meho_backplane.topology.focus_unhealthy import (
    FocusUnhealthy,
    TopologyHealthUnavailableError,
    read_unhealthy,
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

#: :data:`~meho_backplane.topology.focus.FocusMode` and the two modes with their own answer.
_Mode = Literal["blast_radius", "dependencies", "path", "unhealthy"]
_FocusAnswer = Annotated[TopologyFocus | FocusPath | FocusUnhealthy, Field(discriminator="mode")]

_AROUND_ONE_NODE: Final = frozenset({"node", "direction", "hops", "relation"})
#: The parameters each mode reads, without ``mode`` itself.
_PARAMETERS: Final[dict[_Mode, frozenset[str]]] = {
    "blast_radius": _AROUND_ONE_NODE,
    "dependencies": _AROUND_ONE_NODE,
    "path": frozenset({"node", "to", "max_hops", "relation"}),
    "unhealthy": frozenset(),
}
_ALL_PARAMETERS: Final = frozenset().union(*_PARAMETERS.values())


def _refuse_unused(request: Request, mode: _Mode) -> None:
    """422 when the call has a parameter that *mode* does not read."""
    unused = (_ALL_PARAMETERS - _PARAMETERS[mode]).intersection(request.query_params)
    if unused:
        raise HTTPException(422, detail=f"mode={mode} does not use: {', '.join(sorted(unused))}")


def _needed(mode: _Mode, name: str, value: uuid.UUID | None) -> uuid.UUID:
    if value is None:
        raise HTTPException(422, detail=f"mode={mode} needs: {name}")
    return value


async def _read(
    operator: Operator,
    mode: _Mode,
    *,
    node: uuid.UUID | None,
    to: uuid.UUID | None,
    direction: FocusDirection | None,
    hops: int,
    max_hops: int,
    relation: list[str] | None,
) -> TopologyFocus | FocusPath | FocusUnhealthy:
    if mode == "unhealthy":
        return await read_unhealthy(operator)
    if mode == "path":
        return await read_path(
            operator,
            _needed(mode, "node", node),
            _needed(mode, "to", to),
            max_hops=max_hops,
            relations=relation,
        )
    return await read_focus(
        operator,
        _needed(mode, "node", node),
        mode=mode,
        direction=direction,
        hops=hops,
        relations=relation,
    )


def build_focus_router() -> APIRouter:
    """Construct the router with the one focus route."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        request: Request,
        response: Response,
        mode: Annotated[
            _Mode,
            Query(
                description="`blast_radius` looks downstream of `node`, `dependencies` "
                "upstream. `path` connects `node` and `to`. `unhealthy` takes no other "
                "parameter."
            ),
        ],
        node: Annotated[
            uuid.UUID | None,
            Query(description="Id of the node to start at. Every mode but `unhealthy` needs it."),
        ] = None,
        to: Annotated[
            uuid.UUID | None,
            Query(description="Id of the node at the other end. Only for `path`, which needs it."),
        ] = None,
        direction: Annotated[
            FocusDirection | None,
            Query(description="Names the side itself, whatever the mode. Not for `path`."),
        ] = None,
        hops: Annotated[
            int, Query(ge=1, le=MAX_FOCUS_HOPS, description="Not for `path`.")
        ] = DEFAULT_FOCUS_HOPS,
        max_hops: Annotated[
            int, Query(ge=1, le=MAX_PATH_HOPS, description="The longest path. Only for `path`.")
        ] = DEFAULT_PATH_HOPS,
        relation: Annotated[
            list[_EdgeKind] | None,
            Query(
                min_length=1,
                max_length=_MAX_RELATIONS,
                description="Follow only edges of this kind. Repeat it for more kinds.",
            ),
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> TopologyFocus | FocusPath | FocusUnhealthy:
        """The part of the graph around a node, between two nodes, or where something fails."""
        _refuse_unused(request, mode)
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            answer = await _read(
                operator,
                mode,
                node=node,
                to=to,
                direction=direction,
                hops=hops,
                max_hops=max_hops,
                relation=relation,
            )
        except FocusNodeNotFoundError as exc:
            raise HTTPException(status_code=404, detail="topology_node_not_found") from exc
        except (
            NoTargetViewError,
            TopologyHealthUnavailableError,
            SQLAlchemyError,
            OSError,
        ) as exc:
            _log.warning(
                "ui_topology_focus_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                mode=mode,
                error_class=type(exc.__cause__ or exc).__name__,
            )
            what = "health" if isinstance(exc, TopologyHealthUnavailableError) else "focus"
            raise HTTPException(status_code=503, detail=f"topology_{what}_unavailable") from exc
        set_no_store(response)
        return answer

    router.add_api_route(
        "/ui/topology/api/focus",
        _handler,
        methods=["GET"],
        name="ui_topology_focus",
        response_model=_FocusAnswer,
        responses={
            404: {"description": "A node is not in this tenant's live graph."},
            503: {"description": "The database cannot answer. Nothing is known."},
        },
    )
    return router
