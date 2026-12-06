# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Confirm many imported groups of one connector "as suggested" in one step.

The console review drawer lists the groups of one connector that still wait
(:func:`waiting_groups`): no confirmation, or an imported operation with an
empty stored fact. One SQL statement reads the groups of the connector's
scope and their imported operations. The counts of a group, what "as
suggested" stores for it, and its check value all come from these rows.

The check value (:attr:`WaitingGroup.check`) is a hash of the group's id,
the scope of its copy of the connector, its mark, and of each imported
operation: its op id, whether it is switched on, and what "as suggested"
stores for it. :func:`confirm_groups_as_suggested` builds it again under the
group locks, from the copy the click resolves to. When one group differs,
the step stores nothing: the person stores exactly what the page showed, or
nothing.

A group with an operation whose suggestion has no delete answer
(:func:`~meho_backplane.operations.ingest.group_attributes.unknown_delete_op_ids`)
cannot be confirmed as suggested. The table shows such a group without a
tick box, and the step refuses a request that names it.

The step runs :func:`~meho_backplane.operations.ingest.group_attributes.confirm_group`
once per group, in one transaction. It writes only the seven stored facts and
the group's mark, the same as the single "as suggested" button. The stored
risk level of an operation is not touched.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.attribute_rules import OperationFacts
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.attribute_suggestion import suggestion_for
from meho_backplane.operations.ingest.group_attributes import (
    STORED_ANSWERS,
    AttributesNotConfirmableError,
    confirm_group,
    imported_rows,
    lock_connector_groups,
    refuse_unknown_deletes,
    unknown_delete_op_ids,
)

__all__ = [
    "SuggestedCounts",
    "WaitingGroup",
    "confirm_groups_as_suggested",
    "waiting_groups",
]

#: The refusal of a click on a page that no longer shows the stored state.
_CHANGED = "the groups changed since this page was built; load it again. Nothing was stored."


@dataclass(frozen=True)
class SuggestedCounts:
    """What "as suggested" stores for the imported operations of one group, in counts."""

    read: int = 0
    change: int = 0
    deletes: int = 0
    credential: int = 0
    caller_address: int = 0


@dataclass(frozen=True)
class WaitingGroup:
    """One group of the connector that still waits, with its counts and its check value.

    ``unknown_deletes`` lists the operations whose suggestion has no delete
    answer. Such a group cannot be confirmed as suggested.
    """

    group_key: str
    name: str
    imported_op_count: int
    enabled_op_count: int
    stores: SuggestedCounts
    unknown_deletes: tuple[str, ...]
    check: str

    @property
    def needs_care(self) -> bool:
        """True when "as suggested" stores a delete, a credential or an address from the caller."""
        return bool(self.stores.deletes or self.stores.credential or self.stores.caller_address)

    @property
    def confirmable(self) -> bool:
        """True when every operation of the group has a suggested delete answer."""
        return not self.unknown_deletes


def _suggested(rows: Sequence[EndpointDescriptor]) -> list[tuple[str, OperationFacts]]:
    """The suggestion of each row, by op id."""
    return [(row.op_id, suggestion_for(row)) for row in sorted(rows, key=lambda r: r.op_id)]


def _counts(suggested: Sequence[tuple[str, OperationFacts]]) -> SuggestedCounts:
    facts = [values for _op_id, values in suggested]
    return SuggestedCounts(
        read=sum(1 for f in facts if f.effect == "read"),
        change=sum(1 for f in facts if f.effect == "change"),
        deletes=sum(1 for f in facts if f.deletes),
        credential=sum(1 for f in facts if f.credential not in (None, "none")),
        caller_address=sum(1 for f in facts if f.caller_address),
    )


