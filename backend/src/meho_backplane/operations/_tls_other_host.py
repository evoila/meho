# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``connector_tls_verify_failed`` answer for a host that is not the target's own.

The TLS settings of a target (``verify_tls``, ``tls_ca_pin``,
``tls_server_name``) hold only for the target's own host and port. MEHO
checks every ``https`` request to another host, for example a sign-in host,
with its own trust store. When that check fails, the answer names the other
host and the reason the TLS library gave. It does not read the certificate
of the target's own host.
"""

from __future__ import annotations

import ssl
from typing import Any

import httpx

from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.cache_key import DEFAULT_PORTS
from meho_backplane.operations._errors import _sanitize_free_text

__all__ = ["other_host_of_failure", "result_other_host_tls_verify_failed"]


def other_host_of_failure(exc: httpx.ConnectError, connector: Any, target: Any) -> str | None:
    """The host of the failed request, when it is not the target's own host and port.

    The own host and port come from the connector's ``_own_origin``, the same
    rule the transport uses to pick the TLS setting. ``None`` means the
    failure is on the target's own host, or the request or the own origin
    is not known.
    """
    try:
        url = exc.request.url
    except RuntimeError:
        return None
    own_origin = getattr(connector, "_own_origin", None)
    if own_origin is None:
        return None
    try:
        own = own_origin(target)
    except (KeyError, ValueError, httpx.InvalidURL):
        return None
    host = url.raw_host.decode("ascii").lower()
    port = url.port if url.port is not None else DEFAULT_PORTS.get(url.scheme)
    if (host, port) == own:
        return None
    return host


def _verify_reason(exc: BaseException) -> str:
    """The ``verify_message`` of the first certificate error in the cause chain.

    The chain is ``httpx.ConnectError`` -> ``httpcore.ConnectError`` ->
    ``ssl.SSLCertVerificationError``. A trailing "." is taken off.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            message = getattr(current, "verify_message", None)
            if isinstance(message, str) and message.strip():
                return _sanitize_free_text(message.strip().rstrip("."))
            break
        current = current.__cause__
    return "the certificate check failed"


def result_other_host_tls_verify_failed(
    op_id: str,
    exc: BaseException,
    host: str,
    duration_ms: float,
) -> OperationResult:
    """Build the answer for a failed certificate check on another host."""
    remediation = f"Fix the certificate of {host}, or MEHO's trust store, so that the check passes."
    summary = (
        f"connector_tls_verify_failed: the certificate of {host} did not pass "
        f"MEHO's check: {_verify_reason(exc)}. {host} is not the target's own "
        f"host, so the TLS settings of the target do not apply there; MEHO "
        f"checks it with its own trust store. {remediation} See "
        f"docs/codebase/error-message-shape.md for the dispatch error convention."
    )
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras={
            "error_code": "connector_tls_verify_failed",
            "host": host,
            "exception_class": type(exc).__name__,
            "exception_message": _sanitize_free_text(str(exc)),
            "remediation_secure": remediation,
        },
    )
