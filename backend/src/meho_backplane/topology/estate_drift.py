# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Drift of the estate as one caller may see it.

:mod:`~meho_backplane.topology.drift` works out what changed in a whole tenant.
It does not know who asks. This module does:

* :func:`read_estate_drift` keeps the changed nodes whose target the caller may
  see, and says which group each one is in;
* :func:`read_removed_asset` gives the last known state of one removed node, or
  raises :class:`RemovedAssetNotFoundError`.

**Who sees what.** As in :mod:`~meho_backplane.topology.expand`: the bound view
of the targets and the read scope of a service login both apply. A removed node
of a hidden target, one of another tenant, one that is live and one that never
existed all give the same error.

A history row can name a target that MEHO has no row of any more. Nobody can
check whether such a target would be hidden. So a caller whom a view or a read
scope limits does not get that node, whatever targets are left.

A failed read raises. It never gives an empty or a shorter answer.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdgeHistory, GraphNodeHistory
from meho_backplane.targets.caller_view import view_hides_rows
from meho_backplane.topology.drift import (
    DriftReport,
    NodeDrift,
    RemovedAssetDetail,
    compute_drift,
    removed_asset_detail,
)
from meho_backplane.topology.expand import (
    GroupId,
    VisibleGroups,
    load_targets,
    read_one_snapshot,
    read_visible_groups,
)
from meho_backplane.topology.grouping import UNASSIGNED_LABEL

__all__ = [
    "EstateDrift",
    "RemovedAsset",
    "RemovedAssetNotFoundError",
    "VisibleChange",
    "read_estate_drift",
    "read_removed_asset",
]


class RemovedAssetNotFoundError(LookupError):
    """No node that this caller may see was removed in the window under this id."""


@dataclass(frozen=True, slots=True)
class VisibleChange:
    """One changed node, and the group it is or was in."""

    node: NodeDrift
    group: GroupId
    group_label: str


@dataclass(frozen=True, slots=True)
class EstateDrift:
    """The changed nodes the caller may see, the newest change first."""

    changes: tuple[VisibleChange, ...]
    capped: bool  #: More changed than one report reads. The numbers are too small.
    older_than_history: bool  #: The window starts before what the retention keeps.
    history_start: datetime | None  #: The oldest change on record; ``None``: there is none.

    @property
    def counts(self) -> dict[GroupId, Counter[str]]:
        """Changed nodes per group and kind of change. A group without one is missing."""
        found: dict[GroupId, Counter[str]] = {}
        for change in self.changes:
            found.setdefault(change.group, Counter())[change.node.change_kind] += 1
        return found


@dataclass(frozen=True, slots=True)
class RemovedAsset:
    """The last known state of a removed node, and the group it was in."""

    detail: RemovedAssetDetail
    group_label: str


async def read_estate_drift(operator: Operator, *, since: datetime, now: datetime) -> EstateDrift:
    """What changed after *since*, as far as *operator* may see it.

    Raises :class:`~meho_backplane.targets.caller_view.NoTargetViewError` when no
    view of the targets is bound.
    """
    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        visible = await _read_visible(session, operator)
        report: DriftReport = await compute_drift(
            session, tenant_id=operator.tenant_id, since=since, now=now
        )
        start = await _history_start(session, operator.tenant_id)
    changes = []
    for node in report.nodes:
        place = _group_of(visible, node.target_id)
        if place is not None:
            changes.append(VisibleChange(node, *place))
    return EstateDrift(
        changes=tuple(changes),
        capped=report.capped,
        older_than_history=report.older_than_history,
        history_start=start,
    )


async def read_removed_asset(
    operator: Operator, node_id: uuid.UUID, *, since: datetime
) -> RemovedAsset:
    """The last known state of *node_id*, which was removed after *since*."""
    async with get_sessionmaker()() as session, session.begin():
        await read_one_snapshot(session)
        visible = await _read_visible(session, operator)
        detail = await removed_asset_detail(
            session, tenant_id=operator.tenant_id, node_id=node_id, since=since
        )
    place = _group_of(visible, detail.target_id) if detail is not None else None
    if detail is None or place is None:
        raise RemovedAssetNotFoundError
    return RemovedAsset(detail, place[1])


async def _read_visible(session: AsyncSession, operator: Operator) -> VisibleGroups:
    limited = view_hides_rows()
    targets = await load_targets(session, operator.tenant_id, whole_rows=limited)
    return await read_visible_groups(operator, targets, limited=limited)


def _group_of(visible: VisibleGroups, target_id: uuid.UUID | None) -> tuple[GroupId, str] | None:
    """The group of a node of *target_id* and its label; ``None`` when it is hidden."""
    if target_id is not None and target_id in visible.labels:
        return (target_id, visible.labels[target_id]) if visible.allows(target_id) else None
    if not visible.unassigned or (target_id is not None and not visible.all_targets):
        return None
    return "unassigned", UNASSIGNED_LABEL


async def _history_start(session: AsyncSession, tenant_id: uuid.UUID) -> datetime | None:
    """When the oldest change on record happened."""
    starts = [
        await session.scalar(
            sa.select(sa.func.min(history.valid_from)).where(history.tenant_id == tenant_id)
        )
        for history in (GraphNodeHistory, GraphEdgeHistory)
    ]
    # SQLite gives times without a zone. All times in the database are UTC.
    known = (at if at.tzinfo else at.replace(tzinfo=UTC) for at in starts if at is not None)
    return min(known, default=None)
