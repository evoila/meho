# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find a node anywhere in the estate, and open the tree down to it.

A page of :mod:`~meho_backplane.topology.expand` lists at most 250 nodes. In a
target with 10,000 machines, an operator cannot page to the one they want.

* :func:`search_topology` finds nodes by text and says where each one is: its
  group, and the nodes it is inside of.
* :func:`read_branch` takes the id of one node and gives the branch from the
  top of its group down to it. A view can put each step in the tree without
  reading the pages before it, and then open any step with
  :func:`~meho_backplane.topology.expand.read_expansion`. The nodes beside the
  branch are not read or counted: there can be 10,000 of them.

**What is searched.** The name, the canonical identities (IP, MAC, FQDN, BIOS
UUID ...) and the id of a node, as far as
:func:`~meho_backplane.topology.explore.search_nodes` does, and in its order:
exact match, name that contains the text, identity that contains it. The
``properties`` are not searched. They can hold a value that should not be
there, and a search that finds it would tell the caller that it is.

**Bounded.** The database finds, sorts and counts. MEHO reads one page of
matches and what is above them, never all candidates.

**Pages.** The order is match, name, id. The cursor is the id of the last
match. A node keeps its name and id, so nothing is listed twice. ``complete``
is false when more matches follow.

**Who sees what.** The bound view of the targets and the read scope of a
service login both apply. A node of a hidden target is not found and not
counted, and its id gets the answer of an id that does not exist.

**Fields.** The models below are the full list of what leaves MEHO.

A failed read raises. It never gives an empty or a shorter answer.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, GraphNodeIdentity, Target
from meho_backplane.operations.card_reads import one_request
from meho_backplane.operations.service_read_scopes import read_scope_denial
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows
from meho_backplane.topology.expand import GroupId, read_one_snapshot
from meho_backplane.topology.explore import exact_identity_condition
from meho_backplane.topology.grouping import (
    UNASSIGNED_LABEL,
    ParentState,
    TreeNode,
    TreePart,
    live_node_conditions,
    load_target_labels,
    load_tree_part,
)

__all__ = [
    "DEFAULT_MATCHES",
    "MAX_BRANCH",
    "MAX_MATCHES",
    "MAX_QUERY_LENGTH",
    "BranchStep",
    "InvalidSearchCursorError",
    "InvalidSearchTextError",
    "NodeNotVisibleError",
    "SearchAncestor",
    "SearchMatch",
    "TopologyBranch",
    "TopologySearchPage",
    "read_branch",
    "search_topology",
]

DEFAULT_MATCHES: Final[int] = 25
#: Most matches on one page, whatever the caller asks for.
MAX_MATCHES: Final[int] = 100
#: An identity has at most 255 characters.
MAX_QUERY_LENGTH: Final[int] = 255
#: Most nodes above one node in an answer. Real estates nest a few levels.
MAX_BRANCH: Final[int] = 50

#: How a node matches, best first.
MatchedOn = Literal["exact", "name", "identity"]
_MATCHED_ON: Final[tuple[MatchedOn, ...]] = ("exact", "name", "identity")


class InvalidSearchTextError(ValueError):
    """The text is blank, too long, or has a character the database cannot hold."""


class InvalidSearchCursorError(ValueError):
    """The cursor is not a match of this search. Start again."""


class NodeNotVisibleError(LookupError):
    """The node is not in the live graph that this caller may see."""


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SearchAncestor(_Answer):
    """A node that a match is inside of."""

    id: uuid.UUID
    kind: str
    name: str


class SearchMatch(_Answer):
    """One node that matches, and where it is in the tree."""

    id: uuid.UUID
    kind: str
    name: str
    matched_on: MatchedOn = Field(
        description="`exact` is the whole name, identity or id. `name` and `identity` "
        "contain the text."
    )
    group: GroupId
    group_label: str
    parent_state: ParentState = Field(description="Why the node is where it is in the tree.")
    ancestors: list[SearchAncestor] = Field(
        description="The nodes it is inside of, outermost first. Empty at the top of the group."
    )
    ancestors_complete: bool = Field(
        description="False when it is nested so deep that the outermost ones were left out."
    )


