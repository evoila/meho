# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What ``dispatch_error`` of a check result holds, per error code.

Each case builds the error with the real builder of the dispatcher. The check
result keeps the error code, and the error class when the class is one word.
It keeps no error text.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.checks import runner as checks_runner
from meho_backplane.checks.runner import (
    UNNAMED_ERROR,
    _check_error_text,
    error_name,
    is_error_name,
    rule_error_text,
)
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerReadError
from meho_backplane.connectors.adapters.ssh import ConnectorLoginRequiredError
from meho_backplane.connectors.base import ConnectorResourceNotFoundError
from meho_backplane.connectors.keycloak.managed_realm_check import ManagedRealmReadRefusedError
from meho_backplane.connectors.net.allowlist import ProbeNotAllowedError
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.gateway import runner_checks
from meho_backplane.operations._errors import (
    result_ambiguous_connector,
    result_connector_error,
    result_connector_http_403,
    result_connector_not_found,
    result_connector_package_not_installed,
    result_connector_probe_refused,
    result_connector_redirect_on_change,
    result_connector_timeout,
    result_connector_unsupported,
    result_denied,
    result_handler_unreachable,
    result_invalid_params,
    result_no_connector,
    result_operation_left_out,
    result_rate_limited,
    result_unknown_connector,
    result_unknown_op,
    result_unqualified_target_version,
)
from meho_backplane.own_message import ConnectorOwnMessage
from meho_backplane.runner.wire import RunnerResult

_OP = "k8s.pod.list"

#: A made-up value from the target, put together at run time.
_TARGET_WORDS = "-".join(("gold", "lake", "tree"))

#: A made-up value, put together at run time.
_MADE_UP_NUMBER = ".".join(("8", "0", "3"))


class _OwnSentenceError(ValueError, ConnectorOwnMessage):
    """An error whose sentence the connector wrote itself, shown in the summary."""

    message_in_summary = True


def _request() -> httpx.Request:
    return httpx.Request("GET", f"https://k8s.test/api/{_TARGET_WORDS}/pods")


def _forbidden() -> httpx.HTTPStatusError:
    request = _request()
    response = httpx.Response(
        403, json={"message": f"no access to {_TARGET_WORDS}"}, request=request
    )
    return httpx.HTTPStatusError("403 Forbidden", request=request, response=response)


def _answer_307() -> httpx.HTTPStatusError:
    request = _request()
    response = httpx.Response(
        307, headers={"Location": f"https://{_TARGET_WORDS}.example.test/api"}, request=request
    )
    return httpx.HTTPStatusError("307", request=request, response=response)


#: One builder call per error case, with the text the check result keeps.
_RESULTS: dict[str, tuple[Callable[[], OperationResult], str]] = {
    "ambiguous_connector": (
        lambda: result_ambiguous_connector(_OP, "k8s", _MADE_UP_NUMBER, _TARGET_WORDS, 1.0),
        "ambiguous_connector",
    ),
    "connector_package_not_installed": (
        lambda: result_connector_package_not_installed(_OP, "k8s-1.x", _TARGET_WORDS, 1.0),
        "connector_package_not_installed",
    ),
    "connector_probe_refused": (
        lambda: result_connector_probe_refused(
            "net.tcp_check",
            ProbeNotAllowedError(_TARGET_WORDS, host=""),
            1.0,
        ),
        "connector_probe_refused: ProbeNotAllowedError",
    ),
    "denied": (lambda: result_denied(_OP, _TARGET_WORDS, 1.0), "denied"),
    "handler_unreachable": (
        lambda: result_handler_unreachable(
            _OP, f"meho_backplane.connectors.k8s.ops:{_TARGET_WORDS}", ImportError("x"), 1.0
        ),
        "handler_unreachable: ImportError",
    ),
    "invalid_params": (
        lambda: result_invalid_params(_OP, [{"path": "$.n", "msg": _TARGET_WORDS}], 1.0),
        "invalid_params",
    ),
    "no_connector": (
        lambda: result_no_connector(_OP, "k8s", _MADE_UP_NUMBER, 1.0, _TARGET_WORDS),
        "no_connector",
    ),
    "operation_left_out": (
        lambda: result_operation_left_out(_OP, _TARGET_WORDS, None, 1.0),
        "operation_left_out",
    ),
    "rate_limited": (
        lambda: result_rate_limited(
            _OP, kind=_TARGET_WORDS, limit=5, retry_after_seconds=30, duration_ms=1.0
        ),
        "rate_limited",
    ),
    "unknown_connector": (
        lambda: result_unknown_connector(_TARGET_WORDS, _OP, 1.0),
        "unknown_connector",
    ),
    "unknown_op": (lambda: result_unknown_op(f"{_TARGET_WORDS}.op", 3, 1.0), "unknown_op"),
    "unqualified_target_version": (
        lambda: result_unqualified_target_version(
            _OP,
            reason=f"{_TARGET_WORDS} {_MADE_UP_NUMBER}",
            target_product="vcenter",
            target_version=_MADE_UP_NUMBER,
            duration_ms=1.0,
        ),
        "unqualified_target_version",
    ),
    "connector_error, a login is required": (
        lambda: result_connector_error(_OP, ConnectorLoginRequiredError(_TARGET_WORDS), 1.0),
        "connector_error: ConnectorLoginRequiredError",
    ),
    "connector_error, a GCP read error": (
        lambda: result_connector_error(_OP, GcpSecretManagerReadError(_TARGET_WORDS), 1.0),
        "connector_error: GcpSecretManagerReadError",
    ),
    "connector_error, an HTTP 403": (
        lambda: result_connector_error(_OP, _forbidden(), 1.0),
        "connector_error: HTTPStatusError",
    ),
    "connector_error, MEHO's mark": (
        lambda: result_connector_error(_OP, _OwnSentenceError(_TARGET_WORDS), 1.0),
        "connector_error: _OwnSentenceError",
    ),
    "connector_error, an HTTP 307": (
        lambda: result_connector_redirect_on_change(_OP, _answer_307(), 1.0),
        "connector_error: HTTPStatusError",
    ),
    "connector_timeout": (
        lambda: result_connector_timeout(
            _OP, httpx.ConnectTimeout(_TARGET_WORDS, request=_request()), 1.0
        ),
        "connector_timeout: ConnectTimeout",
    ),
    "connector_http_403": (
        lambda: result_connector_http_403(_OP, _forbidden(), 1.0),
        "connector_http_403",
    ),
    "connector_http_403, MEHO's mark": (
        lambda: result_connector_http_403(_OP, ManagedRealmReadRefusedError(_forbidden()), 1.0),
        "connector_http_403",
    ),
    "not_found": (
        lambda: result_connector_not_found(
            _OP, ConnectorResourceNotFoundError(["pod-1"], f"pod {_TARGET_WORDS} is gone"), 1.0
        ),
        "not_found",
    ),
    "connector_unsupported": (
        lambda: result_connector_unsupported(
            _OP, NotImplementedError(_TARGET_WORDS), "unsupported_feature", "K8s", 1.0
        ),
        "connector_unsupported",
    ),
}


