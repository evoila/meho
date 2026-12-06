# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Confirm many imported groups of one connector "as suggested" in one step.

The console review drawer lists the groups of one connector that still wait
(:func:`waiting_groups`): no confirmation, or an imported operation with an
empty stored fact. The list comes from the count query of the list read
(:func:`~meho_backplane.operations.ingest.imported_groups.imported_counts`).
For each group it also counts what "as suggested" stores: reads, changes,
deletes, credentials and addresses from the caller.

Each listed group carries a check value (:attr:`WaitingGroup.check`). It is
built from the group's mark and from what "as suggested" stores for each of
its imported operations. :func:`confirm_groups_as_suggested` builds it again
under the group locks and stores nothing when one group differs: the person
stores exactly what the page showed, or nothing.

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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import ConnectorScope, load_group
from meho_backplane.operations.ingest._llm_grouping_internals import build_connector_id
from meho_backplane.operations.ingest.attribute_suggestion import (
    floor_marks_of,
    suggest_attributes,
)
from meho_backplane.operations.ingest.group_attributes import (
    AttributesNotConfirmableError,
    confirm_group,
    imported_rows,
    lock_connector_groups,
)
from meho_backplane.operations.ingest.imported_groups import imported_counts

__all__ = [
    "SuggestedCounts",
    "WaitingGroup",
    "confirm_groups_as_suggested",
    "waiting_groups",
]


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
    """One group of the connector that still waits, with its counts and its check value."""

    group_key: str
    name: str
    imported_op_count: int
    enabled_op_count: int
    stores: SuggestedCounts
    check: str

    @property
    def needs_care(self) -> bool:
        """True when "as suggested" stores a delete, a credential or an address from the caller."""
        return bool(self.stores.deletes or self.stores.credential or self.stores.caller_address)


def _suggested(rows: Sequence[EndpointDescriptor]) -> list[tuple[str, dict[str, object]]]:
    """The suggestion of each row, by op id, as plain values."""
    out: list[tuple[str, dict[str, object]]] = []
    for row in sorted(rows, key=lambda r: r.op_id):
        facts = suggest_attributes(row.method or "", floor_marks_of(row))
        out.append((row.op_id, dict(sorted(asdict(facts).items()))))
    return out


def _counts(suggested: Sequence[tuple[str, dict[str, object]]]) -> SuggestedCounts:
    facts = [values for _op_id, values in suggested]
    return SuggestedCounts(
        read=sum(1 for f in facts if f["effect"] == "read"),
        change=sum(1 for f in facts if f["effect"] == "change"),
        deletes=sum(1 for f in facts if f["deletes"]),
        credential=sum(1 for f in facts if f["credential"] not in (None, "none")),
        caller_address=sum(1 for f in facts if f["caller_address"]),
    )


def _check_value(
    confirmed_by: str | None,
    confirmed_at: datetime | None,
    suggested: Sequence[tuple[str, dict[str, object]]],
) -> str:
    """A short hash of the group's mark and of what "as suggested" stores."""
    if confirmed_at is not None and confirmed_at.tzinfo is None:
        confirmed_at = confirmed_at.replace(tzinfo=UTC)
    mark_at = None if confirmed_at is None else confirmed_at.astimezone(UTC).isoformat()
    text = json.dumps([confirmed_by, mark_at, suggested], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


async def waiting_groups(
    session: AsyncSession, *, tenant_id: UUID, scope: ConnectorScope
) -> list[WaitingGroup]:
    """The groups of the connector *scope* that still wait, for a person of *tenant_id*.

    Only the groups stored under the scope's product count. A tenant's old
    copy of the connector under a former product name has the same connector
    id and scope, so it is left out here. Groups that store a delete, a
    credential or an address from the caller come first, then by group key.
    """
    counts = await imported_counts(
        session,
        tenant_id=tenant_id,
        connector_id=build_connector_id(scope.product, scope.version, scope.impl_id),
    )
    picked = [
        g
        for g in counts.groups
        if (g.product, g.version, g.impl_id, g.tenant_id)
        == (scope.product, scope.version, scope.impl_id, scope.tenant_id)
        and (g.attributes_confirmed_by is None or g.undeclared_op_count > 0)
    ]
    rows_by_group = await _rows_by_group(session, scope, [g.group_id for g in picked])
    waiting: list[WaitingGroup] = []
    for g in picked:
        suggested = _suggested(rows_by_group.get(g.group_id, []))
        waiting.append(
            WaitingGroup(
                group_key=g.group_key,
                name=g.name,
                imported_op_count=g.imported_op_count,
                enabled_op_count=g.enabled_op_count,
                stores=_counts(suggested),
                check=_check_value(g.attributes_confirmed_by, g.attributes_confirmed_at, suggested),
            )
        )
    return sorted(waiting, key=lambda w: (not w.needs_care, w.group_key))


async def _rows_by_group(
    session: AsyncSession, scope: ConnectorScope, group_ids: Sequence[UUID]
) -> dict[UUID, list[EndpointDescriptor]]:
    """The imported rows of *group_ids*: the rows :func:`confirm_group` writes."""
    if not group_ids:
        return {}
    stmt = select(EndpointDescriptor).where(
        EndpointDescriptor.group_id.in_(group_ids),
        EndpointDescriptor.source_kind == "ingested",
        EndpointDescriptor.tenant_id.is_(None)
        if scope.tenant_id is None
        else EndpointDescriptor.tenant_id == scope.tenant_id,
    )
    by_group: dict[UUID, list[EndpointDescriptor]] = {}
    for row in (await session.execute(stmt)).scalars():
        if row.group_id is not None:
            by_group.setdefault(row.group_id, []).append(row)
    return by_group


async def confirm_groups_as_suggested(
    session: AsyncSession,
    scope: ConnectorScope,
    *,
    connector_id: str,
    checks: Mapping[str, str],
    confirmed_by: str,
    now: datetime,
) -> dict[str, int]:
    """Confirm each group of *checks* as suggested. Returns the operations confirmed per group.

    *checks* maps each ticked group key to the check value the page showed.
    Every group of the connector is locked first, in the order of the group
    id, the same order an import takes. Then every check runs before the
    first write: an unknown group, a group that changed since the page was
    built, or a group with no imported operation is refused with
    :class:`AttributesNotConfirmableError` and nothing is written. The
    caller writes the audit rows and commits.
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
        group = await load_group(session, scope, connector_id, group_key)
        await session.refresh(group)
        rows = await imported_rows(session, group, fresh=True)
        now_check = _check_value(
            group.attributes_confirmed_by, group.attributes_confirmed_at, _suggested(rows)
        )
        if now_check != checks[group_key]:
            raise AttributesNotConfirmableError(
                f"group {group_key!r} changed since the page was built. Open the review "
                "drawer again and check the groups. Nothing was stored."
            )
        groups.append(group)
    return {
        group.group_key: await confirm_group(
            session, group, confirmed_by=confirmed_by, now=now, answers=None
        )
        for group in groups
    }
