# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Which error text a check result keeps, per error code.

Each case builds the error with the real builder of the dispatcher. A text
that MEHO wrote itself stays as it is. Any other text gives the error code
and one fixed sentence.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from meho_backplane.checks.runner import AUDIT_LOG_NOTE, _check_error_text
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerReadError
from meho_backplane.connectors.adapters.ssh import ConnectorLoginRequiredError
from meho_backplane.connectors.base import ConnectorResourceNotFoundError
from meho_backplane.connectors.net.allowlist import PROBE_ALLOWLIST_ENV, ProbeNotAllowedError
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.operations._errors import (
    result_ambiguous_connector,
    result_connector_error,
    result_connector_http_403,
    result_connector_not_found,
    result_connector_package_not_installed,
    result_connector_probe_refused,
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

_OP = "k8s.pod.list"

#: A made-up value from the target, put together at run time.
_TARGET_WORDS = "-".join(("gold", "lake", "tree"))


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


#: One builder call per error code whose text MEHO writes itself.
_OWN_TEXT_RESULTS: dict[str, Callable[[], OperationResult]] = {
    "ambiguous_connector": lambda: result_ambiguous_connector(
        _OP, "k8s", "1.30", "two candidates", 1.0
    ),
    "connector_package_not_installed": lambda: result_connector_package_not_installed(
        _OP, "k8s-1.x", "meho-connector-k8s", 1.0
    ),
    "connector_probe_refused": lambda: result_connector_probe_refused(
        "net.tcp_check",
        ProbeNotAllowedError("probe destination refused: empty host", host=""),
        1.0,
    ),
    "denied": lambda: result_denied(_OP, "the policy refuses this call", 1.0),
    "handler_unreachable": lambda: result_handler_unreachable(
        _OP, "meho_backplane.connectors.k8s.ops:missing", ImportError("x"), 1.0
    ),
    "invalid_params": lambda: result_invalid_params(_OP, [{"path": "$.n", "msg": "x"}], 1.0),
    "no_connector": lambda: result_no_connector(_OP, "k8s", "1.30", 1.0),
    "operation_left_out": lambda: result_operation_left_out(_OP, "k8s-1.x", None, 1.0),
    "rate_limited": lambda: result_rate_limited(
        _OP, kind="rate", limit=5, retry_after_seconds=30, duration_ms=1.0
    ),
    "unknown_connector": lambda: result_unknown_connector("k8s-9.x", _OP, 1.0),
    "unknown_op": lambda: result_unknown_op(_OP, 3, 1.0),
    "unqualified_target_version": lambda: result_unqualified_target_version(
        _OP,
        reason="this operation works only on target versions >=9.0,<10.0",
        target_product="vcenter",
        target_version="8.0.3",
        duration_ms=1.0,
    ),
    "connector_error, a login is required": lambda: result_connector_error(
        _OP, ConnectorLoginRequiredError("no login"), 1.0
    ),
    "connector_error, a credential read": lambda: result_connector_error(
        _OP, GcpSecretManagerReadError("read failed"), 1.0
    ),
    "connector_error, an HTTP error": lambda: result_connector_error(_OP, _forbidden(), 1.0),
    "connector_error, the connector's own sentence": lambda: result_connector_error(
        _OP, _OwnSentenceError("the account may not read licences"), 1.0
    ),
    "connector_timeout": lambda: result_connector_timeout(
        _OP, httpx.ConnectTimeout("timed out", request=_request()), 1.0
    ),
}


@pytest.mark.parametrize("case", sorted(_OWN_TEXT_RESULTS))
def test_text_meho_wrote_stays(case: str) -> None:
    """The check result keeps the error text of each case as it is."""
    result = _OWN_TEXT_RESULTS[case]()

    assert result.error
    assert _check_error_text(result.error, result.extras) == result.error


def test_probe_refusal_keeps_the_allowlist_name() -> None:
    """A refused probe keeps the name of the setting to change."""
    result = _OWN_TEXT_RESULTS["connector_probe_refused"]()

    assert PROBE_ALLOWLIST_ENV in str(_check_error_text(result.error, result.extras))


def test_version_mismatch_keeps_the_range() -> None:
    """A connector version mismatch keeps the version range."""
    result = _OWN_TEXT_RESULTS["unqualified_target_version"]()

    assert ">=9.0,<10.0" in str(_check_error_text(result.error, result.extras))


#: One builder call per error whose text holds words that MEHO did not write.
_TARGET_TEXT_RESULTS: dict[str, Callable[[], OperationResult]] = {
    "connector_http_403": lambda: result_connector_http_403(_OP, _forbidden(), 1.0),
    "not_found": lambda: result_connector_not_found(
        _OP, ConnectorResourceNotFoundError(["pod-1"], f"pod {_TARGET_WORDS} is gone"), 1.0
    ),
    "connector_unsupported": lambda: result_connector_unsupported(
        _OP, NotImplementedError(f"no {_TARGET_WORDS} here"), "unsupported_feature", "K8s", 1.0
    ),
}


@pytest.mark.parametrize("code", sorted(_TARGET_TEXT_RESULTS))
def test_other_text_gives_the_fixed_sentence(code: str) -> None:
    """An error text with words MEHO did not write gives the code and the fixed sentence."""
    result = _TARGET_TEXT_RESULTS[code]()

    assert _TARGET_WORDS in str(result.error)
    assert _check_error_text(result.error, result.extras) == f"{code}: {AUDIT_LOG_NOTE}"


def test_error_a_handler_returned_gives_the_fixed_sentence() -> None:
    """An error text with a code MEHO does not know gives the code and the fixed sentence."""
    extras: dict[str, object] = {"error_code": "vendor_fault"}

    assert _check_error_text(f"vendor_fault: {_TARGET_WORDS}", extras) == (
        f"vendor_fault: {AUDIT_LOG_NOTE}"
    )


@pytest.mark.parametrize(
    "extras",
    [
        {"error_code": f"connector error {_TARGET_WORDS}"},
        {"error_code": "connector_error", "exception_class": f"Error {_TARGET_WORDS}"},
        {},
    ],
    ids=["code is not a word", "class is not a word", "no code"],
)
def test_value_that_is_not_a_word_is_not_kept(extras: dict[str, object]) -> None:
    """A code or a class that is not one word is not kept, and neither is the text."""
    error = f"{extras.get('error_code')}: {extras.get('exception_class')}"

    text = _check_error_text(error, extras)

    assert _TARGET_WORDS not in str(text)
    assert str(text).endswith(AUDIT_LOG_NOTE)


def test_fixed_sentence_names_where_the_full_error_is() -> None:
    """The fixed sentence names the caller and the audit log, and asks for no new run."""
    assert "caller of the operation" in AUDIT_LOG_NOTE
    assert "audit log" in AUDIT_LOG_NOTE
    assert "run" not in AUDIT_LOG_NOTE.lower()
