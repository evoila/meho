# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a switch-on would turn on, read without writing anything.

A switch-on by a caller that is not a person in the web console waits for
an Admin's approval (:mod:`meho_backplane.connectors.policy.switch_on`).
The approval card shows what the switch-on turns on. These functions work
that out with the same rules the writes use:

* :func:`plan_op_switch_on` -- one operation (``edit_op`` with
  ``is_enabled=True``);
* :func:`plan_connector_switch_on` -- a whole connector
  (:meth:`~meho_backplane.operations.ingest.service.ReviewService.enable_connector`);
* :func:`plan_tenant_switch_on` -- a tenant's own setting for one built-in
  operation or group
  (:mod:`meho_backplane.operations.tenant_operation_settings`).

Each returns a :class:`SwitchOnPlan`. An empty plan means the call turns
nothing on, so it does not wait.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import (
    ConnectorScope,
    load_groups,
    load_op,
    operator_disabled_op_ids,
    scope_has_rows,
)
from meho_backplane.operations.ingest.exceptions import InvalidStateTransitionError
from meho_backplane.operations.op_policy import OpKey, effective_policy, load_overrides

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.operations.ingest.service import ReviewService

__all__ = [
    "SwitchOnPlan",
    "plan_connector_switch_on",
    "plan_op_switch_on",
    "plan_tenant_switch_on",
]

_LEVELS = ("safe", "caution", "dangerous", "destructive")


@dataclass(frozen=True)
class SwitchOnPlan:
    """What one switch-on turns on.

    ``scope_tenant_id`` is the tenant the operations are turned on for, or
    ``None`` for the whole install (a built-in connector, or an import for
    the install). ``ops`` holds ``(op_id, group_key, risk level)`` for each
    operation that goes from off to on, sorted by op id.
    ``groups_turned_on`` are the groups of a connector switch-on whose
    review state goes to ``enabled``.
    """

    scope_tenant_id: uuid.UUID | None
    ops: tuple[tuple[str, str | None, str], ...]
    groups_turned_on: tuple[str, ...] = ()

    @property
    def turns_something_on(self) -> bool:
        """True when an operation or a group goes from off to on."""
        return bool(self.ops or self.groups_turned_on)

    @property
    def highest_risk_level(self) -> str | None:
        """The highest risk level of :attr:`ops`, or ``None`` when there are none."""
        levels = [level for _, _, level in self.ops]
        if not levels:
            return None
        return max(levels, key=lambda level: _LEVELS.index(level) if level in _LEVELS else 3)


async def _rows_with_levels(
    session: AsyncSession,
    rows: list[tuple[EndpointDescriptor, str | None]],
    policy_tenant_id: uuid.UUID | None,
) -> tuple[tuple[str, str | None, str], ...]:
    """``(op_id, group_key, risk level)`` for *rows*, with the overrides of *policy_tenant_id*."""
    overrides = await load_overrides(
        session, tenant_id=policy_tenant_id, keys=[OpKey.of(row) for row, _ in rows]
    )
    out = [
        (
            row.op_id,
            group_key,
            effective_policy(
                row.safety_level, row.requires_approval, overrides.get(OpKey.of(row), [])
            ).safety_level,
        )
        for row, group_key in rows
    ]
    return tuple(sorted(out))


