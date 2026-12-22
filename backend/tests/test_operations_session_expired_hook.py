# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A connector can say that an answer means "the login session ended".

The dispatcher drops the kept session, also for a 4xx status that is not in
the known set (a product that answers an ended session with 403 and a body
of its own). It signs in again and repeats the call once only when that
cannot send a change twice: a ``safe`` operation, or an ingested operation
with one request. It never loops. A typed write, a multi-step operation and
an approved call that is not ``safe`` are not sent again. A real 403, a 5xx and a connector with
no hook behave as before.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
import structlog.testing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.login_mark import mark_operation_sent
from meho_backplane.connectors._shared.vcf_auth import AUTH_REASON_MISSING_RIGHT, ConnectorAuthError
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.flight_recorder import capture
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._errors import result_connector_auth_failed
from meho_backplane.operations._handler_resolve import get_or_create_connector_instance
from meho_backplane.operations._session_expired_hook import (
    mark_session_relogin,
    session_expired_by_hook,
)
from meho_backplane.operations.approval_queue import (
    ApprovalResultState,
    result_state_of_envelope,
)
from meho_backplane.operations.failed_call import FailedCallCapture, failed_call_capture_var
from meho_backplane.settings import get_settings
from tests._confirmed_facts import confirmed_facts
from tests.test_operations_connector_auth_failed import (
    _FakeTarget,
    _Http401Connector,
    _make_http_status_error,
    _make_operator,
)

_OP_ID = "GET:/api/v2/events"
_EXPIRED_BODY = {"error": "session-ended", "code": "SESSION_GONE"}
_REAL_403_BODY = {"message": "Resource not accessible by integration"}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


class _NoHook403Connector(_Http401Connector):
    """First call: 403 with the product's body. Later calls: ok. No hook."""

    impl_id = "vcfops-rest-nohook"
    first_status: ClassVar[int] = 403
    first_body: ClassVar[dict[str, Any]] = _EXPIRED_BODY
    #: Calls that answer with the status and body above (``None``: every call).
    failing_calls: ClassVar[int | None] = 1
    #: The error the sign-in (the second call) raises instead of answering.
    login_error: ClassVar[ConnectorAuthError | None] = None

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.invalidations = 0

    def _next(self) -> dict[str, Any]:
        self.calls += 1
        if self.calls == 2 and self.login_error is not None:
            raise self.login_error
        mark_operation_sent()
        if self.failing_calls is None or self.calls <= self.failing_calls:
            raise _make_http_status_error(
                headers={"Content-Type": "application/json"},
                json_body=self.first_body,
                status_code=self.first_status,
            )
        return {"ok": True}

    async def _request_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        return self._next()

    async def _post_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        return self._next()

    async def invalidate_session(self, target: Any, *, rejected: Any = None) -> None:
        self.invalidations += 1


class _HookConnector(_NoHook403Connector):
    """The same, with the hook: the product's body means the session ended."""

    impl_id = "vcfops-rest-hook"

    def is_session_expired(self, response: httpx.Response) -> bool:
        return response.status_code == 403 and response.json().get("code") == "SESSION_GONE"


class _HookRecoversConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-recovers"


class _HookNeverRecoversConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-never"
    failing_calls: ClassVar[int | None] = None


class _HookOtherStatusAfterSignInConnector(_HookConnector):
    """The first call gets 403, the repeat after the fresh sign-in gets 440.

    Both answers carry the product's "session ended" body.
    """

    impl_id = "vcfops-rest-hook-other-status"
    failing_calls: ClassVar[int | None] = None

    def _next(self) -> dict[str, Any]:
        if self.calls >= 1:
            self.calls += 1
            mark_operation_sent()
            raise _make_http_status_error(
                headers={"Content-Type": "application/json"},
                json_body=self.first_body,
                status_code=440,
            )
        return super()._next()

    def is_session_expired(self, response: httpx.Response) -> bool:
        return response.json().get("code") == "SESSION_GONE"


class _HookLoginRefusedConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-refused"
    login_error: ClassVar[ConnectorAuthError | None] = ConnectorAuthError(
        "login refused",
        status_code=401,
        cause="session_establish_401",
        target_name="lab-target",
    )


class _Status401LoginRefusedConnector(_NoHook403Connector):
    impl_id = "vcfops-rest-401-login-refused"
    first_status: ClassVar[int] = 401
    login_error: ClassVar[ConnectorAuthError | None] = ConnectorAuthError(
        "login refused",
        status_code=401,
        cause="session_establish_401",
        target_name="lab-target",
    )


class _HookLoginMissingRightConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-missing-right"
    login_error: ClassVar[ConnectorAuthError | None] = ConnectorAuthError(
        "login took the credential, but the account lacks a right",
        status_code=403,
        cause="session_establish_403",
        target_name="lab-target",
        reason=AUTH_REASON_MISSING_RIGHT,
    )


class _HookRefusedAfterSignInConnector(_HookConnector):
    """The fresh sign-in works; the repeated operation is then refused."""

    impl_id = "vcfops-rest-hook-refused-after-signin"
    login_error: ClassVar[ConnectorAuthError | None] = ConnectorAuthError(
        "the operation was refused after the sign-in",
        status_code=401,
        cause="session_dispatch_401_after_relogin",
        target_name="lab-target",
        stage="after_relogin",
    )


class _HookRefusedCallAfterSignInConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-refused-call-after-signin"
    login_error: ClassVar[ConnectorAuthError | None] = ConnectorAuthError(
        "the call was refused on the fresh session",
        status_code=403,
        cause="call_403",
        target_name="lab-target",
        stage="call",
    )


class _HookRealForbiddenConnector(_HookConnector):
    """A real 403: the body is not the product's "session ended" body."""

    impl_id = "vcfops-rest-hook-real403"
    first_body: ClassVar[dict[str, Any]] = _REAL_403_BODY
    failing_calls: ClassVar[int | None] = None


class _HookRaisesConnector(_HookConnector):
    impl_id = "vcfops-rest-hook-raises"
    failing_calls: ClassVar[int | None] = None

    def is_session_expired(self, response: httpx.Response) -> bool:
        raise ValueError("body is not json")


class _NoHookRealForbiddenConnector(_NoHook403Connector):
    impl_id = "vcfops-rest-nohook-real403"
    failing_calls: ClassVar[int | None] = None


class _HookServerErrorConnector(_HookConnector):
    """A hook that says yes to everything, and a 503 answer."""

    impl_id = "vcfops-rest-hook-503"
    first_status: ClassVar[int] = 503
    failing_calls: ClassVar[int | None] = None

    def is_session_expired(self, response: httpx.Response) -> bool:
        return True


