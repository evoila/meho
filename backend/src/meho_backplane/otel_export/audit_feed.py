# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Give the exporter each audit row, after its transaction is saved.

Every audit row is written through the ORM
(``tests/cross/test_audit_event_class.py`` checks that), so two SQLAlchemy
hooks see them all: one notes the row when it is inserted, the other passes
it on when the outer transaction commits. A row that is rolled back never
leaves, and each saved audit id is passed on once. Neither hook can raise
into the audit write, and with no exporter they return at once.

This is the only source of events. Approval notices and other messages can
get lost or be sent twice, so nothing is exported from them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session, SessionTransaction, object_session

from meho_backplane.db.models import AuditLog
from meho_backplane.otel_export.endpoint import check_bearer_token, check_endpoint
from meho_backplane.otel_export.exporter import ExportStatus, OtlpExporter
from meho_backplane.otel_export.schema import AuditExportEvent, event_from_row

__all__ = ["export_status", "otel_export"]

_log = structlog.get_logger(__name__)

#: Key in ``Session.info`` of the rows inserted but not yet committed, by
#: audit id. The event is ``None`` when the row does not fit the schema.
_WAITING: Final[str] = "meho_otel_export_waiting"
type _Waiting = dict[UUID, tuple[AuditLog, AuditExportEvent | None]]

_exporter: OtlpExporter | None = None


@asynccontextmanager
async def otel_export(endpoint: str, bearer_token: str = "") -> AsyncIterator[None]:
    """Export the audit rows saved inside the block to *endpoint*.

    With an empty *endpoint* nothing is started and nothing is sent. A value
    that is not a usable address raises
    :class:`~meho_backplane.otel_export.endpoint.OtlpEndpointError`, and a
    *bearer_token* that cannot be sent safely raises
    :class:`~meho_backplane.otel_export.endpoint.OtlpTokenError`. Both stop
    the start of MEHO.
    """
    global _exporter
    if not endpoint:
        yield
        return
    address = check_endpoint(endpoint)
    check_bearer_token(bearer_token, address)
    exporter = OtlpExporter(address, bearer_token=bearer_token)
    exporter.start()
    _exporter = exporter
    try:
        yield
    finally:
        _exporter = None
        await exporter.stop()


def export_status() -> ExportStatus:
    """The state of the running export, or ``off``. Sends nothing and never fails."""
    exporter = _exporter
    return ExportStatus(state="off") if exporter is None else exporter.status()


@event.listens_for(AuditLog, "after_insert")
def _note_inserted_row(_mapper: Any, _connection: Any, row: AuditLog) -> None:
    exporter = _exporter
    session = object_session(row)
    if exporter is None or session is None:
        return
    exported: AuditExportEvent | None = None
    try:
        # ``dict`` holds the loaded values only, so this reads no database.
        exported = event_from_row(inspect(row).dict)
    except Exception as exc:
        # Only the class: the text of the error repeats the refused value.
        _log.warning("otel_export_event_invalid", error_class=type(exc).__name__)
    # An id is inserted a second time only when its savepoint was rolled back,
    # so the newest insert replaces the one before.
    waiting: _Waiting = session.info.setdefault(_WAITING, {})
    waiting[row.id] = (row, exported)


@event.listens_for(Session, "after_commit")
def _export_committed_rows(session: Session) -> None:
    # Also fires when a savepoint is released; only the outer commit counts.
    if _WAITING not in session.info or session.in_nested_transaction():
        return
    waiting: _Waiting = session.info.pop(_WAITING)
    exporter = _exporter
    if exporter is None:
        return
    for row, exported in waiting.values():
        try:
            # A row of a savepoint that was rolled back has no identity any more.
            if not inspect(row).has_identity:
                continue
            if exported is None:
                exporter.drop("invalid")
            else:
                exporter.offer(exported)
        except Exception as exc:
            # The row is saved: a fault here must not look like a failed write.
            _log.warning("otel_export_offer_failed", error_class=type(exc).__name__)
            exporter.drop("invalid")


@event.listens_for(Session, "after_transaction_end")
def _forget_unsaved_rows(session: Session, transaction: SessionTransaction) -> None:
    # Not ``after_rollback``: that one also fires for a savepoint, and the
    # rows of the outer transaction can still be saved then.
    if transaction.parent is None:
        session.info.pop(_WAITING, None)