def _check_value(group: OperationGroup, rows: Sequence[EndpointDescriptor]) -> str:
    """A hash of the group, its copy, its mark, and what each operation is and stores."""
    confirmed_at = group.attributes_confirmed_at
    if confirmed_at is not None and confirmed_at.tzinfo is None:
        confirmed_at = confirmed_at.replace(tzinfo=UTC)
    mark_at = None if confirmed_at is None else confirmed_at.astimezone(UTC).isoformat()
    enabled = {row.op_id: bool(row.is_enabled) for row in rows}
    operations = [
        [op_id, enabled[op_id], sorted(asdict(facts).items())] for op_id, facts in _suggested(rows)
    ]
    text = json.dumps(
        [
            str(group.id),
            None if group.tenant_id is None else str(group.tenant_id),
            [group.product, group.version, group.impl_id],
            group.attributes_confirmed_by,
            mark_at,
            operations,
        ]
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _waits(group: OperationGroup, rows: Sequence[EndpointDescriptor]) -> bool:
    """True when nobody confirmed the group or one of its rows has an empty stored fact."""
    if group.attributes_confirmed_by is None:
        return True
    return any(getattr(row, name) is None for row in rows for name in STORED_ANSWERS)


def _waiting_group(group: OperationGroup, rows: Sequence[EndpointDescriptor]) -> WaitingGroup:
    suggested = _suggested(rows)
    return WaitingGroup(
        group_key=group.group_key,
        name=group.name,
        imported_op_count=len(rows),
        enabled_op_count=sum(1 for row in rows if row.is_enabled),
        stores=_counts(suggested),
        unknown_deletes=tuple(unknown_delete_op_ids(suggested)),
        check=_check_value(group, rows),
    )


async def waiting_groups(session: AsyncSession, scope: ConnectorScope) -> list[WaitingGroup]:
    """The groups of the connector *scope* that still wait.

    One statement reads the groups of the scope with their imported rows,
    the rows :func:`confirm_group` writes. Only the groups stored under the
    scope's product count, so a tenant's old copy of the connector under a
    former product name is left out. Groups that store a delete, a
    credential or an address from the caller come first, then by group key.
    """
    stmt = (
        select(OperationGroup, EndpointDescriptor)
        .join(
            EndpointDescriptor,
            and_(
                EndpointDescriptor.group_id == OperationGroup.id,
                EndpointDescriptor.source_kind == "ingested",
                EndpointDescriptor.tenant_id.is_(None)
                if scope.tenant_id is None
                else EndpointDescriptor.tenant_id == scope.tenant_id,
            ),
        )
        .where(
            OperationGroup.product == scope.product,
            OperationGroup.version == scope.version,
            OperationGroup.impl_id == scope.impl_id,
            OperationGroup.tenant_id.is_(None)
            if scope.tenant_id is None
            else OperationGroup.tenant_id == scope.tenant_id,
        )
    )
    groups: dict[UUID, OperationGroup] = {}
    rows_by_group: dict[UUID, list[EndpointDescriptor]] = {}
    for group, row in (await session.execute(stmt)).all():
        groups[group.id] = group
        rows_by_group.setdefault(group.id, []).append(row)
    waiting = [
        _waiting_group(group, rows_by_group[group_id])
        for group_id, group in groups.items()
        if _waits(group, rows_by_group[group_id])
    ]
    return sorted(waiting, key=lambda w: (not w.needs_care, w.group_key))


async def _load_group(
    session: AsyncSession, scope: ConnectorScope, group_key: str
) -> OperationGroup:
    """The group *group_key* of *scope*, read again; refused as changed when it is gone."""
    stmt = (
        select(OperationGroup)
        .where(
            OperationGroup.product == scope.product,
            OperationGroup.version == scope.version,
            OperationGroup.impl_id == scope.impl_id,
            OperationGroup.group_key == group_key,
            OperationGroup.tenant_id.is_(None)
            if scope.tenant_id is None
            else OperationGroup.tenant_id == scope.tenant_id,
        )
        .execution_options(populate_existing=True)
    )
    group = (await session.execute(stmt)).scalar_one_or_none()
    if group is None:
        raise AttributesNotConfirmableError(_CHANGED)
    return group


async def confirm_groups_as_suggested(
    session: AsyncSession,
    scope: ConnectorScope,
    *,
    checks: Mapping[str, str],
    confirmed_by: str,
    now: datetime,
) -> dict[str, int]:
    """Confirm each group of *checks* as suggested. Returns the operations confirmed per group.

    *checks* maps each ticked group key to the check value the page showed.
    Every group of the connector is locked first, in the order of the group
    id, the same order an import takes. Then every check runs before the
    first write, and each refusal raises
    :class:`AttributesNotConfirmableError` with nothing written:

    * no ticked group;
    * a group with an operation whose suggestion has no delete answer: the
      text names the group, the operations and the two ways out;
    * a group that is gone, or whose check value differs: the page was built
      for another copy of the connector, or the group's mark, its
      operations, their suggestion or whether they are switched on changed.

    The caller writes the audit rows and commits.
    """
    if not checks:
        raise AttributesNotConfirmableError("tick at least one group to confirm.")
    await lock_connector_groups(
        session,
        product=scope.product,
        version=scope.version,
        impl_id=scope.impl_id,
        tenant_id=scope.tenant_id,
    )
    groups: list[OperationGroup] = []
    for group_key in sorted(checks):
        group = await _load_group(session, scope, group_key)
        rows = await imported_rows(session, group, fresh=True)
        refuse_unknown_deletes(_suggested(rows), group_key=group_key)
        if _check_value(group, rows) != checks[group_key]:
            raise AttributesNotConfirmableError(_CHANGED)
        groups.append(group)
    return {
        group.group_key: await confirm_group(
            session, group, confirmed_by=confirmed_by, now=now, answers=None
        )
        for group in groups
    }
