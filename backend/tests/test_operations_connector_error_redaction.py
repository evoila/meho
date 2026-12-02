# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tier-1 redaction of free-text diagnostics in the error builders.

The ``operations/_errors.py`` result builders surface free text taken
from ``str(exc)`` or an upstream response body
(``extras["exception_message"]`` / ``extras["upstream_message"]`` /
``extras["detail"]`` and the ``error`` summary tails built from them).
That text used to be length-capped only; these tests pin the hardened
contract: every such string runs through the Tier-1 redactor **before**
the cap, so a credential-bearing exception or upstream body yields no
unredacted secret anywhere in the returned
:class:`~meho_backplane.connectors.OperationResult` -- and redaction
runs first so a secret straddling the cap boundary cannot survive as a
cleartext fragment the patterns no longer match.

Benign diagnostics must pass through unchanged: the sanitizer uses the
packaged default policy (credential-shaped patterns only -- no
UUID / IP / FQDN rules), so hosts, status lines, and remediation text
stay legible.
"""

from __future__ import annotations

import json

import httpx
import pytest

from meho_backplane.connectors.base import ConnectorUpstreamError
from meho_backplane.operations._errors import (
    result_ambiguous_connector,
    result_connector_error,
    result_connector_http_403,
    result_connector_timeout,
    result_connector_tls_verify_failed,
    result_no_connector,
)

# Credential fixtures assembled from fragments so gitleaks' built-in
# rules do not false-positive on the test source (the
# ``test_redaction_patterns.py`` posture).
_PASSWORD_SECRET = "P@ssw0rd" + "!withMore"
_PASSWORD_TEXT = "login failed for dsn admin:" + "password" + "=" + _PASSWORD_SECRET
_BEARER_SECRET = "eyJtoken" + "$value!123" + "abcdef"
_BEARER_TEXT = "request rejected; header was " + "Bearer " + _BEARER_SECRET
# A bare JWT: no ``Bearer`` or ``token=`` before it, so only the ``jwt``
# rule hides it, and that rule needs all three parts.
_JWT_HEADER = "eyJ" + "madeUpHeader0"
_JWT_SECRET = _JWT_HEADER + "." + "madeUpPayload" * 4 + "." + "madeUpSignature0"


class _Target:
    host = "vcenter.lab.example.com"


@pytest.mark.parametrize(
    ("exc_type", "phase", "configured_timeout"),
    [
        (httpx.ReadTimeout, "read", 30.0),
        (httpx.ConnectTimeout, "connect", 5.0),
        (httpx.NetworkError, "transport", None),
    ],
)
def test_connector_timeout_has_structured_phase_and_budget(
    exc_type: type[httpx.TransportError], phase: str, configured_timeout: float | None
) -> None:
    request = httpx.Request("GET", "https://upstream.test/api")
    request.extensions["timeout"] = {"connect": 5.0, "read": 30.0, "write": 30.0, "pool": 5.0}
    result = result_connector_timeout("op.read", exc_type("transport fault", request=request), 12.5)
    assert result.status == "error"
    assert result.error == f"connector_timeout: {exc_type.__name__}"
    assert result.duration_ms == 12.5
    assert result.extras["error_code"] == "connector_timeout"
    assert result.extras["phase"] == phase
    assert result.extras["configured_timeout"] == configured_timeout
    assert result.extras["exception_class"] == exc_type.__name__


def test_connector_error_redacts_labelled_password() -> None:
    """``str(exc)`` carrying ``password=...`` never reaches extras raw."""
    result = result_connector_error("op.read", RuntimeError(_PASSWORD_TEXT), 1.0)
    msg = result.extras["exception_message"]
    assert "[REDACTED:api_key]" in msg
    assert _PASSWORD_SECRET not in msg
    assert "P@ssw0rd" not in msg
    assert "withMore" not in msg
    # The structured envelope shape is unchanged.
    assert result.error == "connector_error: RuntimeError"
    assert result.extras["error_code"] == "connector_error"
    assert result.extras["exception_class"] == "RuntimeError"


def test_connector_error_redacts_bearer_token() -> None:
    """A bearer token inside the exception text is redacted."""
    result = result_connector_error("op.read", ValueError(_BEARER_TEXT), 1.0)
    msg = result.extras["exception_message"]
    assert "[REDACTED:bearer_token]" in msg
    assert _BEARER_SECRET not in msg


def test_connector_upstream_error_sets_status_and_redacted_message() -> None:
    """A ``ConnectorUpstreamError`` lands its status and redacted message in extras."""
    exc = ConnectorUpstreamError(
        "the API server rejected the call (HTTP 403 Forbidden)",
        http_status=403,
        upstream_message=_BEARER_TEXT,
    )
    result = result_connector_error("k8s.apply", exc, 1.0)
    assert result.status == "error"
    assert result.extras["http_status"] == 403
    assert result.extras["upstream_message"].startswith("request rejected; header was ")
    assert _BEARER_SECRET not in repr(result.model_dump())


def test_connector_upstream_error_without_message() -> None:
    """An empty upstream body yields ``upstream_message=None``, like the httpx path."""
    exc = ConnectorUpstreamError("rejected (HTTP 500)", http_status=500, upstream_message=None)
    result = result_connector_error("k8s.apply", exc, 1.0)
    assert result.extras["http_status"] == 500
    assert result.extras["upstream_message"] is None


def test_connector_error_redacts_before_capping() -> None:
    """Redaction runs before the length cap.

    The JWT starts before the 256-character cut and ends after it.
    Capping first would cut it inside its second part. The ``jwt`` rule
    then no longer matches, and the part before the cut stays in
    cleartext in the envelope.
    """
    text = "x" * 220 + " " + _JWT_SECRET + " " + "y" * 60
    result = result_connector_error("op.read", RuntimeError(text), 1.0)
    msg = result.extras["exception_message"]
    assert _JWT_HEADER not in msg
    assert "[REDACTED:jwt]" in msg
    assert msg.endswith("...<truncated>")


def test_connector_error_benign_message_unchanged() -> None:
    """No over-redaction: a benign diagnostic passes through verbatim."""
    text = "connection refused by 10.0.0.5 (vcenter.lab.example.com)"
    result = result_connector_error("op.read", RuntimeError(text), 1.0)
    # The default policy carries no UUID/IP/FQDN rules, so hosts stay
    # legible for diagnosis.
    assert result.extras["exception_message"] == text


def test_connector_error_long_benign_message_still_capped() -> None:
    """The 256-char cap discipline is preserved after redaction."""
    text = "boom " * 100
    result = result_connector_error("op.read", RuntimeError(text), 1.0)
    msg = result.extras["exception_message"]
    assert msg.endswith("...<truncated>")
    assert len(msg) == 256 + len("...<truncated>")


def test_tls_verify_failed_redacts_exception_message() -> None:
    """The TLS builder's ``exception_message`` is redacted too."""
    exc = ConnectionError(
        "[SSL: CERTIFICATE_VERIFY_FAILED] via proxy " + _BEARER_TEXT,
    )
    result = result_connector_tls_verify_failed("op.read", exc, _Target(), 1.0)
    msg = result.extras["exception_message"]
    assert "[SSL: CERTIFICATE_VERIFY_FAILED]" in msg
    assert _BEARER_SECRET not in msg
    assert "[REDACTED:bearer_token]" in msg


