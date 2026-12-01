# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``connector_tls_verify_failed`` answer for a host that is not the target's own.

The TLS settings of a target (``verify_tls``, ``tls_ca_pin``,
``tls_server_name``) hold only for the target's own host and port. MEHO
checks every ``https`` request to another host, for example a sign-in host,
with its own trust store. When that check fails, the answer names the other
host and gives the one remedy that works there: add its CA to MEHO's trust
store. It does not read the certificate of the target's own host.
"""

from __future__ import annotations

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


def result_other_host_tls_verify_failed(
    op_id: str,
    exc: BaseException,
    host: str,
    duration_ms: float,
) -> OperationResult:
    """Build the answer for a failed certificate check on another host."""
    remediation = (
        f"Add the CA that issued the certificate of {host} to MEHO's trust store: "
        f"point SSL_CERT_FILE at a CA bundle that includes it, or add it to the "
        f"chart trust bundle."
    )
    summary = (
        f"connector_tls_verify_failed: TLS certificate verification failed for "
        f"{host}, which is not the target's own host. MEHO checks every https "
        f"request to another host with its own trust store; the TLS settings of "
        f"the target do not apply there. {remediation} See "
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
