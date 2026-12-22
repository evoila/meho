# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The trace of a Vault console write that the page refuses for the tenant folder rule.

The Vault page checks the path of a put or delete, and both references of a
move, before it sends the write (see :mod:`.writes`). A path outside the
tenant's folder stops there, so the dispatch never runs and writes no row.
This module writes the row instead: one ``denied`` row in the audit log, like
any other refused call (:attr:`~meho_backplane.db.models.AuditEventClass.POLICY_DECISION`).

The row holds no value. It names who (``operator_sub``, ``tenant_id``), the
operation (``path`` and ``payload.op_id``), when (``occurred_at``) and why
(``payload.error.exception_class == "VaultTenantScopeError"``). It holds no
path, no secret reference and no secret data: ``params_hash`` is the hash of
empty params, so it cannot be compared against a guessed path either. One log
line with the same fields goes with it.

The row is written also when the operation is turned off for the tenant, or
when the tenant's own connector rows do not hold it: the row then names the
operation from the tenant's own row or the built-in row
(:func:`_find_operation_row`). Only when no such row exists is the log line
the only trace.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

import structlog
from sqlalchemy import select

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor
from meho_backplane.operations._audit import audit_safe
from meho_backplane.operations._lookup import (
    installed_owner_clause,
    lookup_descriptor,
    parse_connector_id,
)
from meho_backplane.operations._validate import compute_audit_params_hash

__all__ = ["record_scope_refusal"]

log = structlog.get_logger(__name__)


async def _find_operation_row(
    *, tenant_id: uuid.UUID, product: str, version: str, impl_id: str, op_id: str
) -> EndpointDescriptor | None:
    """Return the operation's row for the audit row, in any on/off state.

    Only the tenant's own row and the built-in row count; the tenant's own row
    comes first. The row only names the operation on the audit row: nothing
    runs from it.
    """
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(EndpointDescriptor)
            .where(
                (EndpointDescriptor.tenant_id == tenant_id)
                | EndpointDescriptor.tenant_id.is_(None),
                EndpointDescriptor.product == product,
                EndpointDescriptor.version == version,
                EndpointDescriptor.impl_id == impl_id,
                EndpointDescriptor.op_id == op_id,
                installed_owner_clause(),
            )
            .order_by(EndpointDescriptor.tenant_id.is_(None))
            .limit(1)
        )
        return result.scalars().first()


async def _record_scope_refusal_inner(
    operator: Operator,
    connector_id: str,
    op_id: str,
    error_extras: dict[str, Any],
) -> uuid.UUID | None:
    product, version, impl_id = parse_connector_id(connector_id)
    key = {"product": product, "version": version, "impl_id": impl_id, "op_id": op_id}
    try:
        descriptor = await lookup_descriptor(tenant_id=operator.tenant_id, **key)
        if descriptor is None:
            descriptor = await _find_operation_row(tenant_id=operator.tenant_id, **key)
    except Exception as exc:
        # The refusal stands without the row: the log line below still runs
        # and the page still shows the scope message. Log only the exception
        # class, never the error text or traceback (may hold connection URLs).
        log.warning(
            "ui_vault_write_scope_refused_lookup_failed",
            op_id=op_id,
            error_class=type(exc).__name__,
        )
        descriptor = None
    audit_id: uuid.UUID | None = None
    if descriptor is not None:
        audit_id = await audit_safe(
            audit_id=uuid.uuid4(),
            event_class=AuditEventClass.POLICY_DECISION,
            operator=operator,
            descriptor=descriptor,
            target=None,
            # The hash of empty params: the real params hold the other
            # tenant's path (and, for a put, the secret data), so not even a
            # hash of them is stored.
            params_hash=compute_audit_params_hash({}),
            result_status="denied",
            duration_ms=0.0,
            error_extras=dict(error_extras),
        )
    log.warning(
        "ui_vault_write_scope_refused",
        op_id=op_id,
        connector_id=connector_id,
        operator_sub=operator.sub,
        tenant_id=str(operator.tenant_id),
        audit_id=str(audit_id) if audit_id is not None else None,
    )
    return audit_id


async def record_scope_refusal(
    operator: Operator,
    connector_id: str,
    op_id: str,
    error_extras: dict[str, Any],
) -> uuid.UUID | None:
    """Write the ``denied`` audit row and the log line of one refused write.

    *error_extras* is the ``extras`` of the scope message the page shows, so
    the row and the page name the same reason. Returns the row id, or
    ``None`` when no row was written: no row of the operation exists for the
    tenant, the operation lookup failed, or the insert failed (both are
    logged and neither raises). The page shows the scope message either way.

    Shielded against caller cancellation so the lookup, audit row, and warning
    log finish together before a cancel propagates.
    """
    task = asyncio.ensure_future(
        _record_scope_refusal_inner(operator, connector_id, op_id, error_extras)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            raise
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        raise
