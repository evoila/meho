# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The path overlay of the graph page: ``/ui/topology?view=graph&from=A&to=B``.

This URL names its two nodes by name, and links to it are in use, so it stays
as it is. :func:`fetch_path_subgraph` finds the two nodes by name. The search is
:func:`~meho_backplane.topology.focus_path.find_shortest_path`, the same as for
``GET /ui/topology/api/focus?mode=path``, which takes node ids.

**One difference is on purpose.** The overlay also walks nodes and edges that
the latest refresh no longer reported, as
:func:`~meho_backplane.topology.query.find_path` does. The JSON route walks live
rows only.

The tenant is checked on the edge and on every node the search comes to.
``legacy:`` nodes and edges that an operator replaced are never walked.
"""

from __future__ import annotations

import time
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import GraphEdge, GraphNode
from meho_backplane.topology.focus import FOCUS_TIME_BUDGET_MS
from meho_backplane.topology.focus_path import PathNode, find_shortest_path
from meho_backplane.topology.identity_mode import NOT_LEGACY_SCOPE
from meho_backplane.ui.routes.topology.queries import (
    DEFAULT_PATH_MAX_HOPS,
    PathSubgraphResult,
    SubgraphEdgeRow,
    SubgraphNodeRow,
    resolve_anchor,
)

__all__ = ["fetch_path_subgraph"]


async def fetch_path_subgraph(
    db_session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    from_name: str,
    to_name: str,
    from_kind: str | None = None,
    to_kind: str | None = None,
    max_hops: int = DEFAULT_PATH_MAX_HOPS,
) -> PathSubgraphResult:
    """The shortest path from ``from_name`` to ``to_name``, edges read both ways.

    The result holds only the path itself. Without a path ``total_hops`` is
    ``None``; then ``limit_reason`` is ``None`` when the two are not connected,
    and names the limit when the search stopped before it could tell.

    Raises:
        meho_backplane.ui.routes.topology.queries.NodeNotFoundError:
            either name is not a node of this tenant.
        meho_backplane.ui.routes.topology.queries.AmbiguousNodeError:
            either name fits more than one node of the tenant.
    """
    source = await resolve_anchor(db_session, tenant_id=tenant_id, name=from_name, kind=from_kind)
    target = await resolve_anchor(db_session, tenant_id=tenant_id, name=to_name, kind=to_kind)
    superseded_by = GraphEdge.properties["superseded_by"].as_string()
    search = await find_shortest_path(
        db_session,
        PathNode(source.id, source.kind, source.name, source.target_id),
        PathNode(target.id, target.kind, target.name, target.target_id),
        max_hops=max_hops,
        node_conditions=(GraphNode.tenant_id == tenant_id, NOT_LEGACY_SCOPE),
        edge_conditions=(
            GraphEdge.tenant_id == tenant_id,
            sa.func.coalesce(superseded_by, "") == "",
        ),
        deadline=time.monotonic() + FOCUS_TIME_BUDGET_MS / 1000,
    )
    return PathSubgraphResult(
        path_node_ids=tuple(node.id for node in search.nodes),
        nodes=[SubgraphNodeRow(id=n.id, kind=n.kind, name=n.name) for n in search.nodes],
        edges=[
            SubgraphEdgeRow(
                id=edge.id,
                kind=edge.kind,
                source=edge.source,
                from_id=edge.from_node_id,
                to_id=edge.to_node_id,
            )
            for edge in search.edges
        ],
        highlighted_edge_ids=frozenset(edge.id for edge in search.edges),
        total_hops=len(search.edges) if search.status == "found" else None,
        truncated=False,
        limit_reason=search.limit_reason,
    )
