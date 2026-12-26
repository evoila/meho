# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A target's own login secret never reaches a stored trace.

A system can repeat the login MEHO sent: in an answer body under a plain key,
in an address, or in a header. The normal answer hides it; these tests check
the trace, through ``dispatch``. The mock connector reads the login from the
(fake) secret store with the real loader.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors import OperationResult, register_connector_v2
from meho_backplane.connectors._shared.vault_creds import (
    load_basic_credentials,
    load_vault_secret_data,
)
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import DispatchTrace, DispatchTraceSpan, Tenant
from meho_backplane.flight_recorder import capture
from meho_backplane.flight_recorder.agent_read import AGENT_TRACE_HANDLE_EXTRA_KEY
from meho_backplane.flight_recorder.capture import (
    record_vendor_call,
    record_vendor_call_error,
    span_start,
)
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.operations import (
    dispatch,
    register_composite_operation,
    register_typed_operation,
    reset_dispatcher_caches,
)
from meho_backplane.redaction.call_secrets import call_secrets_scope
from meho_backplane.redaction.flight_recorder import (
    redact_body,
    redact_headers,
    redact_query,
    redact_span,
)
from meho_backplane.redaction.target_secrets import LOGIN_SECRET_MARK as MARK
from meho_backplane.redaction.target_secrets import (
    forget_all_login_secrets,
    note_login_secrets,
)
from meho_backplane.settings import get_settings
from tests._vault_fakes import install_fake_client
from tests.test_dispatcher_target_login_secrets import (
    _BASIC,
    _USER,
    _WORD,
    _assert_clean,
    _StubConnector,
    _Target,
)
from tests.test_flight_recorder_agent_read_dispatch import _FakeRedis

_BASE = "https://demo-system.example.test"
_OP = "stub.echo.show"
_PARENT_OP = "stub.echo.steps"


def _record_echo() -> None:
    """Record two calls of a system that repeats the login: an answer and a lost connection."""
    request = httpx.Request("GET", f"{_BASE}/api/session/{_WORD}/items")
    body = {"debug": f"login text {_BASIC}", "items": [_WORD, "kept"], "user": _USER}
    record_vendor_call(
        span_start(),
        method="GET",
        request_headers={"user-agent": f"client {_WORD}"},
        response=httpx.Response(200, json=body, request=request),
    )
    record_vendor_call_error(
        span_start(), method="GET", exc=httpx.ConnectError("no route", request=request)
    )


