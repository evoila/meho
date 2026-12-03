# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the reason of a failed probe (``connectors/_shared/fingerprint.py``).

:func:`failure_reason` picks the reason from the class of the error, and
:func:`unreachable_fingerprint` stores it with the class name. The stored
error never holds ``str(exc)``: the text of a driver error can carry the
login's user name, a URL or an address (#3297).
"""

from __future__ import annotations

import ssl
from typing import get_args

import httpx
import pytest

from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.credential_backend import CredentialsReadError
from meho_backplane.connectors._shared.dial_guard import DialHostUnresolvedError
from meho_backplane.connectors._shared.fingerprint import (
    address_refusal,
    failure_reason,
    redact_fingerprint_error,
    unreachable_fingerprint,
)
from meho_backplane.connectors._shared.login_mark import mark_as_login
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.adapters.http import SsrfBlockedError
from meho_backplane.connectors.schemas import ProbeFailureReason
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError

_RULE_TEXT = "target destination is not a public address; refusing it"


class _LoginError(Exception):
    """Stand-in for a driver auth exception whose message carries a username."""


def _wrapped(outer: BaseException, inner: BaseException) -> BaseException:
    """*outer* raised from *inner*, as a driver wraps an error."""
    try:
        try:
            raise inner
        except BaseException as exc:
            raise outer from exc
    except BaseException as caught:
        return caught


def _status_error(code: int, *, login: bool = False) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://system.invalid/api/version")
    if login:
        mark_as_login(request)  # As the shared HTTP client marks each login it sends.
    return httpx.HTTPStatusError(
        "client error for url https://system.invalid/api/version",
        request=request,
        response=httpx.Response(code, request=request),
    )


def test_emits_type_name_and_reason_only() -> None:
    exc = _LoginError("Login failed for user 'sql_svc_acct'")
    assert redact_fingerprint_error(exc, "auth_failed") == "_LoginError: auth_failed"


@pytest.mark.parametrize("reason", get_args(ProbeFailureReason))
def test_never_embeds_the_raw_message(reason: ProbeFailureReason) -> None:
    """The username in the exception message never survives redaction."""
    exc = _LoginError("Login failed for user 'leaky_username'")
    redacted = redact_fingerprint_error(exc, reason)
    assert redacted == f"_LoginError: {reason}"
    assert "leaky_username" not in redacted


@pytest.mark.parametrize(
    ("exc", "kwargs", "reason"),
    [
        (TargetDestinationBlockedError(_RULE_TEXT), {}, "address_refused"),
        (DialHostUnresolvedError(_RULE_TEXT), {}, "name_unresolved"),
        # The shared HTTP client wraps the rule's error; the chain still counts.
        (
            _wrapped(SsrfBlockedError(_RULE_TEXT), DialHostUnresolvedError(_RULE_TEXT)),
            {},
            "name_unresolved",
        ),
        # The rule's error is a ValueError, but never a refused login.
        (TargetDestinationBlockedError(_RULE_TEXT), {"login_refused": True}, "address_refused"),
        (
            _wrapped(httpx.ConnectError("tls"), ssl.SSLCertVerificationError("bad")),
            {},
            "tls_failed",
        ),
        # HTTPS to a plain HTTP port: a TLS error that is not about the
        # certificate is ``other``, never ``tls_failed`` or ``connect_failed``.
        (
            _wrapped(httpx.ConnectError("tls"), ssl.SSLError(1, "WRONG_VERSION_NUMBER")),
            {},
            "other",
        ),
        # The system took the login but refused the read.
        (RuntimeError("forbidden"), {"access_denied": True}, "access_denied"),
        (_status_error(401), {}, "auth_failed"),
        # 403: by the failed request. A read is refused; the login request is not.
        (_status_error(403), {}, "access_denied"),
        (_status_error(403, login=True), {}, "auth_failed"),
        (_status_error(401, login=True), {}, "auth_failed"),
        (_status_error(404), {}, "other"),
        (
            ConnectorAuthError("login refused", status_code=401, cause="refused"),
            {},
            "auth_failed",
        ),
        (_LoginError("Login failed for user 'u'"), {"login_refused": True}, "auth_failed"),
        (ConnectionRefusedError("refused"), {}, "connect_failed"),
        (httpx.ConnectError("All connection attempts failed"), {}, "connect_failed"),
        (_LoginError("no server"), {"connect_errors": (_LoginError,)}, "connect_failed"),
        # MEHO's own credential read is not a fault of the system.
        (CredentialsReadError("no secret"), {"login_refused": False}, "other"),
        (VaultClientError("vault down"), {}, "other"),
        (RuntimeError("anything else"), {}, "other"),
    ],
)
def test_reason_comes_from_the_class(
    exc: BaseException, kwargs: dict[str, object], reason: str
) -> None:
    assert failure_reason(exc, **kwargs) == reason  # type: ignore[arg-type]


def test_address_refusal_finds_the_rule_error_deeper_in_the_chain() -> None:
    inner = TargetDestinationBlockedError(_RULE_TEXT)
    outer = _wrapped(RuntimeError("probe failed"), _wrapped(SsrfBlockedError("x"), inner))
    assert address_refusal(outer) is inner
    assert address_refusal(RuntimeError("no rule")) is None
    assert address_refusal(None) is None


def test_unreachable_fingerprint_keeps_the_rule_text_and_drops_the_system_text() -> None:
    exc = _wrapped(SsrfBlockedError(_RULE_TEXT), TargetDestinationBlockedError(_RULE_TEXT))
    fp = unreachable_fingerprint(
        exc, vendor="v", product="p", probe_method="GET /x", extras={"flavour": "f"}
    )
    assert fp.reachable is False
    assert fp.reason == "address_refused"
    assert fp.refusal == _RULE_TEXT
    assert fp.extras == {"flavour": "f", "error": "SsrfBlockedError: address_refused"}


def test_unreachable_fingerprint_has_no_url_of_an_http_error() -> None:
    fp = unreachable_fingerprint(_status_error(401), vendor="v", product="p", probe_method="m")
    assert fp.reason == "auth_failed"
    assert fp.refusal is None
    assert fp.extras["error"] == "HTTPStatusError: auth_failed"
    assert "system.invalid" not in fp.model_dump_json()


def test_the_http_clients_wrap_keeps_the_rule_error_without_a_chain() -> None:
    """A layer that drops the chain still leaves the rule's error on the wrap."""
    inner = DialHostUnresolvedError(_RULE_TEXT)
    wrap = SsrfBlockedError(str(inner), refusal=inner)
    assert wrap.__cause__ is None
    assert address_refusal(wrap) is inner
    assert failure_reason(wrap) == "name_unresolved"


def test_a_connector_package_built_against_an_older_meho_still_imports() -> None:
    """The two old names stay: a package of the connectors repo imports them."""
    from meho_backplane.connectors._shared.fingerprint import FingerprintFailureReason
    from meho_backplane.connectors.adapters.ssh import fingerprint_error_extras

    assert FingerprintFailureReason is ProbeFailureReason
    extras = fingerprint_error_extras(TargetDestinationBlockedError(_RULE_TEXT))
    assert extras == {"error": "TargetDestinationBlockedError: address_refused"}
