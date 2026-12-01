# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``connector_tls_verify_failed`` answer for a host that is not the target's own.

The TLS settings of a target (``verify_tls``, ``tls_ca_pin``,
``tls_server_name``) hold only for the target's own host and port. MEHO
checks every ``https`` request to another host or port, for example a
sign-in host, with its own trust store. When that check fails, the answer
names that host and port and one of MEHO's own reason sentences, chosen by
the verify code of the TLS library. It holds no text of the TLS library.
It does not read the certificate of the target's own host.
"""

from __future__ import annotations

import ipaddress
import ssl
from typing import Any, NamedTuple

import httpx

from meho_backplane.auth.store_errors import STORE_ADDRESS_MARK
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.cache_key import DEFAULT_PORTS
from meho_backplane.settings import get_settings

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


_REASONS: dict[int, str] = {
    2: "the certificate is not signed by an issuer that MEHO trusts",
    9: "the certificate is not valid yet",
    10: "the certificate has expired",
    18: "the certificate is self-signed and MEHO does not trust it",
    19: "the certificate chain ends in a self-signed root certificate that MEHO does not trust",
    20: "the certificate is not signed by an issuer that MEHO trusts",
    21: "the certificate is not signed by an issuer that MEHO trusts",
    23: "the certificate is revoked",
    62: "the certificate is not valid for this host name or address",
    64: "the certificate is not valid for this host name or address",
}
"""MEHO's reason sentence for each OpenSSL verify code (``X509_V_ERR_*``)."""


def _verify_code(exc: BaseException) -> int | None:
    """The ``verify_code`` of the first certificate error in the exception chain.

    The chain is ``httpx.ConnectError`` -> ``httpcore.ConnectError`` ->
    ``ssl.SSLCertVerificationError``. In a real handshake the last step is
    linked by ``__context__``, not by ``__cause__``, so both links are
    followed.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            code = getattr(current, "verify_code", None)
            return code if isinstance(code, int) and not isinstance(code, bool) else None
        current = current.__cause__ or current.__context__
    return None


def _verify_reason(code: int | None) -> str:
    """MEHO's own sentence for the verify *code*; never text of the TLS library."""
    if code is None:
        return "the certificate check failed"
    return _REASONS.get(code, f"the certificate check failed (OpenSSL verify code {code})")


def _normal_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | str:
    """*host* in one form, so that two spellings of the same host compare equal.

    Brackets, a zone id (``%en0``, in a URL ``%25en0``) and a trailing dot are
    taken off. An IP address becomes its value; an IPv4-mapped or
    IPv4-compatible IPv6 address becomes the IPv4 value. A name is lower case.
    """
    bare = host.strip().removeprefix("[").removesuffix("]").split("%", 1)[0].rstrip(".")
    try:
        value = ipaddress.ip_address(bare)
    except ValueError:
        return bare.lower()
    if isinstance(value, ipaddress.IPv6Address):
        if value.ipv4_mapped is not None:
            return value.ipv4_mapped
        if 1 < int(value) < 2**32:
            return ipaddress.IPv4Address(int(value))
    return value


def _is_store_host(host: str) -> bool:
    """Say whether *host* is the host of the configured secret store.

    Only the host is compared, not the port.
    """
    try:
        addr = get_settings().vault_addr
    except Exception:  # never raise on an error path
        return False
    if addr is None or not addr.host:
        return False
    return _normal_host(host) == _normal_host(addr.host)


def result_other_host_tls_verify_failed(
    op_id: str,
    exc: BaseException,
    other: OtherOrigin,
    duration_ms: float,
) -> OperationResult:
    """Build the answer for a failed certificate check on another host or port.

    The host and port come only from *other*; the reason is one of MEHO's own
    sentences. No text of the TLS library goes into the answer.
    """
    store = _is_store_host(other.host)
    where = STORE_ADDRESS_MARK if store else other.address
    code = _verify_code(exc)
    reason = _verify_reason(code)
    which = "another port of the target's host" if other.same_host else "not the target's own host"
    remediation = (
        f"Fix the certificate of {where}, or MEHO's trust store, so that the check passes."
    )
    summary = (
        f"connector_tls_verify_failed: the certificate of {where} did not pass "
        f"MEHO's check: {reason}. {where} is {which}, so the TLS "
        f"settings of the target do not apply there; MEHO checks it with its "
        f"own trust store. {remediation} See "
        f"docs/codebase/error-message-shape.md for the dispatch error convention."
    )
    extras: dict[str, Any] = {
        "error_code": "connector_tls_verify_failed",
        "host": STORE_ADDRESS_MARK if store else other.host,
        "port": other.port,
        "exception_class": type(exc).__name__,
        "exception_message": f"certificate check failed on {where}: {reason}",
        "remediation_secure": remediation,
    }
    if code is not None:
        extras["verify_code"] = code
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )
