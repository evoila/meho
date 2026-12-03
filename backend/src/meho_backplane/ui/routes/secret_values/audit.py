# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The audit row of each try to show a secret value in the web console.

Each value that the console shows writes one row. A refused try writes one
row too, with no value. The row has the path ``secret_value.web_console``
and says ``shown_in: "web_console"`` in its payload, with or without the
``AUDIT_CLIENT_IDENTITY`` switch. It names the operation, the target, the
approval request (``None`` for a direct run) and the names of the fields
shown. It never holds a value.

``outcome`` is ``shown`` when the page showed the value. Any other outcome
is a refusal: ``sign_in_too_old``, ``not_request_owner``, or the code of a
refused fetch (for example ``already_used`` or ``window_passed``).

The run of the operation and the fetch of an approved value write their
own rows as before (:mod:`meho_backplane.operations.approved_reveal`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from meho_backplane.auth.client_identity import apply_client_block
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.operations._secret_values import (
    fingerprint_hidden_values,
    fingerprinted_paths,
    hide_secret_values,
)

__all__ = [
    "SECRET_VALUE_AUDIT_PATH",
    "SHOWN",
    "SHOWN_IN_WEB_CONSOLE",
    "shown_field_names",
    "write_secret_value_row",
]

#: The path of the row.
SECRET_VALUE_AUDIT_PATH: Final[str] = "secret_value.web_console"

#: The ``shown_in`` value of every row.
SHOWN_IN_WEB_CONSOLE: Final[str] = "web_console"

#: The outcome of a try that showed the value.
SHOWN: Final[str] = "shown"

#: The status code of the row, per outcome. Any other refusal is ``409``.
_STATUS_CODES: Final[dict[str, int]] = {
    SHOWN: 200,
    "sign_in_too_old": 401,
    "not_request_owner": 403,
}
_REFUSED_STATUS_CODE: Final[int] = 409


def shown_field_names(op_id: str, answer: Any) -> list[str]:
    """The dotted names of the fields of *answer* that hold a secret value.

    These are the fields the default answer of *op_id* hides
    (:func:`~meho_backplane.operations._secret_values.hide_secret_values`),
    in the spelling of the redaction manifest (``data.password``,
    ``items.0.token``). The values are not kept.
    """
    if answer is None:
        return []
    hidden = fingerprint_hidden_values(answer, hide_secret_values(op_id, answer, raw=answer))
    return sorted(fingerprinted_paths(hidden))


async def write_secret_value_row(
    operator: Operator,
    *,
    outcome: str,
    op_id: str,
    connector_id: str,
    target: str | None = None,
    target_id: uuid.UUID | None = None,
    approval_request_id: uuid.UUID | None = None,
    fields: list[str] | None = None,
) -> uuid.UUID:
    """Write and commit one ``secret_value.web_console`` row; return its id."""
    payload: dict[str, Any] = {
        "shown_in": SHOWN_IN_WEB_CONSOLE,
        "outcome": outcome,
        "op_id": op_id,
        "connector_id": connector_id,
        "target": target,
        "target_id": str(target_id) if target_id is not None else None,
        "approval_request_id": (
            str(approval_request_id) if approval_request_id is not None else None
        ),
        "fields": list(fields or []),
    }
    apply_client_block(payload, operator)
    audit_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            AuditLog(
                id=audit_id,
                occurred_at=datetime.now(UTC),
                operator_sub=operator.sub,
                tenant_id=operator.tenant_id,
                target_id=target_id,
                event_class=AuditEventClass.SECURITY_EVENT,
                method="UI",
                path=SECRET_VALUE_AUDIT_PATH,
                status_code=_STATUS_CODES.get(outcome, _REFUSED_STATUS_CODE),
                duration_ms=Decimal("0"),
                payload=payload,
            )
        )
        await session.commit()
    return audit_id
