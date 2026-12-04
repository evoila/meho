# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The audit row of each try to show a secret value in the web console.

Each try writes one row, with or without a value. The first step of the
route opens the try (:func:`open_secret_value_try`); the audit middleware
decides and writes the row in the commit of the request's own row
(:mod:`meho_backplane.answer_deadline`). The row has the path ``secret_value.web_console``
and says ``shown_in: "web_console"`` in its payload, with or without the
``AUDIT_CLIENT_IDENTITY`` switch. It names the operation, the target, the
approval request (``None`` for a direct run) and the names of the fields
shown. It never holds a value.

``outcome`` says what happened: ``shown`` (the value went into the
answer), ``refused`` or ``failed``. ``reason`` says why no value was
shown; :data:`REASONS` is the list of reasons, each with its outcome.

The run of the operation and the fetch of an approved value write their
own rows as before (:mod:`meho_backplane.operations.approved_reveal`).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from starlette.responses import Response

from meho_backplane.answer_deadline import Settled, last_step, set_last_step
from meho_backplane.auth.client_identity import (
    CLIENT_PAYLOAD_KEY,
    apply_client_block,
    request_client_block,
)
from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.operations._secret_values import (
    CALLER_ONLY_VALUE_MARK,
    hide_secret_values,
    without_caller_only_fields,
)
from meho_backplane.ui.auth.approval_token_store import approval_operator
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.routes.secret_values.sign_in import is_fresh_secret_sign_in

__all__ = [
    "BAD_REQUEST",
    "NOT_ALLOWED",
    "NO_CONNECTOR",
    "REASONS",
    "SECRET_VALUE_AUDIT_PATH",
    "SHOWN",
    "SHOWN_IN_WEB_CONSOLE",
    "SIGN_IN_TOO_OLD",
    "SIGN_IN_TOO_OLD_DURING_READ",
    "SecretValueTry",
    "current_secret_value_try",
    "open_secret_value_try",
    "page_result",
    "run_reason",
    "shown_field_names",
    "shown_fields",
]

#: The path of the row.
SECRET_VALUE_AUDIT_PATH: Final[str] = "secret_value.web_console"

#: The ``shown_in`` value of every row.
SHOWN_IN_WEB_CONSOLE: Final[str] = "web_console"

#: The outcomes of a try.
SHOWN: Final[str] = "shown"
REFUSED: Final[str] = "refused"
FAILED: Final[str] = "failed"

SIGN_IN_TOO_OLD: Final[str] = "sign_in_too_old"
SIGN_IN_TOO_OLD_DURING_READ: Final[str] = "sign_in_too_old_during_read"
NO_CONNECTOR: Final[str] = "no_connector"
NOT_ALLOWED: Final[str] = "not_allowed"
BAD_REQUEST: Final[str] = "bad_request"
_ERROR: Final[str] = "error"

#: The Vault read: only the fields of the secret itself count as shown.
_VAULT_KV_READ: Final[str] = "vault.kv.read"

#: Every reason of a try that showed no value: its outcome and the status
#: code of its row. ``docs/codebase/ui.md`` has the same list.
REASONS: Final[dict[str, tuple[str, int]]] = {
    # The second sign-in is too old when the try starts.
    SIGN_IN_TOO_OLD: (REFUSED, 401),
    # The sign-in got too old before MEHO decided to send the value; on the
    # value page the value is used up.
    SIGN_IN_TOO_OLD_DURING_READ: (REFUSED, 401),
    # No Vault connector for the Vault read.
    NO_CONNECTOR: (FAILED, 404),
    # A 401 or 403 answer, or another 4xx answer; the row has its status code.
    NOT_ALLOWED: (REFUSED, 403),
    BAD_REQUEST: (FAILED, 422),
    # No such request in the tenant of the person, or one of another tenant.
    "not_found": (REFUSED, 404),
    "not_request_owner": (REFUSED, 403),
    # The one-time fetch refused (:mod:`meho_backplane.operations.approved_reveal`).
    "not_a_reveal": (REFUSED, 409),
    "not_approved": (REFUSED, 409),
    "already_used": (REFUSED, 409),
    "window_passed": (REFUSED, 409),
    "params_changed": (REFUSED, 409),
    "connector_not_allowed": (REFUSED, 409),
    # The run ended with this status and no value.
    "run_denied": (REFUSED, 409),
    "run_awaiting_approval": (REFUSED, 409),
    "run_error": (FAILED, 502),
    # The run ended ``ok`` with no hidden field that holds a value.
    "no_value": (FAILED, 502),
    # The try stopped on an error, for example a store error.
    _ERROR: (FAILED, 500),
}


