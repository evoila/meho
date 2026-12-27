# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Did the estate change since a map of it was drawn?

:func:`read_estate` gives the overview and a **structure mark** for it: a
short text that is the same as long as the same map would be drawn. A page
keeps the mark of the overview it shows. A later read with another mark says
that the page is out of date, but not what changed.

**What changes the mark.** A target, a node or a link that comes or goes, a
target with a new name or product, and a link between two nodes of one target.
Health, sensors and the time of the last read do not.

**What it cannot see.** The nodes and the links inside a target are not
compared one by one, because a page asks often. The mark holds their number
and the time the newest one was first seen. So a node that only got a new
name does not change it.

**Who sees what.** The mark is made of the overview of the caller, so it holds
only targets the caller may see. A change in a hidden target does not change it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode
from meho_backplane.topology.grouping import live_edge_conditions, live_node_conditions
from meho_backplane.topology.overview import UNASSIGNED, TopologyOverview, read_topology_overview

__all__ = ["Estate", "read_estate"]


@dataclass(frozen=True, slots=True)
class Estate:
    """One page of the overview, and the mark of its structure."""

    overview: TopologyOverview
    structure: str


async def read_estate(operator: Operator, *, cursor: str | None = None) -> Estate:
    """Read the targets after *cursor* as far as *operator* may see them.

    Raises like :func:`~meho_backplane.topology.overview.read_topology_overview`.
    """
    # First the inside, then the overview: a change between the two reads makes
    # the mark too old, never too new. The next read then has another mark.
    async with get_sessionmaker()() as session:
        nodes = await _newest_nodes(session, operator.tenant_id)
        links = await _links_inside(session, operator.tenant_id)
    overview = await read_topology_overview(
        operator,
        groups_cursor=cursor,
        # Links are sorted by their first group. Those before this page
        # cannot join two groups of this page.
        links_cursor=f"{cursor}.{UNASSIGNED}" if cursor is not None else None,
    )
    return Estate(overview=overview, structure=_mark(overview, nodes, links))


def _mark(
    overview: TopologyOverview,
    nodes: Mapping[str, str],
    links: Mapping[str, tuple[int, str]],
) -> str:
    drawn = {
        "targets": [
            [group.model_dump(mode="json"), nodes.get(str(group.id)), links.get(str(group.id))]
            for group in overview.groups.items
        ],
        "links": [link.model_dump(mode="json") for link in overview.links.items],
        # The page says how many there are on all pages.
        "counts": [overview.groups.total_count, overview.links.total_count],
    }
    return hashlib.sha256(json.dumps(drawn, sort_keys=True).encode()).hexdigest()[:32]


def _key(target_id: uuid.UUID | None) -> str:
    return UNASSIGNED if target_id is None else str(target_id)


def _time(value: datetime) -> str:
    """SQLite gives times without a zone; only the same or not the same counts."""
    return value.replace(tzinfo=None).isoformat()


async def _newest_nodes(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, str]:
    """Per target: when its newest live node was first seen."""
    rows = await session.execute(
        sa.select(GraphNode.target_id, sa.func.max(GraphNode.first_seen))
        .where(*live_node_conditions(tenant_id))
        .group_by(GraphNode.target_id)
    )
    return {_key(target_id): _time(newest) for target_id, newest in rows}


async def _links_inside(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, tuple[int, str]]:
    """Per target: how many live edges join two of its nodes, and the newest of them."""
    start, end = aliased(GraphNode), aliased(GraphNode)
    rows = await session.execute(
        sa.select(start.target_id, sa.func.count(), sa.func.max(GraphEdge.first_seen))
        .select_from(GraphEdge)
        .join(start, start.id == GraphEdge.from_node_id)
        .join(end, end.id == GraphEdge.to_node_id)
        .where(
            *live_edge_conditions(tenant_id),
            *live_node_conditions(tenant_id, start),
            *live_node_conditions(tenant_id, end),
            start.target_id.is_not_distinct_from(end.target_id),
        )
        .group_by(start.target_id)
    )
    return {_key(target_id): (count, _time(newest)) for target_id, count, newest in rows}
