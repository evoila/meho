# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer of a background run of a credential operation is kept once.

A background run (:mod:`meho_backplane.operations.operation_run_service`)
stores its answer on its ``operation_run`` row, so the person who started it
can read it later. The answer of an operation of a credential class
(:data:`~meho_backplane.operations.op_class_of.SECRET_CLASSES`: it reads,
makes, writes or uses a credential) can hold a secret value, for example a
new token. For such a run MEHO follows these rules:

* ``operation_run.result`` holds the answer without its values: the status,
  the error and the audit id stay, the answer and its handle go, and
  ``extras`` holds the mark :data:`SECRET_VALUE_WITHHELD`.
* The full answer goes, encrypted with the key of the one-time store
  (``APPROVAL_HANDOFF_ENCRYPTION_KEY``, :mod:`~meho_backplane.operations.approval_handoff`),
  into the table ``operation_run_secret_result``.
* The person who started the run reads it once (:func:`take_once`). The
  read deletes the row, so the next read gets the answer with the mark.
* The row ends at the same time limit as an approved reveal
  (``APPROVAL_REVEAL_FETCH_WINDOW_SECONDS`` after the run ended). The
  operation-run reaper deletes ended rows (:func:`clear_expired`).
* Without the key MEHO keeps no value: the stored answer says so.

Older stored rows are cleaned by :func:`withhold_stored_values`:
the operation-run reaper runs it once per process start. It clears the
answer of each finished run of a credential class and sets the mark. It
deletes no row.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from cryptography.fernet import InvalidToken
from sqlalchemy import DateTime, ForeignKey, LargeBinary, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.db.models import Base, OperationRun, OperationRunStatus
from meho_backplane.operations.approval_handoff import ApprovalHandoffKeyError, _fernet
from meho_backplane.operations.approved_reveal import reveal_fetch_window
from meho_backplane.operations.op_class_of import (
    SECRET_CLASSES,
    lookup_secret_op_class_any_version,
)

__all__ = [
    "SECRET_VALUE_WITHHELD",
    "OperationRunSecretResult",
    "clear_expired",
    "is_secret_run",
    "keep_once",
    "take_once",
    "withhold_stored_values",
]

_log = structlog.get_logger(__name__)

#: The mark in ``extras`` of a stored answer whose values MEHO does not keep
#: on the run row. The same key marks the stored answer of an approved reveal.
SECRET_VALUE_WITHHELD: Final[str] = "secret_value_withheld"

#: ``extras`` key with a plain note on where the value is.
_NOTE_KEY: Final[str] = "secret_value_note"

_NOTE_ONCE: Final[str] = (
    "The answer can hold a secret value. The person who started the run gets "
    "it once; after that, or after the time limit, MEHO keeps no value."
)
_NOTE_GONE: Final[str] = "The answer can hold a secret value. MEHO keeps no value of it."
_NOTE_NO_KEY: Final[str] = (
    "The answer can hold a secret value. MEHO keeps no value of it: "
    "APPROVAL_HANDOFF_ENCRYPTION_KEY is not set."
)


