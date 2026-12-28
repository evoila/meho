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

``list_nodes``, ``query_timeline``, ``query_history`` and ``query_diff`` in
:mod:`meho_backplane.topology.query`, and
:func:`~meho_backplane.topology.estate_status.read_topology_status`, need a
:class:`NodeVisibility`, so a new caller cannot forget the question. The focus
and the overview answers get theirs from :func:`visible_targets`. Code that
reads for MEHO itself says so with :data:`EVERY_NODE`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

import sqlalchemy as sa
from sqlalchemy.orm.util import AliasedClass

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, Target
from meho_backplane.operations.service_read_scopes import split_by_read_scope
from meho_backplane.targets.caller_view import rows_in_view, view_hides_rows

__all__ = ["EVERY_NODE", "NodeVisibility", "read_node_visibility", "visible_targets"]


class _HasId(Protocol):
    @property
    def id(self) -> Any:
        """The id of the target."""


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

    def history_binds(self) -> dict[str, object]:
        """The values for the visibility part of the history statements.

        The statements and the rule are in :mod:`~meho_backplane.topology.query`.
        """
        targets = self.target_ids or frozenset()
        states = [f'"{target_id}"' for target_id in targets]
        return {
            "limited_marker": "x" if self.hides_nodes else None,
            "unassigned_marker": "x" if self.unassigned else None,
            "visible_target_ids": list(targets),
            "visible_states": [*states, "null"] if self.unassigned else states,
        }

    def allows_state(self, state: object) -> bool:
        """Whether a node state out of a history snapshot is on a visible target.

        A state that is not a mapping, or has no ``target_id`` key, does not say
        where the node was, so a caller with a limit does not get it.
        """
        if self.target_ids is None:
            return True
        if not isinstance(state, Mapping) or "target_id" not in state:
            return False
        target_id = state["target_id"]
        if target_id is None:
            return self.unassigned
        return isinstance(target_id, str) and target_id in map(str, self.target_ids)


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
    return (await visible_targets(operator, targets))[1]


async def visible_targets[T: _HasId](
    operator: Operator, targets: Iterable[T]
) -> tuple[list[T], NodeVisibility]:
    """The *targets* that *operator* may see, and the nodes that go with them.

    *targets* is every target of the tenant, deleted ones too. When
    :func:`~meho_backplane.targets.caller_view.view_hides_rows` is true, they
    must be whole rows: the view needs them to find the connector.
    """
    limited = view_hides_rows()
    in_view = await rows_in_view(targets)
    scoped = await split_by_read_scope(operator, in_view)
    if scoped is None and not limited:
        return in_view, EVERY_NODE
    kept, without_target = (in_view, True) if scoped is None else scoped
    return kept, NodeVisibility(
        target_ids=frozenset(target.id for target in kept),
        unassigned=without_target and not limited,
    )