def run_reason(status: str, fields: list[str]) -> str | None:
    """Why a run that asked for a secret value shows none, or ``None`` when it shows one.

    A value is shown only when the run ended ``ok`` and the answer has at
    least one hidden field with a value (*fields*, from :func:`shown_field_names`).
    """
    if status != "ok":
        reason = f"run_{status}"
        return reason if reason in REASONS else "run_error"
    return None if fields else "no_value"


@dataclass
class SecretValueTry:
    """One try to show a secret value, and its one audit row. It never holds a value.

    The route fills it; ``reason`` ``None`` asks to show a value. A try left
    at ``error`` gets ``not_allowed`` for a 401 or 403 answer and
    ``bad_request`` for another 4xx answer.
    """

    session: UISessionContext
    operator: Operator | None = None
    op_id: str | None = None
    connector_id: str | None = None
    target: str | None = None
    target_id: uuid.UUID | None = None
    approval_request_id: uuid.UUID | None = None
    reason: str | None = _ERROR
    fields: list[str] = field(default_factory=list)
    stand_in: Callable[[], Response] | None = None
    _proof: Operator | None = None

    def ran(self, status: str, shown: dict[str, Any]) -> None:
        """Record the end of the run: ``shown`` only when a value is in the answer.

        *shown* is what the page got (:func:`shown_fields`, empty when MEHO
        did not mark the answer as holding a value). A value is in the answer
        when the run ended ``ok`` and *shown* has at least one field.
        """
        self.fields = list(shown)
        self.reason = run_reason(status, self.fields)

    async def prepare(self) -> None:
        """Load the second sign-in of the console session when the try asks to show a value."""
        if self.reason is None:
            self._proof = await approval_operator(self.session.session_id)

    def settle(self, status_code: int, *, failed: bool) -> Settled:
        """Decide the outcome now, with no database, and build the one row."""
        reason = _ERROR if failed else self.reason
        instead = None
        if reason is None and not (
            self.operator is not None and is_fresh_secret_sign_in(self.operator, self._proof)
        ):
            reason = SIGN_IN_TOO_OLD_DURING_READ
            instead = self._stand_in()
        elif reason == _ERROR and not failed and 400 <= status_code < 500:
            reason = NOT_ALLOWED if status_code in (401, 403) else BAD_REQUEST
        return Settled(row=self._row(reason, status_code), instead=instead, no_store=reason is None)

    def _stand_in(self) -> list[Any]:
        if self.stand_in is None:
            raise RuntimeError("a try that shows a value needs the stand-in page of its route")
        page = self.stand_in()
        start = {"type": "http.response.start", "status": page.status_code}
        body = {"type": "http.response.body", "body": page.body}
        return [{**start, "headers": page.raw_headers}, body]

    def _row(self, reason: str | None, status_code: int) -> AuditLog:
        outcome, code = (SHOWN, 200) if reason is None else REASONS.get(reason, (REFUSED, 409))
        if reason in (NOT_ALLOWED, BAD_REQUEST):
            code = status_code
        payload: dict[str, Any] = {
            "shown_in": SHOWN_IN_WEB_CONSOLE,
            "outcome": outcome,
            "reason": reason,
            "op_id": self.op_id,
            "connector_id": self.connector_id,
            "target": self.target,
            "target_id": str(self.target_id) if self.target_id is not None else None,
            "approval_request_id": (
                str(self.approval_request_id) if self.approval_request_id is not None else None
            ),
            "fields": list(self.fields) if reason is None else [],
            "try_id": str(uuid.uuid4()),
        }
        tenant_id: uuid.UUID | None
        if self.operator is not None:
            apply_client_block(payload, self.operator)
            operator_sub, tenant_id = self.operator.sub, self.operator.tenant_id
        else:
            # No checked login yet: the row names the person of the console session.
            client = request_client_block()
            if client is not None:
                payload[CLIENT_PAYLOAD_KEY] = client
            operator_sub, tenant_id = self.session.operator_sub, self.session.tenant_id
        return AuditLog(
            id=uuid.uuid4(),
            occurred_at=datetime.now(UTC),
            operator_sub=operator_sub,
            tenant_id=tenant_id,
            target_id=self.target_id,
            event_class=AuditEventClass.SECURITY_EVENT,
            method="UI",
            path=SECRET_VALUE_AUDIT_PATH,
            status_code=code,
            duration_ms=Decimal("0"),
            payload=payload,
        )


