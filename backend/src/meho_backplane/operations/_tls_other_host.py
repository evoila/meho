# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``connector_tls_verify_failed`` answer for a host that is not the target's own.

The TLS settings of a target (``verify_tls``, ``tls_ca_pin``,
``tls_server_name``) hold only for the target's own host and port. MEHO
checks every ``https`` request to another host or port, for example a
sign-in host, with its own trust store. When that check fails, the answer
names that host and port and the reason the TLS library gave. It does not
read the certificate of the target's own host.
"""

from __future__ import annotations

import ssl
from typing import Any, NamedTuple

import httpx

from meho_backplane.auth.store_errors import hide_store_address
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.cache_key import DEFAULT_PORTS
from meho_backplane.operations._errors import _sanitize_free_text

__all__ = ["OtherOrigin", "other_host_of_failure", "result_other_host_tls_verify_failed"]


class OtherOrigin(NamedTuple):
    """The host and port of a failed request that is not the target's own."""

    host: str
    port: int | None
    same_host: bool

    @property
    def address(self) -> str:
        """``host:port``, with an IPv6 host in brackets."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port is None else f"{host}:{self.port}"


def other_host_of_failure(
    exc: httpx.ConnectError, connector: Any, target: Any
) -> OtherOrigin | None:
    """The host and port of the failed request, when they are not the target's own.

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
    return OtherOrigin(host=host, port=port, same_host=host == own[0])


def _verify_reason(exc: BaseException) -> str:
    """The ``verify_message`` of the first certificate error in the exception chain.

    The chain is ``httpx.ConnectError`` -> ``httpcore.ConnectError`` ->
    ``ssl.SSLCertVerificationError``. In a real handshake the last step is
    linked by ``__context__``, not by ``__cause__``, so both links are
    followed. A trailing "." is taken off.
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
        current = current.__cause__ or current.__context__
    return "the certificate check failed"


def _hide_store(address: str) -> str:
    """*address* with the secret store address replaced by its mark.

    The ``//`` in front marks the text as an address, so a store host of one
    word is replaced too.
    """
    return hide_store_address(f"//{address}").removeprefix("//")


def _shown_host(host: str) -> str:
    """*host*, or the store mark when it is the secret store's host.

    The store mask reads an IPv6 host in brackets, as in a URL.
    """
    as_in_url = f"[{host}]" if ":" in host else host
    hidden = _hide_store(as_in_url)
    return host if hidden == as_in_url else hidden


def result_other_host_tls_verify_failed(
    op_id: str,
    exc: BaseException,
    other: OtherOrigin,
    duration_ms: float,
) -> OperationResult:
    """Build the answer for a failed certificate check on another host or port."""
    where = _hide_store(other.address)
    which = "another port of the target's host" if other.same_host else "not the target's own host"
    remediation = (
        f"Fix the certificate of {where}, or MEHO's trust store, so that the check passes."
    )
    summary = (
        f"connector_tls_verify_failed: the certificate of {where} did not pass "
        f"MEHO's check: {_verify_reason(exc)}. {where} is {which}, so the TLS "
        f"settings of the target do not apply there; MEHO checks it with its "
        f"own trust store. {remediation} See "
        f"docs/codebase/error-message-shape.md for the dispatch error convention."
    )
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras={
            "error_code": "connector_tls_verify_failed",
            "host": _shown_host(other.host),
            "port": other.port,
            "exception_class": type(exc).__name__,
            "exception_message": _sanitize_free_text(str(exc)),
            "remediation_secure": remediation,
        },
    )
