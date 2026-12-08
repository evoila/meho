# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The preview of a ``reveal_secret`` call and the call give one answer, check by check.

A call runs a row of checks before its policy gate: a blocked login, a pod
that stops, the op and the target, the params, the audit row, the per-minute
limit, the limit on calls at the same time, and the refusal of a reveal that
does not come from a console value page. The preview of such a call runs the
same checks in the same order, and uses up nothing: it only reads the two limits.

One generated test proves it. Each case puts MEHO into a state, or sends an
input, where the call stops at one of these checks. The test sends the
preview and the call with the same input, through REST and through MCP, for
a person's token, an agent and a service login. It fails when the two give
another status or another code. No check is replaced: the states are real
(a real block, the real stop signal, real counters in an in-memory Valkey).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any, Final

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.principal_block import block_principal, reset_block_cache
from meho_backplane.connectors.vault.ops_kv_read_hidden import READ_HIDDEN_OP_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, Tenant
from meho_backplane.operations import dispatch_limits, register_typed_operation, shutdown_drain
from meho_backplane.operations.audit_row_precheck import INDEX_TEXT_MAX_BYTES
from meho_backplane.settings import get_settings
from tests._reveal_fetch_helpers import (
    PLAIN_OP,
    READ_OP,
    SECRET_VALUE,
    _embedding_service,
    _plain_handler,
)
from tests._runner_enroll_fakes import FakeValkey
from tests.test_reveal_preview_same_refusal import (
    _DOORS,
    _KINDS,
    _REQUEST_KEYS,
    _as,
    _Caller,
    _send,
    client,
    isolated_registry,
    reads,
    required_settings_env,
)

__all__ = ["client", "isolated_registry", "reads", "required_settings_env"]

#: An operation with eleven number params. Eleven wrong values are eleven errors.
_WIDE_OP: Final[str] = "vault.app.wide"
_ELEVEN_WRONG: Final[dict[str, Any]] = {f"n{index:02d}": "not a number" for index in range(11)}
#: The lowest size limit of a call's answer that MEHO starts with.
_SMALLEST_ANSWER_LIMIT: Final[int] = 2048
_LONG_OP: Final[str] = "vault." + "x" * _SMALLEST_ANSWER_LIMIT
_PER_MINUTE: Final[int] = 5

#: Each case: the op, its params beside the flag, and the answer both must
#: give: the status of the preview and the code in ``extras.error_code``.
_CASES: Final[dict[str, tuple[str, dict[str, Any], tuple[str, str]]]] = {
    "reveal-refused": (PLAIN_OP, {}, ("error", "denied")),
    "blocked-login": (PLAIN_OP, {}, ("error", "principal_blocked")),
    "pod-stops": (PLAIN_OP, {}, ("error", "meho_shutting_down")),
    "answer-cannot-be-delivered": (_LONG_OP, {}, ("error", "receipt_too_large")),
    "eleven-wrong-params": (_WIDE_OP, _ELEVEN_WRONG, ("error", "invalid_params")),
    "op-forbids-the-flag": (READ_HIDDEN_OP_ID, {"path": "app/db"}, ("error", "invalid_params")),
    "audit-row-cannot-be-stored": (PLAIN_OP, {}, ("error", "audit_row_invalid")),
    "over-the-per-minute-limit": (PLAIN_OP, {}, ("rate_limited", "rate_limited")),
    "over-the-limit-with-wrong-params": (READ_OP, {}, ("error", "invalid_params")),
    "all-slots-taken": (PLAIN_OP, {}, ("rate_limited", "rate_limited")),
}


class _Valkey(FakeValkey):
    """The in-memory Valkey, with the one more command the slot counter uses."""

    async def decr(self, name: str) -> int:
        return self.add(name, -1)


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Valkey]:
    """The store of the two limits. The limits themselves are the real ones."""
    store = _Valkey()
    monkeypatch.setattr(dispatch_limits, "get_broadcast_client", lambda: store)
    yield store
    shutdown_drain.reset_drain_state()
    reset_block_cache()
    get_settings.cache_clear()


async def _register(op_id: str, properties: dict[str, Any]) -> None:
    await register_typed_operation(
        product="vault",
        version="1.x",
        impl_id="vault",
        op_id=op_id,
        handler=_plain_handler,
        summary="Read the app config.",
        description="Read the app config.",
        parameter_schema={
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        },
        when_to_use=None,
        embedding_service=_embedding_service(),
    )


def _set_limits(monkeypatch: pytest.MonkeyPatch, **env: int) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, str(value))
    get_settings.cache_clear()


async def _block(operator: Operator) -> None:
    """Block the login of *operator* in its tenant, as a tenant admin does."""
    admin = operator.model_copy(
        update={
            "sub": "admin-person",
            "tenant_role": TenantRole.TENANT_ADMIN,
            "principal_kind": PrincipalKind.USER,
        }
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=operator.tenant_id, slug="block-test", name="Block Test"))
    await block_principal(admin, operator.sub, "left the team")
    reset_block_cache()