def open_secret_value_try(session: UISessionContext, **known: Any) -> SecretValueTry:
    """Open the try of the current request: the first step of its route.

    *known* holds what the request already says (``op_id``,
    ``connector_id``, ``target``, ``approval_request_id``).
    """
    attempt = SecretValueTry(session=session, **known)
    set_last_step(attempt)
    return attempt


def current_secret_value_try() -> SecretValueTry:
    """The try that the first step of the route opened. Without one, the route stops."""
    step = last_step()
    if not isinstance(step, SecretValueTry):
        raise RuntimeError("no open try to show a secret value")
    return step


def shown_fields(op_id: str, answer: Any) -> dict[str, Any]:
    """The one walk: each field of *answer* that holds a secret value, with its value.

    These are the fields the default answer of *op_id* hides
    (:func:`~meho_backplane.operations._secret_values.hide_secret_values`),
    in the spelling of the redaction manifest (``data.password``,
    ``items.0.token``), and the top-level fields with a value that only the
    caller gets (``register_caller_only_fields``, for example the one-time
    ``handoff_token``). The page gets only this (:func:`page_result`), and
    the row names its keys. ``null`` is no value and is not shown, also
    inside a part; an empty text is a value. The names are joined with dots
    only for the row. For the Vault read only the fields of the secret
    (``data.<key>``) count: a deleted version answers ``data: null`` and
    shows no field.
    """
    if answer is None:
        return {}
    found = _value_fields(answer, hide_secret_values(op_id, answer, raw=answer), ())
    if op_id == _VAULT_KV_READ:
        found = [(path, value) for path, value in found if len(path) > 1 and path[0] == "data"]
    fields = {".".join(path): value for path, value in found}
    if isinstance(answer, dict):
        marked = without_caller_only_fields(op_id, answer)
        for key, value in answer.items():
            if value is not None and marked[key] is CALLER_ONLY_VALUE_MARK:
                fields[key] = value
    return dict(sorted(fields.items()))


def shown_field_names(op_id: str, answer: Any) -> list[str]:
    """The names of :func:`shown_fields`, for the row."""
    return list(shown_fields(op_id, answer))


def page_result(op_id: str, shown: dict[str, Any]) -> dict[str, Any]:
    """The result a page gets: only the fields of :func:`shown_fields`.

    The Vault view reads them under ``data``, by the key of the secret.
    """
    if op_id == _VAULT_KV_READ:
        return {"data": {name.removeprefix("data."): value for name, value in shown.items()}}
    return dict(shown)


_NOT_SHOWN: Final = object()


def _value_fields(raw: Any, shown: Any, path: tuple[str, ...]) -> list[tuple[tuple[str, ...], Any]]:
    """The key paths where *shown* (the default answer) hides a value of *raw*, with the value.

    *raw* and *shown* are walked side by side. A value keeps no ``null`` part.
    """
    if isinstance(raw, Mapping) and isinstance(shown, Mapping):
        return [
            found
            for key, value in raw.items()
            for found in _value_fields(value, shown.get(key, _NOT_SHOWN), (*path, str(key)))
        ]
    if isinstance(raw, list) and isinstance(shown, list) and len(raw) == len(shown):
        return [
            found
            for index, (item, other) in enumerate(zip(raw, shown, strict=True))
            for found in _value_fields(item, other, (*path, str(index)))
        ]
    if shown is not _NOT_SHOWN and type(raw) is type(shown) and raw == shown:
        return []
    value = _without_null(raw)
    return [] if value is _NOT_SHOWN else [(path, value)]


def _without_null(node: Any) -> Any:
    """*node* with every ``null`` part left out, or ``_NOT_SHOWN`` when nothing is left."""
    if isinstance(node, Mapping):
        kept = {key: _without_null(value) for key, value in node.items()}
        kept = {key: value for key, value in kept.items() if value is not _NOT_SHOWN}
        return kept or _NOT_SHOWN
    if isinstance(node, list):
        items = [item for item in map(_without_null, node) if item is not _NOT_SHOWN]
        return items or _NOT_SHOWN
    return _NOT_SHOWN if node is None else node