@pytest.mark.parametrize("case", sorted(_RESULTS))
def test_check_result_keeps_the_code_and_class(case: str) -> None:
    """The check result keeps the error code and class, and no word of the error text."""
    build, kept = _RESULTS[case]
    result = build()

    text = _check_error_text(result.error, result.extras)

    assert text == kept
    assert _TARGET_WORDS not in text
    assert _MADE_UP_NUMBER not in text


def test_handler_text_under_a_known_code_is_not_kept() -> None:
    """A handler's own text under a code MEHO knows gives the code alone."""
    extras: dict[str, object] = {"error_code": "invalid_params"}

    assert _check_error_text(f"invalid_params: {_TARGET_WORDS}", extras) == "invalid_params"


@pytest.mark.parametrize(
    ("extras", "kept"),
    [
        ({"error_code": f"connector error {_TARGET_WORDS}"}, UNNAMED_ERROR),
        (
            {"error_code": "connector_error", "exception_class": f"Error {_TARGET_WORDS}"},
            "connector_error",
        ),
        ({}, UNNAMED_ERROR),
    ],
    ids=["code is not a word", "class is not a word", "no code"],
)
def test_value_that_is_not_a_word_is_not_kept(extras: dict[str, object], kept: str) -> None:
    """A code or a class that is not one word is left out, and so is the text."""
    assert _check_error_text(f"{_TARGET_WORDS}: failed", extras) == kept


def test_no_error_gives_no_text() -> None:
    """A result with no error text keeps no ``dispatch_error`` text."""
    assert _check_error_text(None, {"error_code": "connector_error"}) is None


#: The longest error name a check result keeps: 64 characters.
_LONGEST_NAME = "E" * 64


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("connector_error", True),
        (_LONGEST_NAME, True),
        (_LONGEST_NAME + "r", False),
        ("Fehler\u00e4", False),
        ("1error", False),
        ("", False),
        (None, False),
        (42, False),
    ],
    ids=[
        "a code",
        "64 characters",
        "65 characters",
        "not ASCII",
        "digit first",
        "empty",
        "none",
        "a number",
    ],
)
def test_an_error_name_has_at_most_64_allowed_characters(value: object, kept: bool) -> None:
    """An error name is one word of ASCII letters, digits and ``_``, at most 64 long."""
    assert is_error_name(value) is kept


def test_a_long_code_or_class_is_not_kept() -> None:
    """A code over 64 characters gives ``error``; a class over 64 gives the code alone."""
    too_long = _LONGEST_NAME + "r"

    assert _check_error_text("x", {"error_code": too_long}) == UNNAMED_ERROR
    assert _check_error_text("x", {"error_code": _LONGEST_NAME}) == _LONGEST_NAME
    extras = {"error_code": "connector_error", "exception_class": too_long}
    assert _check_error_text("x", extras) == "connector_error"
    assert error_name(too_long) == UNNAMED_ERROR


class _ReadError(ValueError):
    """An error raised while the rule reads the answer."""


