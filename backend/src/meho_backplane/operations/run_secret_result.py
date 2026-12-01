# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored answer of a background run keeps no secret value.

A background run (:mod:`meho_backplane.operations.operation_run_service`)
stores its answer on its ``operation_run`` row, so the person who started it
can read it later. The answer of an operation that reads a secret
(``credential_read``) or makes a credential (``credential_mint``) can hold a
secret value. For such a run MEHO stores only the fields without a secret
(status, op id, error, duration and audit id) and one sentence that says
MEHO did not keep the value (:func:`withhold`). ``extras`` holds the mark
:data:`SECRET_VALUE_WITHHELD` and that sentence, nothing else. An answer
that is not ``ok`` (an error, a denial, a wait for approval) is stored as it
is. A read that is marked as one that returns no secret value, and an
operation that writes or uses a credential, keep their answer.

Rows stored before this rule are cleaned by :func:`withhold_stored_values`,
which runs at every start. It also withholds the answer of an operation that
MEHO cannot find any more. It keeps the rows and is safe to run twice.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import select

from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.db.models import OperationRun
from meho_backplane.operations.credential_read import has_credential_read_floor
from meho_backplane.operations.op_class_of import lookup_secret_op_class_any_version

__all__ = [
    "NOTE_KEY",
    "NOT_KEPT_NOTE",
    "SECRET_VALUE_WITHHELD",
    "answer_holds_secret",
    "withhold",
    "withhold_stored_values",
]

#: The mark in ``extras`` of a stored answer whose values MEHO did not keep.
#: The same key marks the stored answer of an approved reveal.
SECRET_VALUE_WITHHELD: Final[str] = "secret_value_withheld"

#: ``extras`` key of the sentence that says why there is no value.
NOTE_KEY: Final[str] = "secret_value_note"

NOT_KEPT_NOTE: Final[str] = "MEHO did not keep the value of this answer."

_KEPT_FIELDS: Final[tuple[str, ...]] = ("status", "op_id", "error", "duration_ms", "audit_id")


async def answer_holds_secret(tenant_id: uuid.UUID, connector_id: str, op_id: str) -> bool:
    """True when the answer of the operation can hold a secret value.

    That is an operation that makes a credential, or one that reads a
    secret and is not marked as one that returns no secret value. The op id
    gives the class, or the stored class of any version of the operation
    that the tenant can see (a background run can run another version than
    the one the caller named).
    """
    stored = await lookup_secret_op_class_any_version(tenant_id, connector_id, op_id)
    if resolve_op_class(op_id, stored) == "credential_mint":
        return True
    return has_credential_read_floor(op_id, reveal_secret=True, stored_op_class=stored)


def withhold(result: Any) -> Any:
    """Return *result* without its values when it is an ``ok`` answer.

    Only the fields without a secret stay. ``extras`` holds the mark and the
    sentence, nothing from the answer. Any other answer is returned as it is.
    """
    if not isinstance(result, dict) or result.get("status") != "ok":
        return result
    kept = {key: result.get(key) for key in _KEPT_FIELDS}
    return {
        **kept,
        "result": None,
        "handle": None,
        "delivery": None,
        "extras": {SECRET_VALUE_WITHHELD: True, NOTE_KEY: NOT_KEPT_NOTE},
    }


async def _op_known(tenant_id: uuid.UUID, connector_id: str, op_id: str) -> bool:
    """True when the tenant can see a row of the operation, in any version."""
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import EndpointDescriptor
    from meho_backplane.operations._lookup import parse_connector_id, visible_scope_clause

    product, _version, impl_id = parse_connector_id(connector_id)
    async with get_sessionmaker()() as session:
        found = await session.scalar(
            select(EndpointDescriptor.id)
            .where(
                visible_scope_clause(
                    EndpointDescriptor,
                    tenant_id=tenant_id,
                    product=product,
                    version=EndpointDescriptor.version,
                    impl_id=impl_id,
                ),
                EndpointDescriptor.product == product,
                EndpointDescriptor.impl_id == impl_id,
                EndpointDescriptor.op_id == op_id,
            )
            .limit(1)
        )
    return found is not None


def _is_marked(result: Any) -> bool:
    extras = result.get("extras") if isinstance(result, dict) else None
    return isinstance(extras, dict) and bool(extras.get(SECRET_VALUE_WITHHELD))


async def withhold_stored_values() -> int:
    """Withhold the values of stored answers that can hold a secret.

    An operation that MEHO cannot find any more counts as one that holds a
    secret: its class is not known, so its answer is withheld too. Sets the
    mark and keeps the row. A row with the mark is left as it is, so a
    second call changes nothing. Returns the number of rows changed. The
    class of each operation is read before the rows are changed, so no two
    sessions are open at the same time.
    """
    from meho_backplane.db.engine import get_sessionmaker

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        kinds = (
            await session.execute(
                select(OperationRun.tenant_id, OperationRun.connector_id, OperationRun.op_id)
                .where(OperationRun.result.is_not(None))
                .distinct()
            )
        ).all()
    secret_kinds = [
        (tenant_id, connector_id, op_id)
        for tenant_id, connector_id, op_id in kinds
        if await answer_holds_secret(tenant_id, connector_id, op_id)
        or not await _op_known(tenant_id, connector_id, op_id)
    ]
    changed = 0
    async with sessionmaker() as session:
        for tenant_id, connector_id, op_id in secret_kinds:
            rows = await session.scalars(
                select(OperationRun).where(
                    OperationRun.tenant_id == tenant_id,
                    OperationRun.connector_id == connector_id,
                    OperationRun.op_id == op_id,
                    OperationRun.result.is_not(None),
                )
            )
            for run in rows.all():
                if _is_marked(run.result):
                    continue
                new = withhold(run.result)
                if new is not run.result:
                    run.result = new
                    changed += 1
        await session.commit()
    return changed