def test_http_403_upstream_message_redacted_in_extras_and_summary() -> None:
    """Upstream body text is redacted before extras AND the summary tail."""
    request = httpx.Request("GET", "https://upstream.test/api")
    response = httpx.Response(
        403,
        json={"message": "denied for " + "token" + ": " + "ghp_secret!" + "value123"},
        request=request,
    )
    exc = httpx.HTTPStatusError("403", request=request, response=response)
    result = result_connector_http_403("op.write", exc, 1.0)
    upstream = result.extras["upstream_message"]
    assert "[REDACTED:api_key]" in upstream
    assert "ghp_secret" not in upstream
    assert "ghp_secret" not in (result.error or "")


def test_http_403_upstream_body_of_name_value_pairs_hides_the_secret_pair_value() -> None:
    """A body that lists fields as name/value pairs hides the value of the secret-named pair.

    The body is not a ``message`` object, so the raw text goes through the
    sanitizer. The ``USER`` pair stays; the ``PASSWORD`` pair value is replaced
    in ``extras`` and in the summary tail.
    """
    request = httpx.Request("GET", "https://upstream.test/api/credentials")
    response = httpx.Response(
        403,
        json=[{"name": "USER", "value": "root"}, {"name": "PASSWORD", "value": _PASSWORD_SECRET}],
        request=request,
    )
    exc = httpx.HTTPStatusError("403", request=request, response=response)
    result = result_connector_http_403("op.read", exc, 1.0)
    upstream = result.extras["upstream_message"]
    assert json.loads(upstream) == [
        {"name": "USER", "value": "root"},
        {"name": "PASSWORD", "value": "[REDACTED:param_name]"},
    ]
    assert upstream in (result.error or "")
    assert _PASSWORD_SECRET not in repr(result.model_dump())


