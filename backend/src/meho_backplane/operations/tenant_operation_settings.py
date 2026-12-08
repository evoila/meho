# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each tenant turns a built-in connector's operations on or off for itself (#5029).

A built-in operation row (``endpoint_descriptor.tenant_id IS NULL``) is
shared by every tenant, so its ``is_enabled`` flag is the **install
default**. This module stores one tenant's own choice next to it, in
:class:`~meho_backplane.db.models.TenantOperationSetting`:

* ``enabled=True`` -- the operation is on for this tenant, even when the
  install default is off.
* ``enabled=False`` -- the operation is off for this tenant, even when the
  install default is on.
* no row -- the tenant uses the install default.

Dispatch, ``search_operations``, ``list_operation_groups`` and the console
read the effective value through
:func:`~meho_backplane.operations._lookup.enabled_for_tenant_clause`.

Only built-in operations take a tenant setting. When the tenant has its own
copy of the connector (a group or an operation with its ``tenant_id``), the
write is refused with :class:`TenantOwnsConnectorError`: the tenant turns
its own operations on or off. The console review drawer and this module ask
one function whether the tenant has its own copy
(:func:`~meho_backplane.operations.ingest.connector_copies.tenant_holds_copy`).

A connector id is read the way the console review drawer reads it, and the
copy that is stored decides (:func:`_find_connector`). So the drawer and the
REST routes act on the same connector for the same id, also for an id whose
version has a hyphen in it (``acme-robot-2026-04``).

The console review drawer sends, with a switch of one operation, the install
default and the tenant setting its page showed (:class:`ShownSetting`). The
write stores the switch only while the stored values are the shown ones;
else it raises :class:`TenantSettingChangedError` and stores nothing.

Every write of a tenant setting, from a REST route or from the drawer, first
takes a row lock on the built-in row of each operation it writes for
(:func:`_load_builtin_ops`), and reads the tenant's stored setting after it.
So two writes for one operation run one after the other.

Who may change a setting is decided by the REST route: a ``tenant_admin``
for their own tenant, a ``platform_admin`` for any tenant
(:func:`~meho_backplane.auth.rbac.authorize_tenant_scope`). The install
default stays the existing ``edit-op`` / ``enable`` paths, which need
``platform_admin`` for a built-in row.

Every change writes one audit row in the same transaction. A call that
changes nothing writes no row, like the other connector review actions.
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditEventClass,
    EndpointDescriptor,
    OperationGroup,
    TenantOperationSetting,
)
from meho_backplane.operations._lookup import parse_connector_id

__all__ = [
    "OP_TENANT_OPERATION_SETTING",
    "ShownSetting",
    "TenantOperationSettingItem",
    "TenantOperationSettingNotFoundError",
    "TenantOperationSettingsResponse",
    "TenantOwnsConnectorError",
    "TenantSettingChangedError",
    "list_operation_settings",
    "load_tenant_settings",
    "set_group_setting",
    "set_operation_setting",
]

#: Audit op id for a change of a tenant's own on/off setting.
OP_TENANT_OPERATION_SETTING: Final[str] = "meho_connector_tenant_setting"


class TenantOperationSettingNotFoundError(LookupError):
    """The connector, operation or group has no built-in row."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class TenantOwnsConnectorError(Exception):
    """The tenant has its own copy of the connector; its own rows are the switch."""

    def __init__(self, connector_id: str) -> None:
        self.message = (
            f"this tenant has its own copy of connector {connector_id!r}. "
            "Its own operations are turned on or off with `meho connector edit-op` "
            "(or enable / disable); a tenant setting applies only to built-in operations."
        )
        super().__init__(self.message)


@dataclass(frozen=True)
class ShownSetting:
    """What a page showed for one operation when the person clicked its tenant switch."""

    #: The install default the page showed.
    default_enabled: bool
    #: The tenant's own setting the page showed; ``None`` is "uses the install default".
    tenant_enabled: bool | None


class TenantSettingChangedError(Exception):
    """The stored state of an operation is not the state the page showed."""

    message: Final[str] = (
        "The setting changed after you opened this page. Check the new state and click again."
    )

    def __init__(self) -> None:
        super().__init__(self.message)


class TenantOperationSettingItem(BaseModel):
    """One built-in operation with its install default and the tenant's own setting."""

    model_config = ConfigDict(frozen=True)

    op_id: str
    group_key: str | None
    default_enabled: bool
    tenant_enabled: bool | None
    enabled: bool


class TenantOperationSettingsResponse(BaseModel):
    """The tenant settings of one connector, for one tenant."""

    model_config = ConfigDict(frozen=True)

    connector_id: str
    tenant_id: uuid.UUID
    items: list[TenantOperationSettingItem]


