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
live node of the tenant, or more than one, the person gets the table with that
name in its filter: it lists the nodes to choose from, or says that there is none.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

import sqlalchemy as sa
from fastapi import Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import GraphNode
from meho_backplane.no_store import set_no_store
from meho_backplane.topology.focus import MAX_FOCUS_HOPS
from meho_backplane.topology.focus_path import MAX_PATH_HOPS
from meho_backplane.topology.grouping import live_node_conditions

__all__ = ["OldGraphAddress", "leave_old_graph"]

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
    db_session: AsyncSession, tenant_id: uuid.UUID, name: str, kind: str | None
) -> uuid.UUID | None:
    """The one live node with this name, or ``None`` when there is none or more than one."""
    query = sa.select(GraphNode.id).where(*live_node_conditions(tenant_id), GraphNode.name == name)
    if kind:
        query = query.where(GraphNode.kind == kind)
    found = (await db_session.scalars(query.limit(2))).all()
    return found[0] if len(found) == 1 else None


def _address(path: str, wanted: Mapping[str, object]) -> str:
    """*path* with the values of *wanted* that are there."""
    query = urlencode({name: str(value) for name, value in wanted.items() if value})
    return f"{path}?{query}" if query else path


def _look_up(name: str, kind: str | None) -> str:
    """The table with the nodes that *name* can mean."""
    return _address(_TABLE, {"view": "table", "q": name, "kind": kind})


async def _new_address(db_session: AsyncSession, tenant_id: uuid.UUID, old: OldGraphAddress) -> str:
    kept = {"kind": old.kind, "q": old.q, "drift": old.drift, "selected": old.selected}
    if not old.from_name:
        return _address(_ESTATE, kept)
    start = old.from_id or await _find_node(db_session, tenant_id, old.from_name, old.from_kind)
    if start is None:
        return _look_up(old.from_name, old.from_kind)
    if not old.to_name:
        mode = "root-cause" if old.dependencies else "impact"
        hops = old.depth and min(old.depth, MAX_FOCUS_HOPS)
        return _address(_ESTATE, {"mode": mode, "focus": start, "hops": hops, **kept})
    end = await _find_node(db_session, tenant_id, old.to_name, old.to_kind)
    if end is None:
        return _look_up(old.to_name, old.to_kind)
    longest = old.max_hops and next(steps for steps in _PATH_STEPS if steps >= old.max_hops)
    return _address(_ESTATE, {"mode": "path", "focus": start, "to": end, "hops": longest, **kept})


async def leave_old_graph(
    request: Request, db_session: AsyncSession, tenant_id: uuid.UUID, old: OldGraphAddress
) -> Response:
    """Send the person from the old graph to the same thing on the estate page.

    A page of the old graph that is still open in a browser asks for itself every
    30 seconds with htmx. htmx would put the whole estate page into a part of that
    page, so it gets ``HX-Redirect`` and opens the estate page instead.
    """
    address = await _new_address(db_session, tenant_id, old)
    response: Response
    if request.headers.get("hx-request", "").lower() == "true":
        response = Response(
            status_code=status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": address}
        )
    else:
        response = RedirectResponse(address, status_code=status.HTTP_303_SEE_OTHER)
    set_no_store(response)
    return response
