# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Errors that come before a login is sent, and a client that raises one.

A login keeps such an error as it is, with its chain, because it cannot
quote a secret. Tests check that the probe reason and the "certificate not
trusted" answer still see the chain.
"""

from __future__ import annotations

import ssl
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from meho_backplane.connectors.adapters.http import SsrfBlockedError


def _tls_verify_error() -> httpx.ConnectError:
    """A ``ConnectError`` caused by a certificate MEHO does not trust, as httpx raises it."""
    try:
        try:
            raise ssl.SSLCertVerificationError(1, "certificate verify failed")
        except ssl.SSLCertVerificationError as cause:
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]") from cause
    except httpx.ConnectError as error:
        return error


#: Builders of errors before the request is sent, by name.
NOT_SENT_ERRORS: dict[str, Callable[[], httpx.RequestError]] = {
    "connection refused": lambda: httpx.ConnectError("connection refused"),
    "address rule": lambda: SsrfBlockedError("target destination is not a public address"),
    "certificate not trusted": _tls_verify_error,
    "connect timeout": lambda: httpx.ConnectTimeout("timed out"),
}


def failing_client(
    base_url: str, error: Exception
) -> Callable[[Any, Any], Awaitable[httpx.AsyncClient]]:
    """A ``_http_client`` whose client raises *error* as is, with its chain.

    respx chains its own error to a raised side effect, so this uses a plain
    mock transport.
    """

    def _raise(_request: httpx.Request) -> httpx.Response:
        raise error

    async def _client(_self: Any, _target: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(_raise))

    return _client