def _item(
    op_id: str,
    group_key: str | None,
    default_enabled: bool,
    tenant_enabled: bool | None,
) -> TenantOperationSettingItem:
    return TenantOperationSettingItem(
        op_id=op_id,
        group_key=group_key,
        default_enabled=default_enabled,
        tenant_enabled=tenant_enabled,
        enabled=default_enabled if tenant_enabled is None else tenant_enabled,
    )


async def load_tenant_settings(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    product: str,
    version: str,
    impl_id: str,
) -> dict[str, bool]:
    """Return ``{op_id: enabled}`` for every setting *tenant_id* has on the connector."""
    rows = await session.execute(
        select(TenantOperationSetting.op_id, TenantOperationSetting.enabled).where(
            TenantOperationSetting.tenant_id == tenant_id,
            TenantOperationSetting.product == product,
            TenantOperationSetting.version == version,
            TenantOperationSetting.impl_id == impl_id,
        )
    )
    return dict(rows.tuples().all())


async def _find_connector(
    session: AsyncSession, *, tenant_id: uuid.UUID, connector_id: str
) -> tuple[str, str, str]:
    """Return the ``(product, version, impl_id)`` of the stored copy that *connector_id* names.

    The id is read the way the console review drawer reads it
    (:func:`~meho_backplane.operations.ingest.parser.parse_connector_id`:
    the version starts at the first hyphen before a digit), then the way
    dispatch reads it
    (:func:`~meho_backplane.operations._lookup.parse_connector_id`). The
    first reading under which the tenant or the install has stored rows is
    the connector. Else the reading of dispatch is returned, and the caller
    answers "not found" when nothing is stored under it either. Most ids
    have one reading, and no row is read for them here.
    """
    # Imported here: the ingest package imports this module for the review
    # payload, so a top-level import would be circular.
    from meho_backplane.operations.ingest._internals import ConnectorScope, scope_has_rows
    from meho_backplane.operations.ingest.connector_copies import tenant_holds_copy
    from meho_backplane.operations.ingest.parser import parse_connector_id as read_as_drawer

    readings: list[tuple[str, str, str]] = []
    with contextlib.suppress(ValueError):
        readings.append(read_as_drawer(connector_id))
    as_dispatch = parse_connector_id(connector_id)
    if as_dispatch not in readings:
        readings.append(as_dispatch)
    for product, version, impl_id in readings[:-1]:
        scope = ConnectorScope(
            product=product, version=version, impl_id=impl_id, tenant_id=tenant_id
        )
        if await tenant_holds_copy(session, scope) or await scope_has_rows(
            session, replace(scope, tenant_id=None)
        ):
            return product, version, impl_id
    return readings[-1]


async def _resolve_builtin_connector(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connector_id: str,
    connector: tuple[str, str, str] | None = None,
) -> tuple[str, str, str]:
    """Return the connector triple; refuse a tenant copy or a missing built-in.

    *connector* is ``(product, version, impl_id)`` as a caller already
    resolved it (the console review drawer); without it the stored copy
    of the id is looked up (:func:`_find_connector`). The tenant has its
    own copy when it holds a group or an operation of the connector, the
    check the drawer uses
    (:func:`~meho_backplane.operations.ingest.connector_copies.tenant_holds_copy`).
    """
    # Imported here: the ingest package imports this module for the review
    # payload, so a top-level import would be circular.
    from meho_backplane.operations.ingest._internals import ConnectorScope
    from meho_backplane.operations.ingest.connector_copies import tenant_holds_copy

    product, version, impl_id = connector or await _find_connector(
        session, tenant_id=tenant_id, connector_id=connector_id
    )
    tenant_scope = ConnectorScope(
        product=product, version=version, impl_id=impl_id, tenant_id=tenant_id
    )
    if await tenant_holds_copy(session, tenant_scope):
        raise TenantOwnsConnectorError(connector_id)
    builtin_row = await session.execute(
        select(EndpointDescriptor.id)
        .where(
            EndpointDescriptor.tenant_id.is_(None),
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
        )
        .limit(1)
    )
    if builtin_row.first() is None:
        raise TenantOperationSettingNotFoundError(
            f"connector {connector_id!r} has no built-in operations"
        )
    return product, version, impl_id


async def _require_state_as_shown(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    triple: tuple[str, str, str],
    op_id: str,
    default_enabled: bool,
    shown: ShownSetting,
) -> None:
    """Refuse unless the stored state of *op_id* is the state the page showed.

    *default_enabled* is the install default as the write read it with its
    row lock (:func:`_load_builtin_ops`). The tenant's own setting is read
    here, after that lock, so it is the value the write then changes.
    Raises :class:`TenantSettingChangedError`.
    """
    product, version, impl_id = triple
    stored = await load_tenant_settings(
        session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
    )
    if ShownSetting(default_enabled, stored.get(op_id)) != shown:
        raise TenantSettingChangedError