class TopologySearchPage(_Answer):
    """One page of the nodes that match, best match first."""

    matches: list[SearchMatch]
    returned_count: int
    total_count: int = Field(description="Matches on all pages together. Exact.")
    complete: bool = Field(description="False when more matches follow this page.")
    limit_reason: Literal["page_limit"] | None = Field(description="Why `complete` is false.")
    next_cursor: uuid.UUID | None = Field(
        description="Gets the next page of the same search. Null when complete."
    )


class BranchStep(_Answer):
    """One node on the way down to the wanted one."""

    id: uuid.UUID
    kind: str
    name: str
    parent_state: ParentState = Field(description="Why the node is where it is in the tree.")


class TopologyBranch(_Answer):
    """The way from the top of a group down to one node."""

    node_id: uuid.UUID
    group: GroupId
    group_label: str
    branch: list[BranchStep] = Field(
        description="Outermost first; the last one is the node itself. Each is directly inside "
        "the one before it. Open a step to list the other nodes in it."
    )
    branch_complete: bool = Field(
        description="False when it is nested so deep that the outermost ones were left out."
    )


@dataclass(frozen=True, slots=True)
class _Visible:
    """Which nodes a caller with a limit may see."""

    target_ids: Sequence[uuid.UUID]
    unassigned: bool

    def condition(self, tenant_id: uuid.UUID) -> sa.ColumnElement[bool]:
        seen: sa.ColumnElement[bool] = GraphNode.target_id.in_(self.target_ids)
        if self.unassigned:
            of_tenant = sa.select(Target.id).where(Target.tenant_id == tenant_id)
            seen = sa.or_(
                seen, GraphNode.target_id.is_(None), GraphNode.target_id.not_in(of_tenant)
            )
        return seen


async def search_topology(
    operator: Operator,
    query: str,
    *,
    limit: int = DEFAULT_MATCHES,
    cursor: uuid.UUID | None = None,
) -> TopologySearchPage:
    """Find the nodes that match *query*, one page at a time.

    Raises :class:`InvalidSearchTextError` for a text that cannot match, and
    :class:`InvalidSearchCursorError` for a *cursor* that is not a match.
    """
    text = query.strip()
    if not text or len(text) > MAX_QUERY_LENGTH or "\x00" in text:
        raise InvalidSearchTextError
    if not 1 <= limit <= MAX_MATCHES:
        raise ValueError(f"limit must be 1 to {MAX_MATCHES}")
    tenant_id = operator.tenant_id
    seen = await _seen_by(operator)
    rank = _rank(tenant_id, text)

    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        labels = await load_target_labels(session, tenant_id)
        found = (
            sa.select(GraphNode.id, GraphNode.name, rank.label("rank"))
            .where(*live_node_conditions(tenant_id), *seen, rank.is_not(None))
            .subquery()
        )
        total = await session.scalar(sa.select(sa.func.count()).select_from(found))
        page = sa.select(found.c.id, found.c.rank).order_by(found.c.rank, found.c.name, found.c.id)
        if cursor is not None:
            last = (
                await session.execute(
                    sa.select(GraphNode.name, rank.label("rank")).where(
                        GraphNode.tenant_id == tenant_id, GraphNode.id == cursor, *seen
                    )
                )
            ).one_or_none()
            if last is None or last.rank is None:
                raise InvalidSearchCursorError
            page = page.where(
                sa.or_(
                    found.c.rank > last.rank,
                    sa.and_(found.c.rank == last.rank, found.c.name > last.name),
                    sa.and_(
                        found.c.rank == last.rank, found.c.name == last.name, found.c.id > cursor
                    ),
                )
            )
        rows = (await session.execute(page.limit(limit + 1))).all()
        more, rows = len(rows) > limit, rows[:limit]
        tree = await _tree_of(session, tenant_id, labels, [row.id for row in rows])

    return TopologySearchPage(
        matches=[_match(tree, row.id, _MATCHED_ON[row.rank], labels) for row in rows],
        returned_count=len(rows),
        total_count=total or 0,
        complete=not more,
        limit_reason="page_limit" if more else None,
        next_cursor=rows[-1].id if more else None,
    )