class _TypedWriteConnector(_HookConnector):
    """A typed handler that sends a write, then gets "session ended" on a read."""

    impl_id = "vcfops-typed-write"

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    async def write_then_read(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        self.writes += 1
        return self._next()


class _CompositeWriteConnector(_TypedWriteConnector):
    impl_id = "vcfops-composite-write"


class _Status401Connector(_TypedWriteConnector):
    """The known session-ended status (401): no hook is needed for it."""

    impl_id = "vcfops-status-401"
    first_status: ClassVar[int] = 401


_TYPED_REF = f"{__name__}._TypedWriteConnector.write_then_read"
_COMPOSITE_REF = f"{__name__}._composite_write_then_read"


async def _composite_write_then_read(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    connector: _TypedWriteConnector,
) -> dict[str, Any]:
    """A multi-step operation: a write step, then a read on the same session."""
    return await connector.write_then_read(target, params)


def _web_operator() -> Operator:
    """A person in the web interface: a ``caution`` call runs at once."""
    return _make_operator().model_copy(update={"web_session": True})


def _assert_not_resent(
    result: Any, connector: _NoHook403Connector, *, invalidations: int = 1
) -> None:
    assert result.status == "error"
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.extras["cause"] == "session_ended_403_not_resent"
    assert result.error is not None
    assert "the login session ended (HTTP 403)" in result.error
    assert "did not send the operation again" in result.error
    assert "auth/permission fault" not in result.error
    assert "may or may not have been made" in result.extras["remediation"]
    assert "A person must check the target first" in result.extras["remediation"]
    assert connector.calls == 1
    assert connector.invalidations == invalidations


async def _insert_descriptor(
    session: AsyncSession,
    impl_id: str,
    embedding: list[float],
    *,
    source_kind: str = "ingested",
    method: str = "GET",
    handler_ref: str | None = None,
    safety_level: str = "safe",
    op_id: str = _OP_ID,
    tags: list[str] | None = None,
) -> None:
    session.add(
        EndpointDescriptor(
            id=uuid.uuid4(),
            tenant_id=None,
            product="vcfops",
            version="9",
            impl_id=impl_id,
            op_id=op_id,
            source_kind=source_kind,
            method=method,
            path="/api/v2/events",
            handler_ref=handler_ref,
            summary="Events.",
            description="Session-ended test op.",
            tags=tags or [],
            parameter_schema={"type": "object", "properties": {}},
            response_schema=None,
            llm_instructions=None,
            safety_level=safety_level,
            requires_approval=False,
            is_enabled=True,
            embedding=embedding,
            custom_description=None,
            custom_notes=None,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            # A person confirmed the facts of an imported row, so the call does not wait for that.
            **(confirmed_facts(method) if source_kind == "ingested" else {}),
        )
    )
    await session.commit()


async def _run(
    cls: type[_NoHook403Connector],
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    operator: Operator | None = None,
    *,
    approved: bool = False,
    **descriptor: Any,
) -> tuple[Any, _NoHook403Connector]:
    register_connector_v2(product="vcfops", version="9", impl_id=cls.impl_id, cls=cls)
    await _insert_descriptor(
        session, cls.impl_id, stub_embedding_service.encode_one.return_value, **descriptor
    )
    result = await dispatch(
        operator=operator or _make_operator(),
        connector_id=f"{cls.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=approved,
    )
    connector = get_or_create_connector_instance(cls)
    assert isinstance(connector, _NoHook403Connector)
    return result, connector


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as fresh:
        rows = (await fresh.execute(select(AuditLog).where(AuditLog.path == _OP_ID))).scalars()
        return list(rows.all())


@pytest.mark.asyncio
async def test_hook_yes_signs_in_once_and_repeats_the_call(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookRecoversConnector, stub_embedding_service, session)

    assert result.status == "ok", result.error
    assert connector.calls == 2
    assert connector.invalidations == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["result_status"] == "ok"
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is True
    assert rows[0].payload["result_unknown"] is False
    assert rows[0].payload["session_relogin_status"] == 403


@pytest.mark.asyncio
async def test_hook_yes_and_same_answer_again_stops_with_a_clear_error(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookNeverRecoversConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert connector.calls == 2  # one first call, one repeat, no loop
    assert connector.invalidations == 1
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.extras["http_status"] == 403
    assert result.extras["cause"] == "session_dispatch_403_after_relogin"
    assert "accepted the new sign-in" in result.extras["remediation"]
    assert 'same "session ended" answer' in result.extras["remediation"]
    assert "refused the sign-in" not in result.extras["remediation"]
    assert "permission" not in result.extras["remediation"].lower()
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["result_status"] == "error"
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is True
    assert rows[0].payload["result_unknown"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "final_status"),
    [(_HookNeverRecoversConnector, 403), (_HookOtherStatusAfterSignInConnector, 440)],
)
async def test_same_answer_after_sign_in_gives_the_check_the_final_status(
    cls: type[_NoHook403Connector],
    final_status: int,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
) -> None:
    """A check whose repeat after a fresh sign-in ends the same way gets the repeat's status."""
    capture = FailedCallCapture()
    token = failed_call_capture_var.set(capture)
    try:
        result, connector = await _run(cls, stub_embedding_service, session)
    finally:
        failed_call_capture_var.reset(token)

    assert result.status == "error"
    assert result.extras["cause"].endswith("_after_relogin")
    assert connector.calls == 2
    assert capture.call is not None
    assert capture.call.http_status == final_status
    assert capture.call.phase is None


@pytest.mark.asyncio
async def test_hook_yes_and_refused_sign_in_makes_one_try_and_a_clear_error(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookLoginRefusedConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert connector.calls == 2  # the second call is the refused sign-in
    assert connector.invalidations == 1
    assert result.extras["error_code"] == "connector_auth_failed"
    assert "refused the sign-in" in result.extras["remediation"]
    assert "locked" in result.extras["remediation"]
    assert "permission" not in result.extras["remediation"].lower()
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is False
    assert rows[0].payload["result_unknown"] is False
    assert rows[0].payload["session_relogin_status"] == 403


@pytest.mark.asyncio
async def test_hook_yes_and_missing_right_sign_in_gets_the_missing_right_advice(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookLoginMissingRightConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert connector.calls == 2  # the second call is the failed sign-in
    assert connector.invalidations == 1
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.error is not None
    assert result.error.startswith("connector_auth_failed: the account lacks a right it needs")
    assert "password is wrong" not in result.error
    assert "password is wrong" not in result.extras["remediation"]
    assert "give the account" in result.extras["remediation"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cls", [_HookRefusedAfterSignInConnector, _HookRefusedCallAfterSignInConnector]
)
async def test_operation_refused_after_a_sign_in_that_worked_gets_no_password_advice(
    cls: type[_NoHook403Connector], stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(cls, stub_embedding_service, session)

    assert result.status == "error"
    assert connector.calls == 2
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.error is not None
    for text in (result.error, result.extras["remediation"]):
        assert "password" not in text.lower()
        assert "stale or wrong" not in text
        assert "restage it" not in text.lower()
        assert "refused the sign-in" not in text


@pytest.mark.asyncio
async def test_hook_no_keeps_the_insufficient_permission_answer(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookRealForbiddenConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert result.extras["error_code"] == "connector_http_403"
    assert connector.calls == 1
    assert connector.invalidations == 0
    rows = await _audit_rows()
    assert "session_relogin" not in rows[0].payload


@pytest.mark.asyncio
async def test_hook_that_raises_counts_as_no(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_HookRaisesConnector, stub_embedding_service, session)

    assert result.extras["error_code"] == "connector_http_403"
    assert connector.calls == 1
    assert connector.invalidations == 0


@pytest.mark.asyncio
async def test_connector_without_hook_behaves_as_before(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_NoHookRealForbiddenConnector, stub_embedding_service, session)

    assert result.extras["error_code"] == "connector_http_403"
    assert connector.calls == 1
    assert connector.invalidations == 0


def test_session_expired_by_hook_edge_inputs() -> None:
    with structlog.testing.capture_logs() as logs:
        _check_hook_edge_inputs(logs)


def _check_hook_edge_inputs(logs: list[Any]) -> None:
    response = httpx.Response(
        403, json=_EXPIRED_BODY, request=httpx.Request("GET", "https://x.test")
    )
    assert session_expired_by_hook(None, response) is False
    assert session_expired_by_hook(object(), response) is False
    assert session_expired_by_hook(_HookConnector(), response) is True
    # Only an exact True counts: a truthy non-bool answer is "no".
    connector = _HookConnector()
    connector.is_session_expired = lambda _r: "yes"  # type: ignore[method-assign, assignment, return-value]
    assert session_expired_by_hook(connector, response) is False
    assert any(
        e["event"] == "session_expired_hook_bad_answer" and e["answer_type"] == "str" for e in logs
    )
    empty = httpx.Response(403, request=httpx.Request("GET", "https://x.test"))
    assert (
        session_expired_by_hook(_HookConnector(), empty) is False
    )  # body is not json -> raises -> no


@pytest.mark.asyncio
async def test_ingested_write_with_one_request_is_repeated_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _HookRecoversConnector,
        stub_embedding_service,
        session,
        _web_operator(),
        method="POST",
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.calls == 2
    assert connector.invalidations == 1


@pytest.mark.asyncio
async def test_typed_write_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _TypedWriteConnector,
        stub_embedding_service,
        session,
        _web_operator(),
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="caution",
    )

    _assert_not_resent(result, connector)
    assert isinstance(connector, _TypedWriteConnector)
    assert connector.writes == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["result_status"] == "error"
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is False
    assert rows[0].payload["result_unknown"] is True
    assert rows[0].payload["session_relogin_status"] == 403


@pytest.mark.asyncio
async def test_multi_step_operation_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _CompositeWriteConnector,
        stub_embedding_service,
        session,
        _web_operator(),
        source_kind="composite",
        handler_ref=_COMPOSITE_REF,
        safety_level="caution",
    )

    _assert_not_resent(result, connector)
    assert isinstance(connector, _TypedWriteConnector)
    assert connector.writes == 1


@pytest.mark.asyncio
async def test_approved_call_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    """One approval is one run, also for an ingested write with one request."""
    result, connector = await _run(
        _HookRecoversConnector,
        stub_embedding_service,
        session,
        approved=True,
        method="POST",
        safety_level="caution",
    )

    # One drop before the send (fresh login), one after the refusal.
    _assert_not_resent(result, connector, invalidations=2)


@pytest.mark.asyncio
async def test_safe_typed_read_is_repeated_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _TypedWriteConnector,
        stub_embedding_service,
        session,
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="safe",
    )

    assert result.status == "ok", result.error
    assert connector.calls == 2
    assert connector.invalidations == 1


@pytest.mark.asyncio
async def test_server_error_never_asks_the_hook(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    """After a 5xx the call may have run, so it is never repeated."""
    result, connector = await _run(_HookServerErrorConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert result.extras["error_code"] == "connector_error"
    assert connector.calls == 1
    assert connector.invalidations == 0


def _assert_401_not_resent(
    result: Any, connector: _NoHook403Connector, *, invalidations: int = 1
) -> None:
    assert result.status == "error"
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.extras["cause"] == "session_ended_401_not_resent"
    assert "may or may not have been made" in result.extras["remediation"]
    assert connector.calls == 1
    assert connector.invalidations == invalidations


@pytest.mark.asyncio
async def test_401_on_a_safe_read_is_repeated_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(_Status401Connector, stub_embedding_service, session)

    assert result.status == "ok", result.error
    assert connector.calls == 2
    assert connector.invalidations == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is True
    assert rows[0].payload["result_unknown"] is False
    assert rows[0].payload["session_relogin_status"] == 401


@pytest.mark.asyncio
async def test_401_and_refused_sign_in_marks_session_resent_false(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    """When the 401 re-login itself is refused, the read was not sent again."""
    result, connector = await _run(_Status401LoginRefusedConnector, stub_embedding_service, session)

    assert result.status == "error"
    assert connector.calls == 2  # the second call is the refused sign-in
    assert connector.invalidations == 1
    assert result.extras["error_code"] == "connector_auth_failed"
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is False
    assert rows[0].payload["result_unknown"] is False
    assert rows[0].payload["session_relogin_status"] == 401


@pytest.mark.asyncio
async def test_401_on_an_ingested_write_with_one_request_is_repeated_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _Status401Connector,
        stub_embedding_service,
        session,
        _web_operator(),
        method="POST",
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.calls == 2


@pytest.mark.asyncio
async def test_401_on_a_typed_write_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _Status401Connector,
        stub_embedding_service,
        session,
        _web_operator(),
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="caution",
    )

    _assert_401_not_resent(result, connector)
    assert isinstance(connector, _TypedWriteConnector)
    assert connector.writes == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["session_relogin"] is True
    assert rows[0].payload["session_resent"] is False
    assert rows[0].payload["result_unknown"] is True
    assert rows[0].payload["session_relogin_status"] == 401


@pytest.mark.asyncio
async def test_401_on_a_multi_step_operation_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    class _Composite401(_Status401Connector):
        impl_id = "vcfops-composite-401"

    result, connector = await _run(
        _Composite401,
        stub_embedding_service,
        session,
        _web_operator(),
        source_kind="composite",
        handler_ref=_COMPOSITE_REF,
        safety_level="caution",
    )

    _assert_401_not_resent(result, connector)
    assert isinstance(connector, _TypedWriteConnector)
    assert connector.writes == 1


@pytest.mark.asyncio
async def test_401_on_an_approved_call_is_not_sent_again(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _Status401Connector,
        stub_embedding_service,
        session,
        approved=True,
        method="POST",
        safety_level="caution",
    )

    _assert_401_not_resent(result, connector, invalidations=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [_Status401Connector, _HookRecoversConnector])
async def test_safe_read_in_an_approved_run_is_repeated_once(
    cls: type[_NoHook403Connector], stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    """A ``safe`` read changes nothing, so a run after an approval may repeat it."""
    result, connector = await _run(
        cls, stub_embedding_service, session, approved=True, safety_level="safe"
    )

    assert result.status == "ok", result.error
    assert connector.calls == 2
    assert connector.invalidations == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["session_resent"] is True
    assert rows[0].payload["result_unknown"] is False


@pytest.mark.parametrize("resent", [True, False])
def test_session_relogin_span(resent: bool) -> None:
    scope = capture._CaptureScope(audit_id=uuid.uuid4(), tenant_id=uuid.uuid4(), target_id=None)
    token = capture._active_capture_var.set(scope)
    try:
        mark_session_relogin(403, resent=resent)
    finally:
        capture._active_capture_var.reset(token)

    assert [(span.span_kind, span.name) for span in scope.spans] == [("typed", "session_relogin")]
    attributes = scope.spans[0].attributes
    assert attributes["rejected_status"] == 403
    assert attributes["resent"] is resent
    assert attributes["session_relogin"] is True


# ---------------------------------------------------------------------------
# An approved change starts with a fresh login; a refusal after the send is
# an outcome MEHO cannot judge.
# ---------------------------------------------------------------------------

_CHILD_OPS = ("POST:/api/v2/child-a", "POST:/api/v2/child-b")


class _SendsOkConnector(_TypedWriteConnector):
    """Every call is accepted: the send itself works."""

    impl_id = "vcfops-sends-ok"
    failing_calls: ClassVar[int | None] = 0


class _SendsOkCompositeConnector(_SendsOkConnector):
    impl_id = "vcfops-sends-ok-composite"


class _SignInRefusedConnector(_SendsOkConnector):
    """The first call raises the refused sign-in, so nothing was sent."""

    impl_id = "vcfops-sign-in-refused"

    def _next(self) -> dict[str, Any]:
        self.calls += 1
        raise ConnectorAuthError(
            "login refused",
            status_code=401,
            cause="session_establish_401",
            target_name="lab-target",
        )


async def _two_child_writes(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    connector: _SendsOkConnector,
) -> dict[str, Any]:
    """A multi-step operation: two write steps, each its own dispatch."""
    for child_op in _CHILD_OPS:
        child = await dispatch(
            operator=operator,
            connector_id=f"{connector.impl_id}-9",
            op_id=child_op,
            target=target,
            params={},
        )
        assert child.status == "ok", child.error
    return {"ok": True}


_TWO_CHILD_REF = f"{__name__}._two_child_writes"


@pytest.mark.asyncio
async def test_approved_ingested_change_logs_in_fresh_and_is_sent_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _SendsOkConnector,
        stub_embedding_service,
        session,
        approved=True,
        method="POST",
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.invalidations == 1
    assert connector.calls == 1


@pytest.mark.asyncio
async def test_approved_typed_change_logs_in_fresh_and_is_sent_once(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _SendsOkConnector,
        stub_embedding_service,
        session,
        approved=True,
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.invalidations == 1
    assert connector.calls == 1


@pytest.mark.asyncio
async def test_approved_multi_step_operation_drops_the_login_once_for_all_steps(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    cls = _SendsOkCompositeConnector
    for child_op in _CHILD_OPS:
        await _insert_descriptor(
            session,
            cls.impl_id,
            stub_embedding_service.encode_one.return_value,
            source_kind="typed",
            handler_ref=_TYPED_REF,
            safety_level="caution",
            op_id=child_op,
        )

    result, connector = await _run(
        cls,
        stub_embedding_service,
        session,
        _web_operator(),
        approved=True,
        source_kind="composite",
        handler_ref=_TWO_CHILD_REF,
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.calls == 2  # both steps were sent
    assert connector.invalidations == 1  # one fresh login, not one per step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("approved", "safety_level"),
    [(True, "safe"), (False, "caution")],
    ids=["approved-read", "change-that-did-not-wait"],
)
async def test_read_and_unapproved_change_keep_the_stored_login(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    approved: bool,
    safety_level: str,
) -> None:
    result, connector = await _run(
        _SendsOkConnector,
        stub_embedding_service,
        session,
        _web_operator(),
        approved=approved,
        method="POST" if safety_level != "safe" else "GET",
        safety_level=safety_level,
    )

    assert result.status == "ok", result.error
    assert connector.invalidations == 0
    assert connector.calls == 1


@pytest.mark.asyncio
async def test_approved_change_refused_after_the_send_is_an_unknown_outcome(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _Status401Connector,
        stub_embedding_service,
        session,
        approved=True,
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="caution",
    )

    assert connector.calls == 1  # sent once, never again
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.extras["execution_outcome"] == "uncertain"
    assert result.extras["retry"] is False
    state = result_state_of_envelope(result.model_dump(mode="json"))
    assert state is ApprovalResultState.UNCERTAIN
    text = f"{result.error} {result.extras['remediation']}"
    assert "may or may not have been made" in text
    assert "A person must check the target first" in text
    assert "Then make a new request" in text
    assert "re-run" not in text.lower()
    assert "rerun" not in text.lower()


@pytest.mark.asyncio
async def test_refused_sign_in_before_the_send_stays_a_plain_failure(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result, connector = await _run(
        _SignInRefusedConnector,
        stub_embedding_service,
        session,
        approved=True,
        source_kind="typed",
        handler_ref=_TYPED_REF,
        safety_level="caution",
    )

    assert connector.calls == 1
    assert result.extras["error_code"] == "connector_auth_failed"
    assert "execution_outcome" not in result.extras
    assert "retry" not in result.extras
    state = result_state_of_envelope(result.model_dump(mode="json"))
    assert state is ApprovalResultState.FAILED


@pytest.mark.asyncio
async def test_failing_drop_hook_does_not_stop_the_send(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    class _DropFails(_SendsOkConnector):
        impl_id = "vcfops-drop-fails"

        async def invalidate_session(self, target: Any, *, rejected: Any = None) -> None:
            raise RuntimeError("cannot drop")

    result, connector = await _run(
        _DropFails,
        stub_embedding_service,
        session,
        approved=True,
        method="POST",
        safety_level="caution",
    )

    assert result.status == "ok", result.error
    assert connector.calls == 1


_RETRY_WORDS = ("retry", "try again", "call again")


def _asks_for_a_retry(text: str) -> bool:
    lowered = text.lower().replace("did not try again", "")
    return any(word in lowered for word in _RETRY_WORDS)


def test_unknown_outcome_after_401_without_a_session_hook_asks_for_no_retry() -> None:
    """A change answered with 401 by a connector without a session hook."""
    target = _FakeTarget(name="lab-target", host="vcfops.example.test")
    target.secret_ref = "kv/lab-target"

    result = result_connector_auth_failed(
        "POST:/api/v1/things", _make_http_status_error(), target, 1.0, changes_target=True
    )

    assert result.extras["execution_outcome"] == "uncertain"
    assert result.extras["retry"] is False
    for text in (result.error or "", result.extras["remediation"]):
        assert not _asks_for_a_retry(text), text
        assert "A person must check the target first" in text
        assert "Then make a new request" in text
    assert "meho vault kv put" in result.extras["remediation"]


@pytest.mark.parametrize(
    "remediation",
    [
        "Check the account on the product, then retry.",
        "Try again. If it fails again, check the account on the product.",
        "Fix the role, then call again.",
    ],
)
def test_unknown_outcome_drops_the_retry_advice_of_the_connector(remediation: str) -> None:
    exc = ConnectorAuthError(
        "refused",
        status_code=401,
        cause="session_dispatch_401",
        target_name="lab-target",
        remediation=remediation,
        stage="call",
    )

    result = result_connector_auth_failed(
        "POST:/api/v1/things", exc, _FakeTarget(), 1.0, changes_target=True
    )

    assert result.extras["execution_outcome"] == "uncertain"
    for text in (result.error or "", result.extras["remediation"]):
        assert not _asks_for_a_retry(text), text
        assert "A person must check the target first" in text


def test_refused_login_before_the_send_keeps_its_retry_advice() -> None:
    exc = ConnectorAuthError(
        "login refused",
        status_code=401,
        cause="session_establish_401",
        target_name="lab-target",
        remediation="Check the account on the product, then retry.",
    )

    result = result_connector_auth_failed(
        "POST:/api/v1/things", exc, _FakeTarget(), 1.0, changes_target=True
    )

    assert "execution_outcome" not in result.extras
    assert result.extras["remediation"] == "Check the account on the product, then retry."


class _RealHttpRetryConnector(HttpConnector):
    """Real HttpConnector path for testing pre-send vs post-send retry failures."""

    product = "vcfops"
    accepts_ingested_operations = True
    version = "9"
    impl_id = "vcfops-real-http-retry"
    supported_version_range = ">=9,<10"
    hook_403: ClassVar[bool] = False
    login_fails_with: ClassVar[Exception | None] = None
    second_send_outcome: ClassVar[str] = "ok"

    def __init__(self) -> None:
        super().__init__()
        self.auth_calls = 0
        self.op_requests = 0

    def is_session_expired(self, response: httpx.Response) -> bool:
        return (
            self.hook_403
            and response.status_code == 403
            and response.json().get("code") == "SESSION_GONE"
        )

    def _base_url(self, target: Any) -> str:
        return "https://retry-test.invalid"

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        self.auth_calls += 1
        if self.auth_calls >= 2 and self.login_fails_with is not None:
            raise self.login_fails_with
        return {"Authorization": f"Bearer tok-{self.auth_calls}"}

    def _transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            if self.second_send_outcome == "local_protocol_error":
                raise httpx.LocalProtocolError("illegal header value", request=request)
            if self.second_send_outcome == "pool_timeout":
                raise httpx.PoolTimeout("connection pool exhausted", request=request)
            if self.second_send_outcome == "connect_timeout":
                raise httpx.ConnectTimeout("timed out connecting", request=request)
            if self.second_send_outcome == "connect_error":
                raise httpx.ConnectError("connection refused", request=request)
            if self.second_send_outcome == "read_timeout":
                raise httpx.ReadTimeout("timed out reading body", request=request)
            if self.second_send_outcome == "invalid_json":
                return httpx.Response(200, content=b"{not-json", request=request)
            if self.second_send_outcome == "malformed_redirect_invalid_url":
                return httpx.Response(302, headers={"Location": "https:path"}, request=request)
            if self.second_send_outcome == "malformed_redirect_idna":
                return httpx.Response(
                    302,
                    headers={"Location": "https://xn--a.example.com/path"},
                    request=request,
                )
            return httpx.Response(200, json={"ok": True}, request=request)

        return httpx.MockTransport(handler)

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=self._transport(),
        )

    async def invalidate_session(self, target: Any, *, rejected: Any = None) -> None:
        return None

    async def fingerprint(self, target: Any, operator: Operator) -> Any:
        raise NotImplementedError

    async def probe(self, target: Any, operator: Operator) -> Any:
        raise NotImplementedError

    async def execute(
        self, target: Any, op_id: str, params: dict[str, Any], operator: Operator
    ) -> Any:
        raise NotImplementedError


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
@pytest.mark.parametrize(
    ("login_err", "second_outcome", "expect_resent", "expect_transport_calls"),
    [
        (RuntimeError("login boom before send"), "ok", False, 1),
        (None, "local_protocol_error", False, 2),
        (None, "pool_timeout", False, 2),
        (None, "connect_timeout", False, 2),
        (None, "connect_error", False, 2),
        (None, "read_timeout", True, 2),
        (None, "invalid_json", True, 2),
        (None, "malformed_redirect_invalid_url", True, 2),
        (None, "malformed_redirect_idna", True, 2),
    ],
    ids=[
        "pre_send_login_error",
        "pre_send_local_protocol_error",
        "pre_send_pool_timeout",
        "pre_send_connect_timeout",
        "pre_send_connect_error",
        "post_send_read_timeout",
        "post_send_invalid_json",
        "post_send_malformed_redirect_invalid_url",
        "post_send_malformed_redirect_idna",
    ],
)
async def test_session_resent_matches_actual_send_on_retry_failures(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
    login_err: Exception | None,
    second_outcome: str,
    expect_resent: bool,
    expect_transport_calls: int,
) -> None:
    """Audit session_resent is true iff the repeated operation request actually went out."""

    class _CaseConnector(_RealHttpRetryConnector):
        impl_id = f"vcfops-real-http-retry-{hook_403}-{second_outcome}-{login_err is not None}"

    _CaseConnector.hook_403 = hook_403
    _CaseConnector.login_fails_with = login_err
    _CaseConnector.second_send_outcome = second_outcome

    register_connector_v2(
        product="vcfops", version="9", impl_id=_CaseConnector.impl_id, cls=_CaseConnector
    )
    await _insert_descriptor(
        session, _CaseConnector.impl_id, stub_embedding_service.encode_one.return_value
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _RealHttpRetryConnector)

    assert result.status == "error"
    assert connector.op_requests >= expect_transport_calls
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is expect_resent
    assert row.payload["result_unknown"] is False


class _PagedRetryConnector(_RealHttpRetryConnector):
    """Multi-page safe read whose retry sends page 1 successfully then fails on page 2."""

    page2_error: ClassVar[str] = "connect_error"

    def _transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            if self.op_requests == 2:
                return httpx.Response(200, json={"page": 1, "items": ["a"]}, request=request)
            if self.page2_error == "connect_error":
                raise httpx.ConnectError("dropped before page 2", request=request)
            if self.page2_error == "connect_timeout":
                raise httpx.ConnectTimeout("connect timeout on page 2", request=request)
            raise httpx.PoolTimeout("pool timeout on page 2", request=request)

        return httpx.MockTransport(handler)

    async def paged_read(self, target: Any, params: dict[str, Any], operator: Operator) -> Any:
        headers = await self.auth_headers(target, operator)
        client = await self._http_client(target)
        try:
            r1 = await client.get("/api/items?page=1", headers=headers)
            r1.raise_for_status()
            r2 = await client.get("/api/items?page=2", headers=headers)
            r2.raise_for_status()
            return {"items": [*r1.json()["items"], *r2.json()["items"]]}
        finally:
            await client.aclose()


_PAGED_TYPED_REF = f"{__name__}._PagedRetryConnector.paged_read"


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
@pytest.mark.parametrize("page2_error", ["connect_error", "connect_timeout", "pool_timeout"])
async def test_session_resent_stays_true_when_later_page_hits_connect_or_pool_error(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
    page2_error: str,
) -> None:
    """A pre-send error on page 2 must not erase an already-sent page 1."""

    class _CaseConnector(_PagedRetryConnector):
        impl_id = f"vcfops-paged-retry-{hook_403}-{page2_error}"

    _CaseConnector.hook_403 = hook_403
    _CaseConnector.page2_error = page2_error

    register_connector_v2(
        product="vcfops", version="9", impl_id=_CaseConnector.impl_id, cls=_CaseConnector
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
        source_kind="typed",
        handler_ref=_PAGED_TYPED_REF,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _PagedRetryConnector)

    assert result.status == "error"
    assert connector.op_requests == 3  # expired attempt + page 1 + failed page 2
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is True
    assert row.payload["result_unknown"] is False


class _HookBlockedRetryConnector(_RealHttpRetryConnector):
    """Real _SameOriginRedirectClient whose request hook raises PrincipalBlockedStepError."""

    block_on_request_index: ClassVar[int] = 2

    def __init__(self) -> None:
        super().__init__()
        self.hook_calls = 0

    def _transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            return httpx.Response(
                200, json={"page": self.op_requests - 1, "items": ["a"]}, request=request
            )

        return httpx.MockTransport(handler)

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.auth.principal_block import PrincipalBlockedStepError
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _request_hook(_request: httpx.Request) -> None:
            self.hook_calls += 1
            if self.hook_calls == self.block_on_request_index:
                raise PrincipalBlockedStepError(unavailable=False)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=self._transport(),
            event_hooks={"request": [_request_hook]},
        )

    async def paged_read(self, target: Any, params: dict[str, Any], operator: Operator) -> Any:
        headers = await self.auth_headers(target, operator)
        client = await self._http_client(target)
        try:
            r1 = await client.get("/api/items?page=1", headers=headers)
            r1.raise_for_status()
            r2 = await client.get("/api/items?page=2", headers=headers)
            r2.raise_for_status()
            return {"items": [*r1.json()["items"], *r2.json()["items"]]}
        finally:
            await client.aclose()


_HOOK_BLOCKED_TYPED_REF = f"{__name__}._HookBlockedRetryConnector.paged_read"


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
@pytest.mark.parametrize(
    ("block_index", "expect_resent", "expect_transport_calls"),
    [
        (2, False, 1),  # blocked before first retry send (0 retry transport calls)
        (3, True, 2),  # page 1 completed on retry, then blocked before page 2
    ],
    ids=["blocked_before_first_retry_send", "blocked_after_page1_completed"],
)
async def test_session_resent_respects_request_hook_principal_block_on_retry(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
    block_index: int,
    expect_resent: bool,
    expect_transport_calls: int,
) -> None:
    """Request hook PrincipalBlockedStepError before transport must not flip session_resent."""

    class _CaseConnector(_HookBlockedRetryConnector):
        impl_id = f"vcfops-hook-blocked-retry-{hook_403}-{block_index}"

    _CaseConnector.hook_403 = hook_403
    _CaseConnector.block_on_request_index = block_index

    register_connector_v2(
        product="vcfops", version="9", impl_id=_CaseConnector.impl_id, cls=_CaseConnector
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
        source_kind="typed",
        handler_ref=_HOOK_BLOCKED_TYPED_REF,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _HookBlockedRetryConnector)

    assert result.status == "denied"
    assert connector.op_requests == expect_transport_calls
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is expect_resent
    assert row.payload["result_unknown"] is False


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_stays_true_for_operation_nested_in_login_request(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """An operation sent inside login_request() still marks session_resent=True after sending."""
    from meho_backplane.connectors._shared.login_mark import login_request

    class _NestedLoginOpConnector(_RealHttpRetryConnector):
        impl_id = f"vcfops-nested-login-op-{hook_403}"

    _NestedLoginOpConnector.hook_403 = hook_403
    _NestedLoginOpConnector.second_send_outcome = "invalid_json"

    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_NestedLoginOpConnector.impl_id,
        cls=_NestedLoginOpConnector,
    )
    await _insert_descriptor(
        session,
        _NestedLoginOpConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    with login_request():
        result = await dispatch(
            operator=_make_operator(),
            connector_id=f"{_NestedLoginOpConnector.impl_id}-9",
            op_id=_OP_ID,
            target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
            params={},
            _approved=False,
        )
    connector = get_or_create_connector_instance(_NestedLoginOpConnector)
    assert isinstance(connector, _NestedLoginOpConnector)
    assert result.status == "error"
    assert connector.op_requests == 2
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is True
    assert row.payload["result_unknown"] is False


class _BuildClientRetryConnector(_RealHttpRetryConnector):
    """Typed safe read using kit.build_http_client for both login and operation traffic."""

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.connectors._shared.http_client import build_http_client

        return build_http_client(
            base_url="https://retry-test.invalid",
            transport=self._transport(),
        )

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        from meho_backplane.connectors._shared.http_client import build_http_client
        from meho_backplane.connectors._shared.login_mark import login_request

        self.auth_calls += 1
        # Simulate a real login HTTP round-trip inside login_request(): must not flip
        # session_resent on its own when the subsequent operation fails pre-send.
        with login_request():
            login_transport = httpx.MockTransport(
                lambda req: httpx.Response(200, json={"token": f"tok-{self.auth_calls}"})
            )
            async with build_http_client(
                base_url="https://retry-test.invalid",
                transport=login_transport,
            ) as login_client:
                await login_client.post("/api/login")
        return {"Authorization": f"Bearer tok-{self.auth_calls}"}

    async def typed_read(self, target: Any, params: dict[str, Any], operator: Operator) -> Any:
        headers = await self.auth_headers(target, operator)
        async with await self._http_client(target) as client:
            resp = await client.get("/api/items", headers=headers)
            resp.raise_for_status()
            return resp.json()


_BUILD_CLIENT_TYPED_REF = f"{__name__}._BuildClientRetryConnector.typed_read"


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
@pytest.mark.parametrize(
    ("second_outcome", "expect_resent"),
    [
        ("connect_error", False),
        ("read_timeout", True),
        ("invalid_json", True),
    ],
    ids=["connect_error", "read_timeout", "invalid_json"],
)
async def test_session_resent_tracked_for_build_http_client(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
    second_outcome: str,
    expect_resent: bool,
) -> None:
    """Typed reads using kit.build_http_client record session_resent accurately on retry."""

    class _CaseConnector(_BuildClientRetryConnector):
        impl_id = f"vcfops-build-client-{hook_403}-{second_outcome}"

    _CaseConnector.hook_403 = hook_403
    _CaseConnector.second_send_outcome = second_outcome

    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
        source_kind="typed",
        handler_ref=_BUILD_CLIENT_TYPED_REF,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _BuildClientRetryConnector)
    assert result.status == "error"
    assert connector.op_requests == 2
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is expect_resent
    assert row.payload["result_unknown"] is False


class _RejectedKitLoginConnector(_BuildClientRetryConnector):
    """Typed safe read whose kit.build_http_client login returns 401 on retry."""

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        from meho_backplane.connectors._shared.http_client import build_http_client
        from meho_backplane.connectors._shared.login_mark import login_request

        self.auth_calls += 1
        status = 401 if self.auth_calls >= 2 else 200
        with login_request():
            login_transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    status, json={"token": f"tok-{self.auth_calls}"}, request=req
                )
            )
            async with build_http_client(
                base_url="https://retry-test.invalid",
                transport=login_transport,
            ) as login_client:
                resp = await login_client.post("/api/login")
                resp.raise_for_status()
        return {"Authorization": f"Bearer tok-{self.auth_calls}"}


_REJECTED_KIT_LOGIN_REF = f"{__name__}._RejectedKitLoginConnector.typed_read"


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_when_build_http_client_login_is_rejected(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """A rejected login via kit.build_http_client keeps session_resent False."""

    class _CaseConnector(_RejectedKitLoginConnector):
        impl_id = f"vcfops-rejected-kit-login-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
        source_kind="typed",
        handler_ref=_REJECTED_KIT_LOGIN_REF,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _RejectedKitLoginConnector)
    assert result.status == "error"
    assert connector.op_requests == 1
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


async def test_build_http_client_marks_sent_on_non_httpx_transport_error() -> None:
    """Non-httpx errors escaping after transport starts still mark sent."""
    from meho_backplane.connectors._shared.http_client import build_http_client
    from meho_backplane.connectors._shared.login_mark import track_operation_send

    class _PostWriteError(RuntimeError):
        pass

    def _fail_after_write(request: httpx.Request) -> httpx.Response:
        raise _PostWriteError("protocol mismatch after writing bytes")

    with track_operation_send() as sent:
        async with build_http_client(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_fail_after_write),
        ) as client:
            with pytest.raises(_PostWriteError):
                await client.post("/api/op", content=b"x")
    assert sent[0] is True


class _SyncStreamRetryConnector(_BuildClientRetryConnector):
    """Connector whose retry passes a sync iterator stream to AsyncClient."""

    async def typed_read(
        self,
        operator: Operator,
        target: Any,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        del operator, target, params
        self.op_requests += 1
        if self.op_requests == 1:
            req = httpx.Request("GET", "https://retry-test.invalid/api/op")
            if self.hook_403:
                resp = httpx.Response(403, json=_EXPIRED_BODY, request=req)
            else:
                resp = httpx.Response(401, json={"error": "expired"}, request=req)
            raise httpx.HTTPStatusError("expired", request=req, response=resp)

        from meho_backplane.connectors._shared.http_client import build_http_client

        def _never_called(request: httpx.Request) -> httpx.Response:
            self.transport_calls += 1
            return httpx.Response(200, json={"ok": True}, request=request)

        self.transport_calls = getattr(self, "transport_calls", 0)
        async with build_http_client(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_never_called),
        ) as client:
            await client.post("/api/op", content=iter([b"x"]))  # type: ignore[arg-type]
        return {"ok": True}


_SYNC_STREAM_RETRY_REF = f"{__name__}._SyncStreamRetryConnector.typed_read"


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_on_sync_stream_runtime_error(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """Sync stream RuntimeError fails before transport and keeps session_resent False."""

    class _CaseConnector(_SyncStreamRetryConnector):
        impl_id = f"vcfops-sync-stream-retry-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
        source_kind="typed",
        handler_ref=_SYNC_STREAM_RETRY_REF,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _SyncStreamRetryConnector)
    assert result.status == "error"
    assert getattr(connector, "transport_calls", 0) == 0
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


class _HookHttpErrorRetryConnector(_RealHttpRetryConnector):
    """Connector whose retry request hook raises httpx.ReadTimeout before transport."""

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _hook_refusal(request: httpx.Request) -> None:
            if self.auth_calls >= 2:
                raise httpx.ReadTimeout("request hook failed before transport", request=request)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=self._transport(),
            event_hooks={"request": [_hook_refusal]},
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_when_request_hook_raises_http_error(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """An httpx.ReadTimeout raised by a pre-send request hook keeps session_resent False."""

    class _CaseConnector(_HookHttpErrorRetryConnector):
        impl_id = f"vcfops-hook-httperror-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _HookHttpErrorRetryConnector)
    assert result.status == "error"
    assert connector.op_requests == 1
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


class _PostSendLocalProtocolRetryConnector(_RealHttpRetryConnector):
    """Connector whose retry sends headers then hits LocalProtocolError on bad response frames."""

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _async_handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            trace = request.extensions.get("trace")
            if trace is not None:
                await trace("http2.send_request_headers.started", {})
                await trace("http2.send_request_headers.complete", {})
            raise httpx.LocalProtocolError("cannot receive data before headers", request=request)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_async_handler),
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_true_on_post_send_local_protocol_error(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """Post-send LocalProtocolError (after headers left the wire) marks session_resent True."""

    class _CaseConnector(_PostSendLocalProtocolRetryConnector):
        impl_id = f"vcfops-postsend-localproto-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _PostSendLocalProtocolRetryConnector)
    assert result.status == "error"
    assert connector.op_requests == 2
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is True
    assert row.payload["result_unknown"] is False


class _Proxy407RetryConnector(_RealHttpRetryConnector):
    """Connector whose retry fails proxy CONNECT tunnel setup with HTTP 407 ProxyError."""

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from types import SimpleNamespace

        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _async_handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            trace = request.extensions.get("trace")
            if trace is not None:
                connect_req = SimpleNamespace(method=b"CONNECT")
                await trace("http11.send_request_headers.started", {"request": connect_req})
                await trace("http11.send_request_headers.complete", {"return_value": None})
                await trace("http11.receive_response_headers.started", {"request": connect_req})
            raise httpx.ProxyError("407 Proxy Authentication Required", request=request)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_async_handler),
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_on_proxy_tunnel_407(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """Proxy CONNECT tunnel traces before ProxyError must keep session_resent False."""

    class _CaseConnector(_Proxy407RetryConnector):
        impl_id = f"vcfops-proxy-407-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    assert result.status == "error"
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


@pytest.mark.parametrize(
    ("fail_event", "expect_sent"),
    [
        ("connection.connect_tcp.started", False),
        ("http11.send_request_headers.complete", True),
    ],
    ids=["pre_send_trace_error", "post_send_trace_error"],
)
async def test_trace_callback_failure_respects_wire_send_state(
    fail_event: str,
    expect_sent: bool,
) -> None:
    """A caller trace callback failing before send leaves sent=False; after send sets True."""
    from types import SimpleNamespace

    from meho_backplane.connectors._shared.http_client import build_http_client
    from meho_backplane.connectors._shared.login_mark import track_operation_send

    async def _user_trace(event_name: str, _info: dict[str, Any]) -> None:
        if event_name == fail_event:
            raise RuntimeError(f"trace boom at {event_name}")

    async def _transport(request: httpx.Request) -> httpx.Response:
        trace = request.extensions.get("trace")
        assert trace is not None
        await trace("connection.connect_tcp.started", {})
        await trace(
            "http11.send_request_headers.started",
            {"request": SimpleNamespace(method=b"GET")},
        )
        await trace("http11.send_request_headers.complete", {"return_value": None})
        return httpx.Response(200, json={"ok": True}, request=request)

    with track_operation_send() as sent:
        async with build_http_client(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_transport),
        ) as client:
            with pytest.raises(RuntimeError, match=fail_event):
                await client.get("/api/op", extensions={"trace": _user_trace})
    assert sent[0] is expect_sent


class _ProxyConnectTimeoutRetryConnector(_RealHttpRetryConnector):
    """Connector whose retry hits ReadTimeout during HTTPS proxy CONNECT before op send."""

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from types import SimpleNamespace

        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _async_handler(request: httpx.Request) -> httpx.Response:
            self.op_requests += 1
            if self.op_requests == 1:
                if self.hook_403:
                    return httpx.Response(403, json=_EXPIRED_BODY, request=request)
                return httpx.Response(401, json={"error": "expired"}, request=request)
            trace = request.extensions.get("trace")
            if trace is not None:
                connect_req = SimpleNamespace(method=b"CONNECT")
                await trace("http11.send_request_headers.started", {"request": connect_req})
                await trace("http11.send_request_headers.complete", {"return_value": None})
                await trace("http11.receive_response_headers.started", {"request": connect_req})
                await trace("http11.response_closed.complete", {"return_value": None})
            raise httpx.ReadTimeout("timed out waiting for proxy CONNECT response", request=request)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_async_handler),
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_on_proxy_connect_read_timeout(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """ReadTimeout during HTTPS proxy CONNECT keeps session_resent False."""

    class _CaseConnector(_ProxyConnectTimeoutRetryConnector):
        impl_id = f"vcfops-proxy-connect-timeout-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    assert result.status == "error"
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


class _RequestHookStatusErrorRetryConnector(_RealHttpRetryConnector):
    """First call triggers relogin; retry request hook raises HTTPStatusError before transport."""

    def __init__(self) -> None:
        super().__init__()
        self.hook_calls = 0
        self.transport_calls = 0

    async def _http_client(self, target: Any) -> httpx.AsyncClient:  # type: ignore[override]
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        async def _request_hook(request: httpx.Request) -> None:
            self.hook_calls += 1
            if self.hook_calls >= 2:
                raise httpx.HTTPStatusError(
                    "hook rejected before send",
                    request=request,
                    response=httpx.Response(403, json={"code": "HOOK_DENY"}, request=request),
                )

        async def _async_handler(request: httpx.Request) -> httpx.Response:
            self.transport_calls += 1
            if self.hook_403:
                return httpx.Response(403, json=_EXPIRED_BODY, request=request)
            return httpx.Response(401, json={"error": "expired"}, request=request)

        return _SameOriginRedirectClient(
            base_url="https://retry-test.invalid",
            transport=httpx.MockTransport(_async_handler),
            event_hooks={"request": [_request_hook]},
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
async def test_session_resent_false_when_request_hook_raises_http_status_error(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
) -> None:
    """HTTPStatusError raised by a pre-send request hook must keep session_resent False."""

    class _CaseConnector(_RequestHookStatusErrorRetryConnector):
        impl_id = f"vcfops-hook-status-err-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    connector = get_or_create_connector_instance(_CaseConnector)
    assert isinstance(connector, _RequestHookStatusErrorRetryConnector)
    assert connector.transport_calls == 1
    assert result.status == "error"
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False


class _ReturnedOutcomeWithoutSendRetryConnector(_Http401Connector):
    """First call triggers relogin; retry returns an OperationResult without sending."""

    hook_403: ClassVar[bool] = False
    retry_outcome: ClassVar[str] = "error"

    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    def is_session_expired(self, response: httpx.Response) -> bool:
        return (
            self.hook_403
            and response.status_code == 403
            and response.json().get("code") == "SESSION_GONE"
        )

    async def invalidate_session(self, target: Any, *, rejected: Any = None) -> None:
        pass

    async def _request_json(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        from meho_backplane.connectors.schemas import OperationResult

        self.attempts += 1
        if self.attempts == 1:
            if self.hook_403:
                raise _make_http_status_error(
                    headers={"Content-Type": "application/json"},
                    json_body=_EXPIRED_BODY,
                    status_code=403,
                )
            raise _make_http_status_error(
                headers={"Content-Type": "application/json"},
                json_body={"error": "expired"},
                status_code=401,
            )
        if self.retry_outcome == "denied":
            return OperationResult(
                status="denied",
                op_id=_OP_ID,
                error="denied before send",
                duration_ms=0.0,
                extras={"reason": "blocked_before_send"},
            )
        return OperationResult(
            status="error",
            op_id=_OP_ID,
            error="failed before send",
            duration_ms=0.0,
            extras={"error_code": "pre_send_error"},
        )


@pytest.mark.parametrize("hook_403", [False, True], ids=["401", "hook_403"])
@pytest.mark.parametrize("retry_outcome", ["error", "denied"])
async def test_session_resent_false_when_retry_returns_error_or_denial_without_send(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    hook_403: bool,
    retry_outcome: str,
) -> None:
    """Returned OperationResult(error|denied) without send keeps session_resent False."""

    class _CaseConnector(_ReturnedOutcomeWithoutSendRetryConnector):
        impl_id = f"vcfops-returned-{retry_outcome}-{hook_403}"

    _CaseConnector.hook_403 = hook_403
    _CaseConnector.retry_outcome = retry_outcome
    register_connector_v2(
        product="vcfops",
        version="9",
        impl_id=_CaseConnector.impl_id,
        cls=_CaseConnector,
    )
    await _insert_descriptor(
        session,
        _CaseConnector.impl_id,
        stub_embedding_service.encode_one.return_value,
    )
    result = await dispatch(
        operator=_make_operator(),
        connector_id=f"{_CaseConnector.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host="vcfops.example.test"),
        params={},
        _approved=False,
    )
    assert result.status == retry_outcome
    assert result.audit_id is not None
    row = (
        (await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id)))
        .scalars()
        .first()
    )
    assert row is not None
    assert row.payload["session_relogin"] is True
    assert row.payload["session_resent"] is False
    assert row.payload["result_unknown"] is False