def _failing_rule(*_args: object, **_kwargs: object) -> object:
    raise _ReadError(f"value {_TARGET_WORDS} is {_MADE_UP_NUMBER}")


def test_a_rule_step_error_keeps_its_class() -> None:
    """An error of the rule step that is not a refused rule gives its class name."""
    assert rule_error_text(_ReadError(_TARGET_WORDS)) == "_ReadError"


def _stub_central_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the central run so it reaches the rule step with the answer ``{"count": 0}``."""

    async def _no_floor(_snap: Any) -> None:
        return None

    async def _operator_for(_snap: Any) -> Operator:
        return Operator(
            sub="person:rule",
            name="Person",
            email=None,
            raw_jwt="fixture-jwt-not-real",
            tenant_id=str(uuid.uuid4()),
            tenant_role=TenantRole.TENANT_ADMIN,
            scopes=frozenset({"mcp:admin"}),
        )

    async def _resolved(*_args: Any, **_kwargs: Any) -> tuple[None, None]:
        return None, None

    async def _ok(**_kwargs: Any) -> OperationResult:
        return OperationResult(
            status="ok", op_id="net.tcp_check", result={"count": 0}, duration_ms=1.0
        )

    monkeypatch.setattr(checks_runner, "_safe_tier_floor", _no_floor)
    monkeypatch.setattr(checks_runner, "_sensor_operator", _operator_for)
    monkeypatch.setattr(checks_runner, "_resolve_target_or_error", _resolved)
    monkeypatch.setattr(checks_runner, "dispatch", _ok)


def _snapshot(rule: dict[str, Any]) -> Any:
    return checks_runner._SensorSnapshot(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="s1",
        connector_id="net-probe-1.x",
        op_id="net.tcp_check",
        target=None,
        params={},
        assertion=rule,
        identity_sub="__sensor__",
    )


async def test_a_central_rule_step_error_keeps_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule step of a central check stores the error class, and no text."""
    _stub_central_call(monkeypatch)
    monkeypatch.setattr(checks_runner, "evaluate_assertion", _failing_rule)

    outcome = await checks_runner._run_evaluation(_snapshot(_RULE))

    assert outcome.evidence == {"reason": "assertion_evaluation_error", "error": "_ReadError"}


def test_a_remote_rule_step_error_keeps_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule step of a check on a remote runner stores the error class, and no text."""
    monkeypatch.setattr(runner_checks, "evaluate_assertion", _failing_rule)
    sensor: Any = types.SimpleNamespace(assertion=_RULE)
    item = RunnerResult(
        result_uid="r1", check_ref="c1", op_id="net.tcp_check", status="ok", result={"count": 0}
    )

    outcome = runner_checks._outcome_for(
        sensor, item, too_large=False, received_at=datetime.now(UTC)
    )

    assert outcome.evidence == {"reason": "assertion_evaluation_error", "error": "_ReadError"}


#: A key name that the rule format does not know, built at run time.
_KEY_PARTS = ("Bearer", "demo", "Key", "5678")
_KEY_TEXT = " ".join((_KEY_PARTS[0], "".join(_KEY_PARTS[1:])))


def _rule_with_extra_key(place: str) -> dict[str, Any]:
    """A stored rule with one key that the rule format does not know, at *place*."""
    if place == "top":
        return {**_RULE, _KEY_TEXT: 1}
    return {**_RULE, place: {**_RULE[place], _KEY_TEXT: 1}}


_PLACES = pytest.mark.parametrize("place", ["top", "compare", "select"])


def _assert_kind_and_class_only(evidence: dict[str, object]) -> None:
    assert evidence == {
        "reason": "assertion_evaluation_error",
        "error": "extra_forbidden: ValidationError",
    }
    for part in (*_KEY_PARTS, "compare", "select", "threshold", "<key"):
        assert part not in str(evidence["error"])


@_PLACES
async def test_a_central_refused_rule_keeps_its_kind_and_class(
    monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """A central check keeps the kind and the class of a refused stored rule, and no path."""
    _stub_central_call(monkeypatch)
    snap = _snapshot(_rule_with_extra_key(place))

    outcome = await checks_runner._run_evaluation(snap)

    _assert_kind_and_class_only(dict(outcome.evidence))


@_PLACES
def test_a_remote_refused_rule_keeps_its_kind_and_class(place: str) -> None:
    """A check on a remote runner keeps the kind and the class of a refused stored rule."""
    sensor: Any = types.SimpleNamespace(assertion=_rule_with_extra_key(place))
    item = RunnerResult(
        result_uid="r1", check_ref="c1", op_id="net.tcp_check", status="ok", result={"count": 0}
    )

    outcome = runner_checks._outcome_for(
        sensor, item, too_large=False, received_at=datetime.now(UTC)
    )

    _assert_kind_and_class_only(dict(outcome.evidence))


#: A rule that is valid, so the step reaches the read of the answer.
_RULE: dict[str, Any] = {
    "select": {"path": "$.count"},
    "compare": {"type": "threshold", "op": "gt", "critical": 10},
}
