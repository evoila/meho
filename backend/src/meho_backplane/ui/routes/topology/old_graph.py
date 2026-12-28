# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The address of the old graph, ``/ui/topology?view=graph``.

The graph is gone, and the estate map shows what it showed. Bookmarks, and links
in old messages of agents, still have its address, so it leads to the same thing
on the estate page:

=================================  =========================================
Old address                        Estate page
=================================  =========================================
``view=graph``                     the whole estate
``from=<name>``                    ``mode=impact``
``...&direction=dependencies``     ``mode=root-cause``
``from=<name>&to=<name>``          ``mode=path``
=================================  =========================================

``kind``, ``q``, ``drift`` and ``selected`` go along.

The old address names a node by name, the estate page by id. When a name fits no
live node that the caller may see, or more than one, they get the table with that
name in its filter. The read scope of a service login and the bound target view
count, by the same rule as in the table (:mod:`meho_backplane.topology.visibility`):
a node that they hide looks like one that never existed. An id in the old address
goes along unread, and the estate page checks it.

When the names cannot be looked up, the answer is 503 and leads nowhere.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

import sqlalchemy as sa
import structlog
from fastapi import HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import GraphNode
from meho_backplane.no_store import NO_STORE_HEADERS, set_no_store
from meho_backplane.topology.focus import MAX_FOCUS_HOPS
from meho_backplane.topology.focus_path import MAX_PATH_HOPS
from meho_backplane.topology.grouping import live_node_conditions
from meho_backplane.topology.visibility import NodeVisibility, read_node_visibility
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.routes.topology.read_access import UNREADABLE

__all__ = ["OldGraphAddress", "leave_old_graph"]

_log = structlog.get_logger(__name__)

_ESTATE: Final = "/ui/topology/estate"
_TABLE: Final = "/ui/topology"

#: The longest paths that the estate page offers.
_PATH_STEPS: Final = range(4, MAX_PATH_HOPS + 1, 4)


@dataclass(frozen=True, slots=True)
class OldGraphAddress:
    """What an address of the old graph asks for. The route has checked each value."""

    kind: str | None = None
    q: str | None = None
    drift: str | None = None
    selected: uuid.UUID | None = None
    from_name: str | None = None
    from_kind: str | None = None
    from_id: uuid.UUID | None = None
    to_name: str | None = None
    to_kind: str | None = None
    dependencies: bool = False
    depth: int | None = None
    max_hops: int | None = None


async def _find_node(
    db_session: AsyncSession,
    tenant_id: uuid.UUID,
    visibility: NodeVisibility,
    name: str,
    kind: str | None,
) -> uuid.UUID | None:
    """The one live node with this name that the caller may see.

    ``None`` when there is none or more than one. Hidden nodes do not count.
    """
    query = sa.select(GraphNode.id).where(
        *live_node_conditions(tenant_id), GraphNode.name == name, visibility.condition()
    )
    if kind:
        query = query.where(GraphNode.kind == kind)
    found = (await db_session.scalars(query.limit(2))).all()
    return found[0] if len(found) == 1 else None


async def _find_ends(
    db_session: AsyncSession, session_ctx: UISessionContext, old: OldGraphAddress
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The ids of the ``from`` node and the ``to`` node. A failed read raises."""
    start, end = old.from_id, None
    if not old.from_name or (start and not old.to_name):
        return start, end
    # The full login: a service login may have a read scope.
    visibility = await read_node_visibility(await lift_ui_operator(session_ctx))
    tenant_id = session_ctx.tenant_id
    if start is None:
        start = await _find_node(db_session, tenant_id, visibility, old.from_name, old.from_kind)
    if start is not None and old.to_name:
        end = await _find_node(db_session, tenant_id, visibility, old.to_name, old.to_kind)
    return start, end


def _address(path: str, wanted: Mapping[str, object]) -> str:
    """*path* with the values of *wanted* that are there."""
    query = urlencode({name: str(value) for name, value in wanted.items() if value})
    return f"{path}?{query}" if query else path


def _look_up(name: str, kind: str | None) -> str:
    """The table with the nodes that *name* can mean."""
    return _address(_TABLE, {"view": "table", "q": name, "kind": kind})


async def _new_address(
    db_session: AsyncSession, session_ctx: UISessionContext, old: OldGraphAddress
) -> str:
    kept = {"kind": old.kind, "q": old.q, "drift": old.drift, "selected": old.selected}
    if not old.from_name:
        return _address(_ESTATE, kept)
    start, end = await _find_ends(db_session, session_ctx, old)
    if start is None:
        return _look_up(old.from_name, old.from_kind)
    if not old.to_name:
        mode = "root-cause" if old.dependencies else "impact"
        hops = old.depth and min(old.depth, MAX_FOCUS_HOPS)
        return _address(_ESTATE, {"mode": mode, "focus": start, "hops": hops, **kept})
    if end is None:
        return _look_up(old.to_name, old.to_kind)
    longest = old.max_hops and next(steps for steps in _PATH_STEPS if steps >= old.max_hops)
    return _address(_ESTATE, {"mode": "path", "focus": start, "to": end, "hops": longest, **kept})


async def leave_old_graph(
    request: Request,
    db_session: AsyncSession,
    session_ctx: UISessionContext,
    old: OldGraphAddress,
) -> Response:
    """Send the person from the old graph to the same thing on the estate page.

    A page of the old graph that is still open in a browser asks for itself every
    30 seconds with htmx. htmx would put the whole estate page into a part of that
    page, so it gets ``HX-Redirect`` and opens the estate page instead.

    Answers 503 when a name cannot be looked up. The table would then say that
    there is no such node, and nobody knows that.
    """
    try:
        address = await _new_address(db_session, session_ctx, old)
    except UNREADABLE as exc:
        # The error text can hold the name, so only its class is logged.
        _log.warning(
            "ui_topology_old_graph_unavailable",
            tenant_id=str(session_ctx.tenant_id),
            error_class=type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="topology_old_graph_unavailable",
            headers=NO_STORE_HEADERS,
        ) from exc
    response: Response
    if request.headers.get("hx-request", "").lower() == "true":
        response = Response(
            status_code=status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": address}
        )
    else:
        response = RedirectResponse(address, status_code=status.HTTP_303_SEE_OTHER)
    set_no_store(response)
    return response