def _use_up_the_minute(store: _Valkey, operator: Operator) -> None:
    """Fill the per-minute counter of *operator*, in this minute and the next one."""
    minute = int(time.time()) // dispatch_limits.DISPATCH_RATE_LIMIT_WINDOW_SECONDS
    for bucket in (minute, minute + 1):
        key = dispatch_limits._rate_window_key(operator.tenant_id, operator.sub, bucket)
        store.store[key] = _PER_MINUTE


async def _prepare(
    case: str, operator: Operator, store: _Valkey, monkeypatch: pytest.MonkeyPatch
) -> Operator:
    """Put MEHO into the state of *case*; return the caller of the case."""
    await _register(_WIDE_OP, {name: {"type": "integer"} for name in _ELEVEN_WRONG})
    await _register(READ_HIDDEN_OP_ID, {"path": {"type": "string"}})
    if case == "blocked-login":
        await _block(operator)
    elif case == "pod-stops":
        shutdown_drain.begin_drain()
    elif case == "answer-cannot-be-delivered":
        _set_limits(monkeypatch, RESULT_COMPLETE_RESPONSE_WIRE_MAX_BYTES=_SMALLEST_ANSWER_LIMIT)
    elif case == "audit-row-cannot-be-stored":
        operator = operator.model_copy(update={"sub": "t" * (INDEX_TEXT_MAX_BYTES + 1)})
    elif case.startswith("over-the"):
        _set_limits(monkeypatch, DISPATCH_RATE_LIMIT_PER_MINUTE=_PER_MINUTE)
        _use_up_the_minute(store, operator)
    elif case == "all-slots-taken":
        _set_limits(monkeypatch, DISPATCH_MAX_CONCURRENT_OPS=1)
        retry, key = await dispatch_limits.acquire_dispatch_slot(
            operator.tenant_id, operator.sub, 1, 60
        )
        assert (retry, store.store[str(key)]) == (None, 1)
    return operator


def _answer(envelope: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """The status, the error code and the reason code of a preview or a call.

    A preview has no status ``denied``: it reads ``error`` there, and the
    code says what refused the call.
    """
    extras = envelope.get("extras") or {}
    status = "error" if envelope["status"] == "denied" else envelope["status"]
    return status, extras.get("error_code"), extras.get("reason_code")


def _steady(envelope: dict[str, Any]) -> dict[str, Any]:
    """The ``extras`` without the seconds to wait, which change while the test runs."""
    return {key: value for key, value in envelope["extras"].items() if key != "retry_after_seconds"}


async def _audit_rows(op_id: str) -> int:
    """How many audit rows the operation *op_id* has."""
    async with get_sessionmaker()() as session:
        query = select(func.count()).select_from(AuditLog).where(AuditLog.path == op_id)
        return int(await session.scalar(query) or 0)


async def _approval_requests() -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(ApprovalRequest)) or 0)


def _limit_counters(store: _Valkey) -> dict[str, Any]:
    return {key: value for key, value in store.store.items() if ":dispatch:" in key}


@_DOORS
@_KINDS
@pytest.mark.parametrize("case", list(_CASES))
@pytest.mark.usefixtures("reads")
async def test_the_preview_and_the_call_give_one_answer(
    client: TestClient,
    valkey: _Valkey,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    kind: PrincipalKind,
    case: str,
) -> None:
    op_id, params, expected = _CASES[case]
    _Caller.operator = await _prepare(case, _as(kind), valkey, monkeypatch)
    sent = {**params, "reveal_secret": True}
    counters = _limit_counters(valkey)

    preview = _send(client, door, "preview", op_id, sent)

    # A preview writes nothing and uses up nothing: it is not counted by the
    # per-minute limit and takes no slot. It shows no request and no value.
    assert await _audit_rows(op_id) == 0
    assert await _approval_requests() == 0
    assert _limit_counters(valkey) == counters
    assert _REQUEST_KEYS.isdisjoint(preview)
    assert SECRET_VALUE not in str(preview)

    call = _send(client, door, "call", op_id, sent)

    assert _answer(preview) == _answer(call), (preview, call)
    assert _answer(preview)[:2] == expected, preview
    assert _steady(preview) == _steady(call)
    assert await _approval_requests() == 0
    if expected[1] == "invalid_params":
        assert preview["error"] == call["error"]
    if case == "eleven-wrong-params":
        # The call shows ten errors and counts the rest. So does the preview.
        assert len(preview["extras"]["validation_errors"]) == 10
        assert preview["extras"]["validation_errors_suppressed"] == 1
    if case == "all-slots-taken":
        assert preview["extras"]["kind"] == call["extras"]["kind"] == "concurrency"
    if case == "over-the-per-minute-limit":
        # Only the call is counted as a request.
        assert preview["extras"]["kind"] == call["extras"]["kind"] == "rate"
        assert max(_limit_counters(valkey).values()) == _PER_MINUTE + 1
    if case == "reveal-refused":
        agent = kind is PrincipalKind.AGENT
        assert _answer(call)[2] == ("agent_reveal_refused" if agent else "reveal_console_only")
