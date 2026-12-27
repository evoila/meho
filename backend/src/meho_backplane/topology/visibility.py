# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Which topology nodes one caller may see, for a read that lists nodes by row.

Two things can hide a target, and both count:

* the bound target view (:mod:`meho_backplane.targets.caller_view`);
* the read scope of a service login
  (:mod:`meho_backplane.operations.service_read_scopes`).

A node of a hidden target is hidden. A node without a target is hidden when
the bound view hides targets, or when the read scope has no "no target" entry.
A node whose ``target_id`` names no target of the tenant is on no visible
target, so a caller with a limit never sees it. A stored read scope is a limit,
also when it covers every target of today. A service login without one has no
limit.

:func:`~meho_backplane.topology.query.list_nodes` needs a
:class:`NodeVisibility`, so a new caller cannot forget the question. Code that
reads for MEHO itself says so with :data:`EVERY_NODE`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

import sqlalchemy as sa
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, Target
from meho_backplane.operations.service_read_scopes import split_by_read_scope
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows

__all__ = ["EVERY_NODE", "NodeVisibility", "read_node_visibility"]


@dataclass(frozen=True, slots=True)
class NodeVisibility:
    """The nodes of the tenant that a caller may see."""

    #: The visible targets. ``None`` when nothing limits the caller.
    target_ids: frozenset[uuid.UUID] | None
    #: Whether nodes without a target are visible.
    unassigned: bool

    @property
    def hides_nodes(self) -> bool:
        """Whether :meth:`condition` can leave out a node.

        True for every caller with a limit, also when it covers every target:
        a node can name a target that is gone.
        """
        return self.target_ids is not None

    def condition(
        self, node: type[GraphNode] | AliasedClass[GraphNode] = GraphNode
    ) -> sa.ColumnElement[bool]:
        """The ``WHERE`` part that keeps the visible rows of *node*.

        It does not check the tenant: the statement must do that too.
        """
        if self.target_ids is None:
            return sa.true()
        on_visible_target = node.target_id.in_(self.target_ids)
        if self.unassigned:
            return sa.or_(node.target_id.is_(None), on_visible_target)
        return on_visible_target


#: For a caller that nothing limits.
EVERY_NODE: Final = NodeVisibility(target_ids=None, unassigned=True)


async def read_node_visibility(operator: Operator) -> NodeVisibility:
    """What *operator* may see under the bound target view.

    Closes its own session before it reads the scope, so one call never holds
    two connections. Raises
    :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when no view
    is bound. A failed read raises too: it never gives a wider answer.
    """
    limited = view_hides_rows()
    if not limited and operator.principal_kind is not PrincipalKind.SERVICE:
        return EVERY_NODE
    async with get_sessionmaker()() as session:
        # Deleted targets too: their nodes stay in the graph.
        targets = (
            await session.scalars(sa.select(Target).where(Target.tenant_id == operator.tenant_id))
        ).all()
    in_view = await rows_in_view(targets)
    scoped = await split_by_read_scope(operator, in_view)
    if scoped is None and not limited:
        return EVERY_NODE
    kept, without_target = (in_view, True) if scoped is None else scoped
    return NodeVisibility(
        target_ids=frozenset(target.id for target in kept),
        unassigned=without_target and not limited,
    )