async def read_branch(operator: Operator, node_id: uuid.UUID) -> TopologyBranch:
    """Give the branch from the top of the group down to *node_id*.

    Raises :class:`NodeNotVisibleError` when the node is not live, is another
    tenant's, or is on a target the caller may not see.
    """
    tenant_id = operator.tenant_id
    seen = await _seen_by(operator)
    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        labels = await load_target_labels(session, tenant_id)
        itself = sa.select(GraphNode.id).where(GraphNode.id == node_id, *seen)
        tree = await load_tree_part(session, tenant_id, labels, itself)
        if node_id not in tree.nodes:
            raise NodeNotVisibleError
    above, complete = _above(tree, node_id)
    node = tree.nodes[node_id]
    group, label = _group(node, labels)
    return TopologyBranch(
        node_id=node_id,
        group=group,
        group_label=label,
        branch=[
            BranchStep(id=step.id, kind=step.kind, name=step.name, parent_state=step.parent_state)
            for step in (*above, node)
        ],
        branch_complete=complete,
    )


async def _seen_by(operator: Operator) -> list[sa.ColumnElement[bool]]:
    """What limits the nodes to those *operator* may see. Empty for no limit.

    Closes its own session first, so one call never holds two connections.
    """
    limited = view_hides_rows()
    if not limited and operator.principal_kind is not PrincipalKind.SERVICE:
        return []
    async with get_sessionmaker()() as session:
        targets = (
            await session.scalars(sa.select(Target).where(Target.tenant_id == operator.tenant_id))
        ).all()
    in_view = await rows_in_view(targets)
    with one_request():  # the scope is read once
        visible = _Visible(
            target_ids=[
                target.id
                for target in in_view
                if await read_scope_denial(operator=operator, target=target) is None
            ],
            unassigned=not limited
            and await read_scope_denial(operator=operator, target=None) is None,
        )
    return [visible.condition(operator.tenant_id)]


def _rank(tenant_id: uuid.UUID, text: str) -> sa.ColumnElement[int | None]:
    """Place in :data:`_MATCHED_ON` of the best match of a node, or null for none."""
    identities = sa.select(GraphNodeIdentity.node_id).where(
        GraphNodeIdentity.tenant_id == tenant_id
    )
    exact = [sa.func.lower(GraphNode.name) == sa.func.lower(text)]
    if (is_identity := exact_identity_condition(text)) is not None:
        exact.append(GraphNode.id.in_(identities.where(is_identity)))
    with contextlib.suppress(ValueError):
        exact.append(GraphNode.id == uuid.UUID(text))
    return sa.case(
        (sa.or_(*exact), 0),
        (GraphNode.name.icontains(text, autoescape=True), 1),
        (
            GraphNode.id.in_(
                identities.where(GraphNodeIdentity.key_value.icontains(text, autoescape=True))
            ),
            2,
        ),
        else_=None,
    )


async def _tree_of(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    labels: dict[uuid.UUID, str],
    node_ids: Sequence[uuid.UUID],
) -> TreePart:
    if not node_ids:
        return TreePart(nodes={}, children={}, other_containment=())
    return await load_tree_part(
        session, tenant_id, labels, sa.select(GraphNode.id).where(GraphNode.id.in_(node_ids))
    )


def _above(tree: TreePart, node_id: uuid.UUID) -> tuple[list[TreeNode], bool]:
    """The nodes *node_id* is inside of, outermost first, and whether that is all.

    At most :data:`MAX_BRANCH`, the nearest ones. Places have no loop.
    """
    above: list[TreeNode] = []
    parent_id = tree.nodes[node_id].place.node_id
    while parent_id is not None and len(above) < MAX_BRANCH:
        above.append(tree.nodes[parent_id])
        parent_id = tree.nodes[parent_id].place.node_id
    return above[::-1], parent_id is None


def _group(node: TreeNode, labels: dict[uuid.UUID, str]) -> tuple[GroupId, str]:
    target_id = node.place.target_id
    return ("unassigned", UNASSIGNED_LABEL) if target_id is None else (target_id, labels[target_id])


def _match(
    tree: TreePart, node_id: uuid.UUID, matched_on: MatchedOn, labels: dict[uuid.UUID, str]
) -> SearchMatch:
    node = tree.nodes[node_id]
    above, complete = _above(tree, node_id)
    group, label = _group(node, labels)
    return SearchMatch(
        id=node.id,
        kind=node.kind,
        name=node.name,
        matched_on=matched_on,
        group=group,
        group_label=label,
        parent_state=node.parent_state,
        ancestors=[SearchAncestor(id=up.id, kind=up.kind, name=up.name) for up in above],
        ancestors_complete=complete,
    )
