# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Delete a Sensor and keep its settings in the audit log.

A delete runs at once. The row and its result history are gone, and the
Sensor leaves every Dashboard. In the same transaction MEHO writes one
audit row (``op_id`` ``sensor.delete``) that names the Sensor and holds
its settings under ``deleted_sensor``, so a person can read later what was
deleted and create it again. When the audit row cannot be written, the
Sensor stays.

The copy holds settings only: no last value, no evidence and no result.
Secrets in it — secret-named values (including numeric secrets) and inline
secret patterns such as credential URLs or bearer tokens — are redacted
before the row is written. The row is written in the tenant of the Sensor,
also when a platform admin of another tenant deletes it.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import delete, select

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Sensor
from meho_backplane.operations._audit import resolve_audit_session_id
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.redaction.secret_fields import scrub_secret_fields
from meho_backplane.session_store.audit import add_audit_row

__all__ = ["delete_sensor"]

#: The settings of a Sensor the audit row keeps.
_SETTINGS: Final[tuple[str, ...]] = (
    "name",
    "connector_id",
    "op_id",
    "target",
    "params",
    "assertion",
    "status",
    "status_reason",
    "cadence_kind",
    "interval_seconds",
    "cron_expr",
    "timezone",
    "severity",
    "for_seconds",
    "retry_times",
    "retry_backoff_seconds",
    "identity_sub",
    "created_by_sub",
    "runner_name",
)


def _settings_of(row: Sensor) -> dict[str, Any]:
    """The settings of *row* as JSON values, with secrets hidden."""
    settings: dict[str, Any] = {name: getattr(row, name) for name in _SETTINGS}
    settings["graph_node_id"] = str(row.graph_node_id) if row.graph_node_id else None
    scrubbed = scrub_secret_fields(settings, hide_numbers=True)
    hidden = redact(scrubbed, get_default_policy()).redacted
    if not isinstance(hidden, dict):
        raise TypeError("redacted sensor settings must be a dict")
    return hidden


async def delete_sensor(
    operator: Operator,
    tenant_id: uuid.UUID,
    sensor_id: uuid.UUID,
    *,
    route: tuple[str, str],
) -> bool:
    """Delete one Sensor of *tenant_id*; ``False`` when that tenant has none with this id.

    *route* is the method and path the audit row names. The caller has
    already checked that *operator* may act in *tenant_id*.
    """
    async with get_sessionmaker()() as session:
        row = await session.scalar(
            select(Sensor)
            .where(Sensor.tenant_id == tenant_id, Sensor.id == sensor_id)
            .with_for_update()
        )
        if row is None:
            return False
        add_audit_row(
            session,
            operator.model_copy(update={"tenant_id": tenant_id}),
            op_id="sensor.delete",
            method=route[0],
            path=route[1],
            agent_session_id=resolve_audit_session_id(),
            payload={
                "op_class": "write",
                "sensor_id": str(sensor_id),
                "deleted_sensor": _settings_of(row),
            },
        )
        await session.execute(
            delete(Sensor).where(Sensor.tenant_id == tenant_id, Sensor.id == sensor_id)
        )
        await session.commit()
    return True