async def _load_builtin_ops(
    session: AsyncSession,
    *,
    product: str,
    version: str,
    impl_id: str,
    op_ids: list[str] | None = None,
    group_id: uuid.UUID | None = None,
    lock: bool = False,
) -> list[tuple[str, str | None, bool]]:
    """Return ``(op_id, group_key, install default)`` for the matching built-in ops.

    With *lock*, each matching built-in row is read with a row lock, in the
    order of the op ids. Every write of a tenant setting takes this lock
    before it reads the tenant's stored setting: the two REST writes and
    the console review drawer. So two writes for one operation run one
    after the other, and the second one reads what the first one stored.
    The lock also keeps the install default as read until the write
    commits.
    """
    stmt = (
        select(EndpointDescriptor.op_id, OperationGroup.group_key, EndpointDescriptor.is_enabled)
        .outerjoin(OperationGroup, EndpointDescriptor.group_id == OperationGroup.id)
        .where(
            EndpointDescriptor.tenant_id.is_(None),
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
        )
        .order_by(EndpointDescriptor.op_id)
    )
    if op_ids is not None:
        stmt = stmt.where(EndpointDescriptor.op_id.in_(op_ids))
    if group_id is not None:
        stmt = stmt.where(EndpointDescriptor.group_id == group_id)
    if lock:
        stmt = stmt.with_for_update(of=EndpointDescriptor)
    rows = await session.execute(stmt)
    return [(op_id, group_key, bool(is_enabled)) for op_id, group_key, is_enabled in rows.all()]


async def _apply(
    session: AsyncSession,
    *,
    operator: Operator,
    tenant_id: uuid.UUID,
    triple: tuple[str, str, str],
    op_ids: list[str],
    enabled: bool | None,
) -> list[str]:
    """Write *enabled* for every op in *op_ids*; return the op ids that changed."""
    product, version, impl_id = triple
    current = await load_tenant_settings(
        session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
    )
    changed = [op_id for op_id in op_ids if current.get(op_id) != enabled]
    if not changed:
        return []
    await session.execute(
        delete(TenantOperationSetting).where(
            TenantOperationSetting.tenant_id == tenant_id,
            TenantOperationSetting.product == product,
            TenantOperationSetting.version == version,
            TenantOperationSetting.impl_id == impl_id,
            TenantOperationSetting.op_id.in_(changed),
        )
    )
    if enabled is not None:
        now = datetime.now(UTC)
        session.add_all(
            TenantOperationSetting(
                tenant_id=tenant_id,
                product=product,
                version=version,
                impl_id=impl_id,
                op_id=op_id,
                enabled=enabled,
                set_by_sub=operator.sub,
                set_at=now,
            )
            for op_id in changed
        )
    return changed


async def _audit(
    session: AsyncSession,
    *,
    operator: Operator,
    payload: dict[str, Any],
) -> None:
    # Imported here: the ingest package imports this module for the review
    # payload, so a top-level import would be circular.
    from meho_backplane.operations.ingest._internals import write_audit_row

    await write_audit_row(
        session,
        operator_sub=operator.sub,
        operator_tenant_id=operator.tenant_id,
        op_id=OP_TENANT_OPERATION_SETTING,
        payload=payload,
        # A settings change, not a run (#5864).
        event_class=AuditEventClass.CONFIG_CHANGE,
    )


