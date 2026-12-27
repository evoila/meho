# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What MEHO knows about the links behind one line of the topology map.

A line on the map stands for one or more edges. It is either all edges between
two groups (:func:`read_links_between`) or a list of edges that a view named
(:func:`read_links`). For each edge the answer says what it means, which way it
points, who stated it, when MEHO last saw it, and why MEHO believes it.

**Replaced edges.** A map does not draw an edge that a person replaced with
another one. Here it is listed, marked as replaced and counted apart.

**Who sees what.** As in :mod:`~meho_backplane.topology.expand`: the bound view
of the targets and the read scope of a service login both apply. An edge with
an end the caller may not see is left out. When nothing is left,
:class:`LinksNotFoundError` is raised, the same for a hidden edge, one of
another tenant, and one that never existed.

**Fields.** The dataclasses below are the full list of what leaves MEHO. Of the
``properties`` of an edge only the reviewed keys that explain it are read: the
note and the address a person gave, and the identity that two nodes share.

A failed read raises. It never gives an empty or a shorter answer.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode
from meho_backplane.targets.caller_view import view_hides_rows
from meho_backplane.topology.evidence import (
    Freshness,
    RelationClass,
    classify_freshness,
    relation_class_for,
)
from meho_backplane.topology.expand import (
    GroupId,
    VisibleGroups,
    load_targets,
    read_one_snapshot,
    read_visible_groups,
    visible_node_conditions,
)
from meho_backplane.topology.grouping import (
    UNASSIGNED_LABEL,
    edge_not_replaced,
    is_replaced,
    live_edge_conditions,
    live_node_conditions,
    nodes_in_group,
)
from meho_backplane.topology.scheduler import REFRESH_INTERVAL_SECONDS
from meho_backplane.topology.stitch import STITCH_DISCOVERED_BY

__all__ = [
    "MAX_LISTED_LINKS",
    "LinkEnd",
    "LinkEvidence",
    "LinkList",
    "LinkOrigin",
    "LinksNotFoundError",
    "read_links",
    "read_links_between",
]

#: Most edges in one answer.
MAX_LISTED_LINKS: Final[int] = 100
#: Longest text from ``properties`` in an answer.
_MAX_TEXT: Final[int] = 2000

#: Who stated an edge: a person, a refresh of a target, or MEHO itself because
#: two nodes share an identity.
LinkOrigin = Literal["person", "discovery", "same_identity"]


class LinksNotFoundError(LookupError):
    """None of the edges is in the live graph that this caller may see."""


@dataclass(frozen=True, slots=True)
class LinkEnd:
    """One of the two nodes of an edge."""

    id: uuid.UUID
    kind: str
    name: str
    group_label: str


@dataclass(frozen=True, slots=True)
class LinkEvidence:
    """One edge, from ``start`` to ``end``, and why MEHO believes it."""

    id: uuid.UUID
    kind: str
    relation_class: RelationClass
    start: LinkEnd
    end: LinkEnd
    origin: LinkOrigin
    discovered_by: str | None  #: What reported it; ``None`` when a person stated it.
    first_seen: datetime
    last_seen: datetime
    freshness: Freshness
    replaced: bool  #: A person replaced it with another edge. No map draws it.
    conflicts: bool  #: Another edge between the same nodes says something else.
    note: str | None
    evidence_url: str | None  #: An ``http`` or ``https`` address, or ``None``.
    shared_identity: tuple[str, str] | None  #: Kind and value, e.g. ``("ip", "10.0.0.1")``.


@dataclass(frozen=True, slots=True)
class LinkList:
    """The edges behind one line. Those that a person replaced come last."""

    links: tuple[LinkEvidence, ...]
    link_count: int  #: Edges that are not replaced, also those that are not listed.
    replaced_count: int
    group_labels: tuple[str, str] | None  #: The two groups, when the line joins groups.

    @property
    def unlisted_count(self) -> int:
        """How many edges did not fit in ``links``."""
        return self.link_count + self.replaced_count - len(self.links)


async def read_links_between(operator: Operator, a: GroupId, b: GroupId) -> LinkList:
    """List the edges between the groups *a* and *b*, whichever way they point."""
    if a == b:
        raise ValueError("a line joins two different groups")
    ids = tuple(None if group == "unassigned" else group for group in (a, b))
    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        visible = await _read_visible(session, operator)
        if not all(visible.allows(target_id) for target_id in ids):
            raise LinksNotFoundError
        in_a, in_b = (nodes_in_group(operator.tenant_id, target_id) for target_id in ids)
        from_id, to_id = GraphEdge.from_node_id, GraphEdge.to_node_id
        return await _list_links(
            session,
            operator.tenant_id,
            visible,
            sa.or_(
                sa.and_(from_id.in_(in_a), to_id.in_(in_b)),
                sa.and_(from_id.in_(in_b), to_id.in_(in_a)),
            ),
            (_label(visible, ids[0]), _label(visible, ids[1])),
        )