class OperationRunSecretResult(Base):
    """The encrypted full answer of one run, read once."""

    __tablename__ = "operation_run_secret_result"
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("operation_run.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def is_secret_run(tenant_id: uuid.UUID, connector_id: str, op_id: str) -> bool:
    """True when the operation of a run has a credential class.

    The op id gives the class, or the stored class of any version of the
    operation that the tenant can see (a background run can run another
    version than the one the caller named).
    """
    stored = await lookup_secret_op_class_any_version(tenant_id, connector_id, op_id)
    return resolve_op_class(op_id, stored) in SECRET_CLASSES


def _holds_value(result: dict[str, Any]) -> bool:
    return result.get("result") is not None or result.get("handle") is not None


def _withheld(result: dict[str, Any], note: str) -> dict[str, Any]:
    extras = result.get("extras")
    return {
        **result,
        "result": None,
        "handle": None,
        "extras": {
            **(extras if isinstance(extras, dict) else {}),
            SECRET_VALUE_WITHHELD: True,
            _NOTE_KEY: note,
        },
    }


def keep_once(session: AsyncSession, row: OperationRun, result: dict[str, Any]) -> dict[str, Any]:
    """Return the answer to store on *row*; put its values in the one-time store.

    An answer without a value (an error, a denial) is returned as it is.
    The new row is added to *session*: it is written with the run's end,
    in the same commit.
    """
    if not _holds_value(result):
        return result
    try:
        fernet = _fernet()
    except ApprovalHandoffKeyError:
        _log.warning("operation_run_secret_value_not_kept", run_id=str(row.id), op_id=row.op_id)
        return _withheld(result, _NOTE_NO_KEY)
    data = json.dumps(
        {"run_id": str(row.id), "tenant_id": str(row.tenant_id), "result": result},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    session.add(
        OperationRunSecretResult(
            run_id=row.id,
            tenant_id=row.tenant_id,
            ciphertext=fernet.encrypt(data),
            expires_at=datetime.now(UTC) + reveal_fetch_window(),
        )
    )
    return _withheld(result, _NOTE_ONCE)


def _open(stored: OperationRunSecretResult) -> dict[str, Any] | None:
    try:
        data = json.loads(_fernet().decrypt(stored.ciphertext))
    except (ApprovalHandoffKeyError, InvalidToken, ValueError):
        _log.warning("operation_run_secret_value_unreadable", run_id=str(stored.run_id))
        return None
    if (
        not isinstance(data, dict)
        or data.get("run_id") != str(stored.run_id)
        or data.get("tenant_id") != str(stored.tenant_id)
        or not isinstance(data.get("result"), dict)
    ):
        return None
    result: dict[str, Any] = data["result"]
    return result


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def take_once(
    session: AsyncSession, row: OperationRun, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Return the full answer of *row* and delete it; ``None`` when there is none.

    ``None`` also when the time limit has passed. The caller commits
    *session*; two reads at the same time get the value once, through the
    row lock.
    """
    stored = (
        await session.execute(
            select(OperationRunSecretResult)
            .where(
                OperationRunSecretResult.run_id == row.id,
                OperationRunSecretResult.tenant_id == row.tenant_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if stored is None:
        return None
    await session.delete(stored)
    await session.flush()
    if _aware(stored.expires_at) <= (now or datetime.now(UTC)):
        return None
    full = _open(stored)
    if full is None:
        return None
    extras = full.get("extras")
    return {
        **full,
        "extras": {**(extras if isinstance(extras, dict) else {}), _NOTE_KEY: _NOTE_GONE},
    }


async def clear_expired(session: AsyncSession, *, now: datetime) -> None:
    """Delete every kept answer whose time limit has passed."""
    await session.execute(
        delete(OperationRunSecretResult).where(OperationRunSecretResult.expires_at <= now)
    )


async def withhold_stored_values() -> int:
    """Clear the stored answer of each finished run of a credential class.

    Sets the mark and keeps the row. A run whose answer holds no value is
    left as it is, so a second sweep changes nothing. Returns the number of
    rows changed. The class of each operation is read before the rows are
    changed, so no two sessions are open at the same time.
    """
    from meho_backplane.db.engine import get_sessionmaker

    sessionmaker = get_sessionmaker()
    done = (
        OperationRun.status == OperationRunStatus.SUCCEEDED.value,
        OperationRun.result.is_not(None),
    )
    async with sessionmaker() as session:
        kinds = (
            await session.execute(
                select(OperationRun.tenant_id, OperationRun.connector_id, OperationRun.op_id)
                .where(*done)
                .distinct()
            )
        ).all()
    secret_kinds = [
        (tenant_id, connector_id, op_id)
        for tenant_id, connector_id, op_id in kinds
        if await is_secret_run(tenant_id, connector_id, op_id)
    ]
    changed = 0
    async with sessionmaker() as session:
        for tenant_id, connector_id, op_id in secret_kinds:
            rows = await session.scalars(
                select(OperationRun).where(
                    OperationRun.tenant_id == tenant_id,
                    OperationRun.connector_id == connector_id,
                    OperationRun.op_id == op_id,
                    *done,
                )
            )
            for run in rows.all():
                if isinstance(run.result, dict) and _holds_value(run.result):
                    run.result = _withheld(run.result, _NOTE_GONE)
                    changed += 1
        await session.commit()
    return changed