async def set_operation_setting(
    operator: Operator,
    *,
    tenant_id: uuid.UUID,
    connector_id: str,
    op_id: str,
    enabled: bool | None,
    connector: tuple[str, str, str] | None = None,
    session: AsyncSession | None = None,
    shown: ShownSetting | None = None,
) -> TenantOperationSettingItem:
    """Set *tenant_id*'s own setting for one built-in operation.

    ``enabled=None`` removes the setting, so the tenant uses the install
    default again. The caller has already checked that *operator* may act
    on *tenant_id*. Returns the operation with both values. *connector* is
    the ``(product, version, impl_id)`` the caller resolved, if any.
    With *session*, the write and its audit row go into the caller's
    transaction, and the caller commits (the console review drawer).
    With *shown* (the values a page showed), the write stores nothing and
    raises :class:`TenantSettingChangedError` when the stored install
    default or tenant setting is another one.
    """
    if session is None:
        async with get_sessionmaker()() as own:
            item = await set_operation_setting(
                operator,
                tenant_id=tenant_id,
                connector_id=connector_id,
                op_id=op_id,
                enabled=enabled,
                connector=connector,
                session=own,
                shown=shown,
            )
            await own.commit()
        return item
    triple = await _resolve_builtin_connector(
        session, tenant_id=tenant_id, connector_id=connector_id, connector=connector
    )
    ops = await _load_builtin_ops(
        session,
        product=triple[0],
        version=triple[1],
        impl_id=triple[2],
        op_ids=[op_id],
        lock=True,
    )
    if not ops:
        raise TenantOperationSettingNotFoundError(
            f"operation {op_id!r} not found on connector {connector_id!r}"
        )
    if shown is not None:
        await _require_state_as_shown(
            session,
            tenant_id=tenant_id,
            triple=triple,
            op_id=op_id,
            default_enabled=ops[0][2],
            shown=shown,
        )
    changed = await _apply(
        session,
        operator=operator,
        tenant_id=tenant_id,
        triple=triple,
        op_ids=[op_id],
        enabled=enabled,
    )
    if changed:
        await _audit(
            session,
            operator=operator,
            payload={
                "connector_id": connector_id,
                "target_tenant_id": str(tenant_id),
                "op_id": op_id,
                "tenant_enabled": enabled,
            },
        )
    _, group_key, default_enabled = ops[0]
    return _item(op_id, group_key, default_enabled, enabled)


async def set_group_setting(
    operator: Operator,
    *,
    tenant_id: uuid.UUID,
    connector_id: str,
    group_key: str,
    enabled: bool | None,
    connector: tuple[str, str, str] | None = None,
    session: AsyncSession | None = None,
) -> list[TenantOperationSettingItem]:
    """Set *tenant_id*'s own setting for every built-in operation in one group.

    A group setting is the same per-operation setting written for each
    operation in the group, the way the install-default group enable
    cascades onto each operation. ``enabled=None`` removes the settings.
    One audit row covers the whole group. Returns the group's operations.
    *connector* is the ``(product, version, impl_id)`` the caller resolved, if any.
    With *session*, the write and its audit row go into the caller's
    transaction, and the caller commits (the console review drawer).
    """
    if session is None:
        async with get_sessionmaker()() as own:
            items = await set_group_setting(
                operator,
                tenant_id=tenant_id,
                connector_id=connector_id,
                group_key=group_key,
                enabled=enabled,
                connector=connector,
                session=own,
            )
            await own.commit()
        return items
    product, version, impl_id = await _resolve_builtin_connector(
        session, tenant_id=tenant_id, connector_id=connector_id, connector=connector
    )
    group_id = (
        await session.execute(
            select(OperationGroup.id).where(
                OperationGroup.tenant_id.is_(None),
                OperationGroup.product == product,
                OperationGroup.version == version,
                OperationGroup.impl_id == impl_id,
                OperationGroup.group_key == group_key,
            )
        )
    ).scalar_one_or_none()
    if group_id is None:
        raise TenantOperationSettingNotFoundError(
            f"group {group_key!r} not found on connector {connector_id!r}"
        )
    ops = await _load_builtin_ops(
        session, product=product, version=version, impl_id=impl_id, group_id=group_id, lock=True
    )
    changed = await _apply(
        session,
        operator=operator,
        tenant_id=tenant_id,
        triple=(product, version, impl_id),
        op_ids=[op_id for op_id, _, _ in ops],
        enabled=enabled,
    )
    if changed:
        await _audit(
            session,
            operator=operator,
            payload={
                "connector_id": connector_id,
                "target_tenant_id": str(tenant_id),
                "group_key": group_key,
                "tenant_enabled": enabled,
                "ops_changed_count": len(changed),
            },
        )
    return [_item(op_id, key, default, enabled) for op_id, key, default in ops]


async def list_operation_settings(
    *,
    tenant_id: uuid.UUID,
    connector_id: str,
) -> TenantOperationSettingsResponse:
    """Return every built-in operation of the connector that *tenant_id* has a setting for.

    Operations without a setting use the install default; the review
    payload (``GET /api/v1/connectors/{id}/review``) shows those.
    """
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        product, version, impl_id = await _resolve_builtin_connector(
            session, tenant_id=tenant_id, connector_id=connector_id
        )
        settings = await load_tenant_settings(
            session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
        )
        ops = (
            await _load_builtin_ops(
                session,
                product=product,
                version=version,
                impl_id=impl_id,
                op_ids=sorted(settings),
            )
            if settings
            else []
        )
    return TenantOperationSettingsResponse(
        connector_id=connector_id,
        tenant_id=tenant_id,
        items=[_item(op_id, key, default, settings[op_id]) for op_id, key, default in ops],
    )