async def read_links(operator: Operator, edge_ids: Collection[uuid.UUID]) -> LinkList:
    """List the edges *edge_ids*. One that is not there any more is left out."""
    if not 1 <= len(edge_ids) <= MAX_LISTED_LINKS:
        raise ValueError(f"name 1 to {MAX_LISTED_LINKS} edges")
    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        visible = await _read_visible(session, operator)
        return await _list_links(
            session, operator.tenant_id, visible, GraphEdge.id.in_(edge_ids), None
        )


async def _read_visible(session: AsyncSession, operator: Operator) -> VisibleGroups:
    limited = view_hides_rows()
    targets = await load_targets(session, operator.tenant_id, whole_rows=limited)
    return await read_visible_groups(operator, targets, limited=limited)


async def _list_links(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    visible: VisibleGroups,
    wanted: sa.ColumnElement[bool],
    group_labels: tuple[str, str] | None,
) -> LinkList:
    start, end = aliased(GraphNode), aliased(GraphNode)
    not_replaced = sa.case((edge_not_replaced(), 1), else_=0)
    columns = (
        GraphEdge.id,
        GraphEdge.kind,
        GraphEdge.source,
        GraphEdge.discovered_by,
        GraphEdge.properties,
        GraphEdge.first_seen,
        GraphEdge.last_seen,
        *_end_columns(start, "start"),
        *_end_columns(end, "end"),
        sa.func.count().over().label("all_count"),
        sa.func.sum(not_replaced).over().label("link_count"),
    )
    rows = (
        await session.execute(
            sa.select(*columns)
            .join(start, start.id == GraphEdge.from_node_id)
            .join(end, end.id == GraphEdge.to_node_id)
            .where(
                wanted,
                *live_edge_conditions(tenant_id, with_replaced=True),
                *live_node_conditions(tenant_id, start),
                *live_node_conditions(tenant_id, end),
                *visible_node_conditions(visible, start),
                *visible_node_conditions(visible, end),
            )
            .order_by(not_replaced.desc(), GraphEdge.kind, start.name, end.name, GraphEdge.id)
            .limit(MAX_LISTED_LINKS)
        )
    ).all()
    if not rows:
        raise LinksNotFoundError
    now = datetime.now(UTC)
    link_count = int(rows[0].link_count)
    return LinkList(
        links=tuple(_evidence(row, visible, now) for row in rows),
        link_count=link_count,
        replaced_count=rows[0].all_count - link_count,
        group_labels=group_labels,
    )


def _end_columns(
    node: type[GraphNode] | AliasedClass[GraphNode], name: str
) -> tuple[sa.Label[Any], ...]:
    return (
        node.id.label(f"{name}_id"),
        node.kind.label(f"{name}_kind"),
        node.name.label(f"{name}_name"),
        node.target_id.label(f"{name}_target_id"),
    )


def _evidence(row: Any, visible: VisibleGroups, now: datetime) -> LinkEvidence:
    properties: Mapping[str, Any] = row.properties or {}
    origin: LinkOrigin = "discovery"
    if row.source == "curated":
        origin = "person"
    elif row.discovered_by == STITCH_DISCOVERED_BY:
        origin = "same_identity"
    # SQLite gives times without a zone. All times in the database are UTC.
    first_seen, last_seen = (
        at if at.tzinfo else at.replace(tzinfo=UTC) for at in (row.first_seen, row.last_seen)
    )
    key, value = _text(properties, "stitched_by"), _text(properties, "matched_value")
    return LinkEvidence(
        id=row.id,
        kind=row.kind,
        relation_class=relation_class_for(row.kind) or "unknown",
        start=LinkEnd(
            row.start_id, row.start_kind, row.start_name, _label(visible, row.start_target_id)
        ),
        end=LinkEnd(row.end_id, row.end_kind, row.end_name, _label(visible, row.end_target_id)),
        origin=origin,
        discovered_by=row.discovered_by if origin == "discovery" else None,
        first_seen=first_seen,
        last_seen=last_seen,
        freshness=classify_freshness(
            row.source, last_seen, now=now, refresh_interval_seconds=REFRESH_INTERVAL_SECONDS
        ),
        replaced=is_replaced(properties),
        conflicts=bool(properties.get("conflicts_with")),
        note=_text(properties, "note") if origin == "person" else None,
        evidence_url=_web_address(properties) if origin == "person" else None,
        shared_identity=(key, value) if origin == "same_identity" and key and value else None,
    )


def _label(visible: VisibleGroups, target_id: uuid.UUID | None) -> str:
    return visible.labels.get(target_id, UNASSIGNED_LABEL) if target_id else UNASSIGNED_LABEL


def _text(properties: Mapping[str, Any], key: str) -> str | None:
    value = properties.get(key)
    return value.strip()[:_MAX_TEXT] or None if isinstance(value, str) else None


def _web_address(properties: Mapping[str, Any]) -> str | None:
    """The address a person gave, when a browser may open it as a link."""
    address = _text(properties, "evidence_url")
    if address is None:
        return None
    try:
        parts = urlsplit(address)
        # A name or password in the address would be shown to every operator.
        safe = parts.scheme in ("http", "https") and parts.hostname and parts.username is None
    except ValueError:
        return None
    return address if safe else None
