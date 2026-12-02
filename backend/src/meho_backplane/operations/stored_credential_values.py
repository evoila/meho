# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Stored answers of three operations that make a credential keep no value.

``vault.auth.approle.generate_secret_id``, ``harbor.robot.create`` and
``vault.token.create`` keep the new credential out of their answer. A row
stored by an older release can still hold it in the answer field
``secret_id``, ``secret`` or ``client_token``
(:data:`~meho_backplane.operations._credential_rows.CREDENTIAL_FIELDS`).

:func:`clear_stored_credential_values` runs at start-up. It cleans each
store of :mod:`~meho_backplane.operations.stored_credential_stores`:

* ``operation_run.result`` and ``approval_request.resume_result``;
* ``audit_log.raw_payload`` (set to NULL);
* the ``tool_result`` events of hosted agent runs
  (``agent_session_event.data``);
* the check answers of runbook steps (``runbook_run_step_states``);
* the answers runners sent for a command (``gateway_command.result``).

The field gets
:data:`~meho_backplane.operations._secret_values.SECRET_VALUE_PLACEHOLDER`;
every other field stays as stored.

* Each store is cleaned on its own. A store that fails is logged with the
  error type only, and the next store is cleaned. The next start tries
  again.
* Rows are read in batches, and a row is written only when it is still
  what was read (:func:`~meho_backplane.operations._credential_rows.clear_rows`).
* A second run changes nothing.
* It logs the number of changed rows per store and op id, never a value.
  When a row changed or a store failed, it writes one ``INTERNAL`` audit
  row with the same counts (:data:`CLEAR_PATH`).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

import structlog

from meho_backplane.db.models import AuditEventClass
from meho_backplane.memory.audit import INTERNAL_METHOD, write_internal_audit_row
from meho_backplane.operations._credential_rows import (
    CLEAR_BATCH_SIZE,
    CREDENTIAL_CONNECTOR_PARTS,
    CREDENTIAL_CONNECTORS,
    CREDENTIAL_FIELDS,
)
from meho_backplane.operations.stored_credential_stores import (
    answer_without_credential,
    clear_agent_run_events,
    clear_approval_copies,
    clear_audit_raw_copies,
    clear_operation_runs,
    clear_runbook_steps,
    clear_runner_results,
)

__all__ = [
    "CLEAR_BATCH_SIZE",
    "CLEAR_OPERATOR_SUB",
    "CLEAR_PATH",
    "CLEAR_TENANT_ID",
    "CREDENTIAL_CONNECTORS",
    "CREDENTIAL_CONNECTOR_PARTS",
    "CREDENTIAL_FIELDS",
    "STORES",
    "ClearedCount",
    "answer_without_credential",
    "clear_stored_credential_values",
]

_log = structlog.get_logger(__name__)

#: ``operator_sub`` of the audit row of a run of the step.
CLEAR_OPERATOR_SUB: Final[str] = "system:stored-credential-clear"

#: ``path`` of the audit row of a run of the step.
CLEAR_PATH: Final[str] = "operations.stored_credentials.clear"

#: ``tenant_id`` of the audit row. The step works on the rows of every
#: tenant, so the row names no real tenant.
CLEAR_TENANT_ID: Final[uuid.UUID] = uuid.UUID("00000000-0000-0000-0000-000000000050")

_Clear = Callable[[dict[str, int], int], Awaitable[int]]

#: The stores, by table name, in the order they are cleaned.
STORES: Final[dict[str, _Clear]] = {
    "operation_run": clear_operation_runs,
    "approval_request": clear_approval_copies,
    "audit_log": clear_audit_raw_copies,
    "agent_session_event": clear_agent_run_events,
    "runbook_run_step_states": clear_runbook_steps,
    "gateway_command": clear_runner_results,
}


@dataclass
class ClearedCount:
    """What one run did: rows changed per store and op id, stores that failed, batches read."""

    changed: dict[str, dict[str, int]] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    batches: int = 0


async def _write_audit_row(count: ClearedCount, duration_ms: float) -> None:
    try:
        await write_internal_audit_row(
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator_sub=CLEAR_OPERATOR_SUB,
            tenant_id=CLEAR_TENANT_ID,
            method=INTERNAL_METHOD,
            path=CLEAR_PATH,
            status_code=500 if count.failed else 200,
            duration_ms=duration_ms,
            payload={"op_id": CLEAR_PATH, "changed": count.changed, "failed": count.failed},
        )
    except Exception as exc:
        # A database error text can quote the values of its statement.
        _log.error("stored_credential_values_audit_failed", error_type=type(exc).__name__)


async def clear_stored_credential_values(*, batch_size: int = CLEAR_BATCH_SIZE) -> ClearedCount:
    """Replace the stored credential of the three operations in every store.

    Safe to run twice. Logs the number of changed rows per store and op id,
    and audits it when a row changed or a store failed.
    """
    started = time.monotonic()
    count = ClearedCount()
    for name, clear in STORES.items():
        changed: dict[str, int] = {}
        try:
            count.batches += await clear(changed, batch_size)
        except Exception as exc:
            count.failed.append(name)
            _log.error(
                "stored_credential_values_store_failed",
                store=name,
                error_type=type(exc).__name__,
            )
        count.changed[name] = changed
    _log.info(
        "stored_credential_values_cleared",
        changed=count.changed,
        failed=count.failed,
        batches=count.batches,
    )
    if count.failed or any(count.changed.values()):
        await _write_audit_row(count, (time.monotonic() - started) * 1000)
    return count
