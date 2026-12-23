# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check ``OTEL_EXPORTER_OTLP_ENDPOINT`` before anything is sent.

The value can hold a password by mistake (``https://user:password@host``),
so no error here repeats any part of it.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

__all__ = ["OtlpEndpointError", "check_endpoint"]


class OtlpEndpointError(ValueError):
    """``OTEL_EXPORTER_OTLP_ENDPOINT`` is set to a value MEHO cannot use."""

    def __init__(self, problem: str) -> None:
        super().__init__(
            f"OTEL_EXPORTER_OTLP_ENDPOINT {problem}. Set it to the base address of the "
            "collector, for example http://otel-collector:4318, or leave it empty "
            "to send nothing."
        )


def check_endpoint(endpoint: str) -> str:
    """Return *endpoint* without a slash at its end, or raise :class:`OtlpEndpointError`."""
    if not endpoint.isascii() or not endpoint.isprintable() or " " in endpoint:
        raise OtlpEndpointError("holds a space or a character that an address cannot have")
    try:
        parts = urlsplit(endpoint)
        port = parts.port
        httpx.URL(endpoint)
    except (ValueError, httpx.InvalidURL):
        raise OtlpEndpointError("is not a valid address") from None
    if parts.scheme not in ("http", "https"):
        raise OtlpEndpointError("must start with http:// or https://")
    if not parts.hostname or port == 0:
        raise OtlpEndpointError("has no usable host name or port")
    if "@" in parts.netloc:
        raise OtlpEndpointError("must not hold a user name or a password")
    if "?" in endpoint or "#" in endpoint:
        raise OtlpEndpointError("must not hold a query or a fragment")
    return endpoint.rstrip("/")