async def _group_key(session: AsyncSession, group_id: uuid.UUID | None) -> str | None:
    if group_id is None:
        return None
    stmt = select(OperationGroup.group_key).where(OperationGroup.id == group_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def plan_op_switch_on(
    service: ReviewService,
    connector_id: str,
    op_id: str,
    tenant_id: uuid.UUID | None,
) -> SwitchOnPlan:
    """What ``edit_op(is_enabled=True)`` of one operation turns on.

    Resolves the scope the way the edit does, with the same refusals
    (:class:`~meho_backplane.operations.ingest.exceptions.ConnectorNotFoundError`,
    :class:`~meho_backplane.operations.ingest.exceptions.BuiltinConnectorWriteForbiddenError`,
    :class:`~meho_backplane.operations.ingest.exceptions.LegacyTenantConnectorCopyError`).
    """
    async with service._sessionmaker()() as session:
        scope = await service._resolve_writable_scope(
            connector_id, tenant_id, session, probe=scope_has_rows
        )
        row = await load_op(session, scope, connector_id, op_id)
        if row.is_enabled:
            return SwitchOnPlan(scope_tenant_id=scope.tenant_id, ops=())
        group_key = await _group_key(session, row.group_id)
        ops = await _rows_with_levels(session, [(row, group_key)], scope.tenant_id)
    return SwitchOnPlan(scope_tenant_id=scope.tenant_id, ops=ops)


async def _connector_rows_to_turn_on(
    session: AsyncSession,
    scope: ConnectorScope,
    group_ids: list[uuid.UUID],
    excluded_op_ids: list[str],
) -> list[tuple[EndpointDescriptor, str | None]]:
    """The off rows the enable cascade turns on: in *group_ids* or ungrouped, not excluded."""
    stmt = (
        select(EndpointDescriptor, OperationGroup.group_key)
        .outerjoin(OperationGroup, EndpointDescriptor.group_id == OperationGroup.id)
        .where(
            EndpointDescriptor.product == scope.product,
            EndpointDescriptor.version == scope.version,
            EndpointDescriptor.impl_id == scope.impl_id,
            or_(
                EndpointDescriptor.group_id.in_(group_ids),
                EndpointDescriptor.group_id.is_(None),
            ),
            EndpointDescriptor.is_enabled.is_(False),
        )
    )
    if scope.tenant_id is None:
        stmt = stmt.where(EndpointDescriptor.tenant_id.is_(None))
    else:
        stmt = stmt.where(EndpointDescriptor.tenant_id == scope.tenant_id)
    if excluded_op_ids:
        stmt = stmt.where(EndpointDescriptor.op_id.notin_(excluded_op_ids))
    return [(row, key) for row, key in (await session.execute(stmt)).all()]


async def plan_connector_switch_on(
    service: ReviewService,
    connector_id: str,
    tenant_id: uuid.UUID | None,
) -> SwitchOnPlan:
    """What ``enable_connector`` turns on: its groups and the operations of its cascade.

    Raises the refusals of the write, also
    :class:`~meho_backplane.operations.ingest.exceptions.InvalidStateTransitionError`
    for a group in a state that cannot go to ``enabled``. A connector whose
    groups are all enabled turns nothing on: the write is a no-op.
    """
    async with service._sessionmaker()() as session:
        scope = await service._resolve_writable_scope(connector_id, tenant_id, session)
        groups = await load_groups(session, scope, connector_id)
        moving = [g for g in groups if g.review_status in ("staged", "disabled")]
        for group in groups:
            if group.review_status not in ("enabled", "staged", "disabled"):
                raise InvalidStateTransitionError(
                    current_status=group.review_status,
                    requested_status="enabled",
                    group_key=group.group_key,
                )
        if not moving:
            return SwitchOnPlan(scope_tenant_id=scope.tenant_id, ops=())
        moving_ids = [group.id for group in moving]
        excluded = await operator_disabled_op_ids(
            session, scope, moving_ids, include_ungrouped=True
        )
        rows = await _connector_rows_to_turn_on(session, scope, moving_ids, excluded)
        ops = await _rows_with_levels(session, rows, scope.tenant_id)
    return SwitchOnPlan(
        scope_tenant_id=scope.tenant_id,
        ops=ops,
        groups_turned_on=tuple(sorted(group.group_key for group in moving)),
    )


async def plan_tenant_switch_on(
    *,
    tenant_id: uuid.UUID,
    connector_id: str,
    op_id: str | None,
    group_key: str | None,
    enabled: bool | None,
) -> SwitchOnPlan:
    """What a tenant setting write turns on for *tenant_id*.

    An operation turns on when it is off for the tenant now (its tenant
    setting, else the install default) and on after the write (*enabled*,
    or the install default for ``None``). Name either *op_id* or
    *group_key*. Raises the refusals of the write
    (:class:`~meho_backplane.operations.tenant_operation_settings.TenantOwnsConnectorError`,
    :class:`~meho_backplane.operations.tenant_operation_settings.TenantOperationSettingNotFoundError`).
    """
    from meho_backplane.operations.tenant_operation_settings import builtin_rows_for_setting

    async with get_sessionmaker()() as session:
        rows, current = await builtin_rows_for_setting(
            session,
            tenant_id=tenant_id,
            connector_id=connector_id,
            op_id=op_id,
            group_key=group_key,
        )
        turning_on = []
        for row, key in rows:
            now = current.get(row.op_id)
            before = row.is_enabled if now is None else now
            after = row.is_enabled if enabled is None else enabled
            if after and not before:
                turning_on.append((row, key))
        ops = await _rows_with_levels(session, turning_on, tenant_id)
    return SwitchOnPlan(scope_tenant_id=tenant_id, ops=ops)