@pytest.mark.parametrize(
    "body",
    [
        '[{"name": "USER", "value": "root"}, {"name": "\\u0050ASSWORD", "value": "SECRET"}]',
        '[{"name": "USER", "value": "root"}, {"value": "SECRET", "name": "\\u0050ASSWORD"}]',
    ],
)
def test_http_403_upstream_body_with_an_escaped_pair_name_hides_the_secret_pair_value(
    body: str,
) -> None:
    """A pair whose name is written with a JSON escape hides its value like a plain name.

    The body text keeps the escape; the name is read by what it says. Both
    member orders are covered.
    """
    request = httpx.Request("GET", "https://upstream.test/api/credentials")
    response = httpx.Response(
        403,
        content=body.replace("SECRET", _PASSWORD_SECRET).encode(),
        headers={"content-type": "application/json"},
        request=request,
    )
    exc = httpx.HTTPStatusError("403", request=request, response=response)
    result = result_connector_http_403("op.read", exc, 1.0)
    upstream = result.extras["upstream_message"]
    assert "\\u0050ASSWORD" in upstream
    assert json.loads(upstream) == json.loads(body.replace("SECRET", "[REDACTED:param_name]"))
    assert upstream in (result.error or "")
    assert _PASSWORD_SECRET not in repr(result.model_dump())


@pytest.mark.parametrize("credential_text", [_PASSWORD_TEXT, _BEARER_TEXT])
def test_no_connector_exception_message_redacted(credential_text: str) -> None:
    """Resolver-diagnostic passthrough is sanitized at the builder."""
    result = result_no_connector(
        "op.read",
        "vsphere",
        "8.0",
        1.0,
        exception_message=credential_text,
    )
    msg = result.extras["exception_message"]
    assert "[REDACTED:" in msg
    assert _PASSWORD_SECRET not in msg
    assert _BEARER_SECRET not in msg


def test_ambiguous_connector_exception_message_redacted() -> None:
    """Same guarantee on the ambiguous-resolution sibling."""
    result = result_ambiguous_connector(
        "op.read",
        "vsphere",
        "8.0",
        "candidates=[a, b]; seen header " + "Bearer " + _BEARER_SECRET,
        1.0,
    )
    msg = result.extras["exception_message"]
    assert "candidates=[a, b]" in msg
    assert _BEARER_SECRET not in msg
    assert "[REDACTED:bearer_token]" in msg


def test_a_model_refusal_names_the_field_and_rule_never_the_input() -> None:
    """A handler's model refusal names each field and rule, never the sent value."""
    from pydantic import BaseModel, ValidationError, field_validator

    class _Body(BaseModel):
        port: int
        notes: dict[str, str]

        @field_validator("notes")
        @classmethod
        def _short(cls, value: dict[str, str]) -> dict[str, str]:
            raise ValueError("notes may hold at most one key")

    made = "made" + "-value-7f3a"
    with pytest.raises(ValidationError) as caught:
        _Body.model_validate({"port": "not-a-port", "notes": {"a": "1", "b": made}})

    result = result_connector_error("op.write", caught.value, 1.0)

    text = json.dumps(result.extras, default=str) + str(result.error)
    assert made not in text
    assert "not-a-port" not in text
    msg = result.extras["exception_message"]
    assert "port: Input should be a valid integer" in msg
    assert "notes: the value is not valid (value_error)" in msg
    assert "at most one key" not in msg