async def _handler(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    mode = params["mode"]
    if mode == "no_span":
        return {"done": True}
    if mode == "login_after":
        _record_echo()
    if mode == "raw_load":
        await load_vault_secret_data(target, operator)
    elif mode != "cached":
        await load_basic_credentials(target, operator)
    if mode != "login_after":
        _record_echo()
    if mode == "raise":
        raise RuntimeError(f"login refused with {_WORD}")
    return {"done": True}


async def _steps_handler(
    operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Callable[..., Any]
) -> dict[str, Any]:
    child = await dispatch_child(
        connector_id="stub-http-1.x", op_id=_OP, target=target, params={"mode": "login_first"}
    )
    return {"child": child.status}


@pytest.fixture(autouse=True)
async def _wired(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")

    def reset() -> None:
        get_settings.cache_clear()
        reset_dispatcher_caches()
        clear_registry()
        reset_flight_recorder_config_cache_for_testing()
        forget_all_login_secrets()

    reset()
    install_fake_client(monkeypatch, secret={"username": _USER, "password": _WORD + "\n"})
    register_connector_v2(product="stub", version="1.x", impl_id="stub-http", cls=_StubConnector)
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * 384
    common: dict[str, Any] = {
        "product": "stub",
        "version": "1.x",
        "impl_id": "stub-http",
        "summary": "Made-up read for this test.",
        "description": "Read.",
        "parameter_schema": {"type": "object"},
        "safety_level": "safe",
        "when_to_use": None,
        "embedding_service": embed,
    }
    await register_typed_operation(op_id=_OP, handler=_handler, **common)
    await register_composite_operation(
        op_id=_PARENT_OP, handler=_steps_handler, requires_approval=False, **common
    )
    yield
    reset()


async def _tenant() -> uuid.UUID:
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            Tenant(
                id=tenant_id,
                slug=f"fr-login-{tenant_id.hex[:8]}",
                name="Trace login test",
                flight_recorder_enabled=True,
            )
        )
        await session.commit()
    return tenant_id


async def _call(
    target: _Target, mode: str, op_id: str = _OP, extra: dict[str, Any] | None = None
) -> OperationResult:
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=target.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    return await dispatch(
        operator=operator,
        connector_id="stub-http-1.x",
        op_id=op_id,
        target=target,
        params={"mode": mode, **(extra or {})},
    )


async def _last_trace(tenant_id: uuid.UUID) -> tuple[DispatchTrace, list[DispatchTraceSpan]]:
    async with get_sessionmaker()() as session:
        headers = (
            (
                await session.execute(
                    select(DispatchTrace)
                    .where(DispatchTrace.tenant_id == tenant_id)
                    .order_by(DispatchTrace.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert headers
        spans = (
            (
                await session.execute(
                    select(DispatchTraceSpan)
                    .where(DispatchTraceSpan.trace_id == headers[-1].id)
                    .order_by(DispatchTraceSpan.seq)
                )
            )
            .scalars()
            .all()
        )
    return headers[-1], list(spans)


def _text(spans: list[DispatchTraceSpan]) -> str:
    return json.dumps([[span.name, span.status, span.attributes] for span in spans])


@pytest.mark.parametrize("mode", ["login_first", "login_after", "raw_load", "raise"])
async def test_a_stored_trace_holds_no_login_secret(mode: str) -> None:
    target = _Target(await _tenant())
    result = await _call(target, mode)
    assert result.status == ("error" if mode == "raise" else "ok"), result.error

    header, spans = await _last_trace(target.tenant_id)
    _assert_clean(_text(spans))
    answer, lost = [span for span in spans if span.span_kind == "vendor_call"]
    # Everything that is not the secret stays readable.
    assert answer.attributes["response_body"] == {
        "debug": f"login text {MARK}",
        "items": [MARK, "kept"],
        "user": _USER,
    }
    assert answer.attributes["request_headers"] == {"user-agent": f"client {MARK}"}
    assert answer.attributes["op_id"] == _OP
    for span in (answer, lost):
        assert span.name == f"GET {_BASE}/api/session/{MARK}/items"
        assert span.attributes["url"] == f"{_BASE}/api/session/{MARK}/items"
    assert header.redaction_uncertain is False


async def test_a_call_on_a_cached_login_leaves_a_clean_trace() -> None:
    target = _Target(await _tenant())
    await _call(target, "login_first")
    await _call(target, "cached")
    _, spans = await _last_trace(target.tenant_id)
    assert MARK in _text(spans)
    _assert_clean(_text(spans))


async def test_the_trace_of_a_multi_step_operation_holds_no_login_secret_of_a_step() -> None:
    target = _Target(await _tenant())
    result = await _call(target, "login_first", _PARENT_OP)
    assert result.result == {"child": "ok"}
    _, spans = await _last_trace(target.tenant_id)
    assert {"composite_step", "vendor_call"} <= {span.span_kind for span in spans}
    assert MARK in _text(spans)
    _assert_clean(_text(spans))


async def test_another_tenants_trace_gets_no_mark_from_this_tenants_secret() -> None:
    """A mark there would tell tenant B that its text holds tenant A's password."""
    tenant_a, tenant_b = await _tenant(), await _tenant()
    shared_id = uuid.uuid4()
    await _call(_Target(tenant_a, shared_id), "login_first")
    await _call(_Target(tenant_b, shared_id), "cached")
    _, spans_a = await _last_trace(tenant_a)
    _, spans_b = await _last_trace(tenant_b)
    _assert_clean(_text(spans_a))
    assert MARK not in _text(spans_b)
    assert '"kept"' in _text(spans_b)


async def test_a_trace_keeps_no_text_when_the_login_secrets_are_not_all_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Python refuses to write a number this long as text, so the read is incomplete.
    install_fake_client(monkeypatch, secret={"password": _WORD, "pin": 10**5000})
    target = _Target(await _tenant())
    result = await _call(target, "raw_load")
    assert result.status == "error"

    header, spans = await _last_trace(target.tenant_id)
    assert header.redaction_uncertain is True
    assert spans
    for span in spans:
        assert span.name == f"{span.span_kind} (withheld)"
        assert set(span.attributes) == {"withheld"}
    _assert_clean(_text(spans))


async def test_a_weak_password_that_is_a_word_of_the_operation_id_keeps_the_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_client(monkeypatch, secret={"username": _USER, "password": "stub"})
    target = _Target(await _tenant())
    await _call(target, "login_first")
    _, spans = await _last_trace(target.tenant_id)
    assert spans
    assert {span.attributes["op_id"] for span in spans} == {_OP}
    assert {span.attributes["connector_id"] for span in spans} == {"stub-http-1.x"}


def test_a_login_secret_that_looks_like_a_setting_is_hidden_whole() -> None:
    """The step that hides ``password=...`` must not cut the secret first and leave its start."""
    word = "Made-Up-Start password=made-up-end"
    with call_secrets_scope():
        note_login_secrets(_Target(uuid.uuid4()), {"password": word})
        outcome = redact_body({"note": f"sent {word} now"}, content_type="application/json")
    assert outcome.value == {"note": f"sent {MARK} now"}
    assert outcome.uncertain is False


def test_a_body_is_dropped_when_the_login_secrets_are_not_all_known() -> None:
    with call_secrets_scope():
        note_login_secrets(_Target(uuid.uuid4()), {"password": _WORD, "pin": 10**5000})
        outcome = redact_body({"note": _WORD}, content_type="application/json")
    assert _WORD not in repr(outcome)
    assert outcome.uncertain is True


@pytest.mark.parametrize("body", [None, "", {}, [], 0, True, {"a": None}, ["", None]], ids=repr)
def test_an_empty_or_non_text_body_stays(body: Any) -> None:
    with call_secrets_scope():
        note_login_secrets(_Target(uuid.uuid4()), {"password": _WORD})
        outcome = redact_body(body, content_type="application/json")
    assert outcome.value == (None if body == "" else body)
    assert outcome.uncertain is False


#: A password that a shape rule would cut: it hides ``password=...`` and leaves the start.
_CUT_WORD = "Made-Up-Start password=made-up-end"
#: Python refuses to write a number this long as text, so its secret is not known.
_UNREADABLE = {"pin": 10**5000}


def _too_deep() -> dict[str, Any]:
    """Parameters with more levels than the search for secret parameters reads."""
    node: dict[str, Any] = {"password": "made-up-deep-word"}
    for _ in range(40):
        node = {"inner": node}
    return node


def test_a_login_secret_in_a_header_or_a_query_is_hidden_whole() -> None:
    with call_secrets_scope():
        note_login_secrets(_Target(uuid.uuid4()), {"password": _CUT_WORD})
        span = redact_span(
            op_id=_OP,
            method="GET",
            request_headers={"user-agent": f"client {_CUT_WORD}"},
            response_headers={"warning": f"199 - {_CUT_WORD}"},
        )
        query = redact_query([("dryRun", _CUT_WORD), ("other", _CUT_WORD)], ["dryRun"])
    assert span.request_headers == {"user-agent": f"client {MARK}"}
    assert span.response_headers == {"warning": f"199 - {MARK}"}
    assert query.value == f"dryRun={MARK}&other=[redacted]"
    assert not span.uncertain
    assert not query.uncertain


def test_nothing_is_recorded_when_a_secret_of_the_call_is_not_known() -> None:
    """Also when only a parameter could not be read, and for an empty body."""
    with call_secrets_scope(_UNREADABLE):
        headers = redact_headers({"server": "demo"})
        query = redact_query({"dryRun": "All"}, ["dryRun"])
        body = redact_body({"note": "demo note"}, content_type="application/json")
        empty = redact_body(None)
        span = redact_span(op_id=_OP, method="GET")
    assert (headers.value, headers.uncertain) == ({}, True)
    assert (query.value, query.uncertain) == (None, True)
    assert "demo note" not in repr(body)
    assert body.uncertain
    assert (empty.value, empty.uncertain) == (None, True)
    assert span.uncertain


def test_a_header_that_cannot_be_cleaned_is_dropped_without_its_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError(f"cannot read {_WORD}")

    monkeypatch.setattr("meho_backplane.redaction.flight_recorder.headers.scrub_recorded", fail)
    outcome = redact_headers({"server": _WORD})
    assert outcome.value == {}
    assert outcome.uncertain
    assert _WORD not in repr(outcome)


@pytest.fixture
def _agent_store(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ResultHandleStore(_FakeRedis())  # type: ignore[arg-type]
    monkeypatch.setattr(
        "meho_backplane.flight_recorder.agent_read.get_result_handle_store", lambda: store
    )


@pytest.mark.usefixtures("_agent_store")
@pytest.mark.parametrize("mode", ["login_first", "no_span"])
async def test_an_agent_gets_no_trace_when_a_secret_parameter_is_not_known(mode: str) -> None:
    target = _Target(await _tenant())
    known = await _call(target, "login_first")
    assert AGENT_TRACE_HANDLE_EXTRA_KEY in known.extras

    result = await _call(target, mode, extra=_too_deep())
    # The operation ran and its answer holds no login secret, so it is not refused.
    assert result.status == "ok", result.error
    assert AGENT_TRACE_HANDLE_EXTRA_KEY not in result.extras
    header, spans = await _last_trace(target.tenant_id)
    assert header.redaction_uncertain is True
    assert all(set(span.attributes) == {"withheld"} for span in spans)


@pytest.mark.usefixtures("_agent_store")
async def test_text_cut_before_the_login_was_read_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shape rule hid the end of the password, so its start can no longer be found."""
    install_fake_client(monkeypatch, secret={"username": _USER, "password": _CUT_WORD})
    monkeypatch.setitem(_record_echo.__globals__, "_WORD", _CUT_WORD)
    target = _Target(await _tenant())
    result = await _call(target, "login_after")
    assert result.status == "ok", result.error
    assert AGENT_TRACE_HANDLE_EXTRA_KEY not in result.extras

    header, spans = await _last_trace(target.tenant_id)
    assert header.redaction_uncertain is True
    assert "Made-Up-Start" not in _text(spans)
    answer = next(span for span in spans if span.attributes.get("body_recorded"))
    assert "withheld" in answer.attributes
    assert answer.attributes["op_id"] == _OP
    assert "response_body" not in answer.attributes
    assert "request_headers" not in answer.attributes


@pytest.mark.usefixtures("_agent_store")
async def test_text_cut_after_the_login_was_read_stays_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_client(monkeypatch, secret={"username": _USER, "password": _CUT_WORD})
    monkeypatch.setitem(_record_echo.__globals__, "_WORD", _CUT_WORD)
    target = _Target(await _tenant())
    result = await _call(target, "login_first")
    assert AGENT_TRACE_HANDLE_EXTRA_KEY in result.extras
    header, spans = await _last_trace(target.tenant_id)
    assert header.redaction_uncertain is False
    assert "Made-Up-Start" not in _text(spans)
    assert '"kept"' in _text(spans)


async def test_a_trace_that_grows_by_the_marks_stays_under_its_size_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[Any] = []

    async def store(**kwargs: Any) -> None:
        stored.append(kwargs)

    def span(text: str) -> capture.SpanInput:
        return capture.SpanInput(
            span_kind="vendor_call",
            name="call",
            started_at=capture.now_utc(),
            attributes={"response_body": text},
        )

    monkeypatch.setattr(capture, "record_trace", store)
    scope = capture._CaptureScope(audit_id=uuid.uuid4(), tenant_id=uuid.uuid4(), target_id=None)
    with call_secrets_scope():
        note_login_secrets(_Target(scope.tenant_id), {"password": "zq7x"})
        for text in ("zq7x " * 60_000, "zq7x " * 30_000, "zq7x " * 30_000, "small"):
            scope.add(span(text))
        assert len(scope.spans) == 4
        await capture._persist(scope)

    [trace] = stored
    sizes = [capture.approx_span_bytes(item) for item in trace["spans"]]
    assert sum(sizes) <= capture._MAX_TRACE_BYTES
    first, second, small, collapsed = trace["spans"]
    assert set(first.attributes) == {"withheld"}  # too large on its own now
    assert MARK in second.attributes["response_body"]
    assert small.attributes == {"response_body": "small"}
    assert collapsed.attributes == {"collapsed": True, "collapsed_count": 1}
    assert "zq7x" not in repr(trace["spans"])


@pytest.mark.parametrize("room", [0, 1, 63, 64, 65, 200])
@pytest.mark.parametrize("letter", ["a", "\u00e9"])
def test_the_counted_spans_fit_in_the_size_limit_too(room: int, letter: str) -> None:
    """The spans that count the dropped ones are added last; they must find room."""

    def span(kind: str, size: int) -> capture.SpanInput:
        empty = capture.SpanInput(
            span_kind=kind, name=letter * 10, started_at=capture.now_utc(), attributes={"body": ""}
        )
        text = "x" * (size - _stored_size([empty]))
        return capture.SpanInput(
            span_kind=kind, name=empty.name, started_at=empty.started_at, attributes={"body": text}
        )

    limit = capture._MAX_TRACE_BYTES
    scope = capture._CaptureScope(audit_id=uuid.uuid4(), tenant_id=uuid.uuid4(), target_id=None)
    scope.add(span("vendor_call", limit // 2))
    scope.add(span("vendor_call", limit // 2 - 100 - room))
    scope.add(span("jsonflux", 100))
    scope.add(span("vendor_call", 300))
    scope.add(span("composite_step", 300))
    assert scope.total_bytes == limit - room
    scope.finalize(capture.now_utc())

    assert _stored_size(scope.spans) == scope.total_bytes <= limit
    counted = [item for item in scope.spans if "collapsed" in item.attributes]
    kept = len(scope.spans) - len(counted)
    assert kept >= 1
    # No call is lost without a count.
    assert kept + sum(item.attributes["collapsed_count"] for item in counted) == 5


def test_a_trace_that_fits_keeps_each_span() -> None:
    scope = capture._CaptureScope(audit_id=uuid.uuid4(), tenant_id=uuid.uuid4(), target_id=None)
    scope.finalize(capture.now_utc())
    assert scope.spans == []
    one = capture.SpanInput(
        span_kind="vendor_call", name="call", started_at=capture.now_utc(), attributes={}
    )
    scope.add(one)
    scope.finalize(capture.now_utc())
    assert scope.spans == [one]


def _stored_size(spans: list[capture.SpanInput]) -> int:
    """The bytes of each name and of its attributes as JSON."""
    return sum(
        len(item.name.encode()) + len(json.dumps(item.attributes, separators=(",", ":")))
        for item in spans
    )


def test_the_trace_redaction_can_be_imported_on_its_own() -> None:
    """It uses the login secrets module, which imports the connectors: no import loop."""
    run = subprocess.run(
        [sys.executable, "-c", "import meho_backplane.redaction.flight_recorder"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
