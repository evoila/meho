# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one way a connector package builds an ``httpx`` client.

The connector kit offers :func:`build_http_client` as
``kit.build_http_client``. It returns an ``httpx.AsyncClient`` whose request
hook is :func:`~meho_backplane.auth.principal_block.check_before_send`, so the
check of the caller's block runs right before each request, also before each
redirect hop. The template's guard test of a connector package reports every
other way to build an ``httpx`` client. See ``docs-site/extend/connector-kit.md``,
"A client your package builds".
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from meho_backplane.auth.principal_block import PrincipalBlockedStepError, check_before_send
from meho_backplane.connectors._shared.login_mark import (
    in_login_request,
    is_login,
    mark_as_login,
    mark_operation_sent,
)

__all__ = ["build_http_client"]

#: httpx errors raised before any bytes of the request reach the peer
#: (unless an httpcore trace event already confirmed headers were sent).
_PRE_SEND_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.InvalidURL,
    httpx.LocalProtocolError,
)

#: httpcore trace events fired right before headers leave the wire (carrying ``info["request"]``).
_SEND_START_TRACE_EVENTS = frozenset(
    {
        "http11.send_request_headers.started",
        "http2.send_request_headers.started",
    }
)

#: httpcore trace events confirming request headers were written to the wire.
_POST_SEND_TRACE_EVENTS = frozenset(
    {
        "http11.send_request_headers.complete",
        "http11.send_request_body.started",
        "http11.send_request_body.complete",
        "http11.receive_response_headers.started",
        "http2.send_request_headers.complete",
        "http2.send_request_body.started",
        "http2.send_request_body.complete",
        "http2.receive_response_headers.started",
    }
)


class _TrackedHttpClient(httpx.AsyncClient):
    """``httpx.AsyncClient`` that marks non-login operation requests as sent.

    Running in :meth:`_send_single_request` (before ``httpx.AsyncClient.send``
    builds any follow-up redirect request) ensures that post-send transport
    errors and unreadable redirect ``Location`` headers still record that the
    server received the request, while pre-send errors (connect / pool / URL /
    proxy tunnel / pre-send trace callback) and login requests do not. An
    httpcore ``trace`` hook tracks whether the operation's own headers (never
    an HTTPS proxy ``CONNECT`` tunnel request) reached the wire, catching
    post-send ``LocalProtocolError`` while keeping pre-send header errors
    unmarked.
    """

    def _is_login_for_send_tracking(self, request: httpx.Request) -> bool:
        return is_login(request) or in_login_request()

    async def _send_single_request(self, request: httpx.Request) -> httpx.Response:
        # Let httpx validate the request stream before send tracking starts: a
        # synchronous stream raises RuntimeError before any transport runs.
        if not isinstance(request.stream, httpx.AsyncByteStream):
            return await super()._send_single_request(request)
        is_login_req = self._is_login_for_send_tracking(request)
        if is_login_req:
            mark_as_login(request)
            return await super()._send_single_request(request)

        extensions = request.extensions
        had_trace = "trace" in extensions
        orig_trace = extensions.get("trace")
        saw_any_trace = False
        op_send_started = False
        wire_sent = False
        in_proxy_connect = False
        orig_trace_failed = False
        op_method_is_connect = request.method.upper() == "CONNECT"

        async def _send_trace(event_name: str, info: dict[str, Any]) -> None:
            nonlocal saw_any_trace, op_send_started, wire_sent, in_proxy_connect, orig_trace_failed
            saw_any_trace = True
            if event_name in _SEND_START_TRACE_EVENTS:
                traced_req = info.get("request")
                traced_method = getattr(traced_req, "method", None)
                in_proxy_connect = not op_method_is_connect and traced_method in (
                    b"CONNECT",
                    "CONNECT",
                )
                if not in_proxy_connect:
                    op_send_started = True
            elif event_name in _POST_SEND_TRACE_EVENTS and not in_proxy_connect:
                wire_sent = True
            elif event_name in (
                "http11.response_closed.complete",
                "http2.response_closed.complete",
                "connection.start_tls.started",
            ):
                in_proxy_connect = False
            if orig_trace is not None:
                try:
                    await orig_trace(event_name, info)
                except Exception:
                    orig_trace_failed = True
                    raise

        extensions["trace"] = _send_trace
        try:
            response = await super()._send_single_request(request)
        except (*_PRE_SEND_TRANSPORT_ERRORS, PrincipalBlockedStepError):
            if wire_sent:
                mark_operation_sent()
            raise
        except Exception:
            if saw_any_trace:
                if wire_sent or (op_send_started and not orig_trace_failed):
                    mark_operation_sent()
            elif not orig_trace_failed:
                mark_operation_sent()
            raise
        finally:
            if had_trace:
                extensions["trace"] = orig_trace
            else:
                extensions.pop("trace", None)
        mark_operation_sent()
        return response


def _retries(transport: httpx.AsyncBaseTransport | None) -> int:
    """The connection retries of *transport*: -1 when they cannot be known."""
    if transport is None or isinstance(transport, httpx.MockTransport):
        return 0
    if not isinstance(transport, httpx.AsyncHTTPTransport):
        return -1
    if type(transport).handle_async_request is not httpx.AsyncHTTPTransport.handle_async_request:
        return -1
    retries = getattr(getattr(transport, "_pool", None), "_retries", None)
    # Unknown means "may retry": refuse rather than guess.
    return retries if isinstance(retries, int) else -1


def build_http_client(
    *,
    event_hooks: Mapping[str, list[Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    mounts: Mapping[str, httpx.AsyncBaseTransport | None] | None = None,
    **options: Any,
) -> httpx.AsyncClient:
    """Return an ``httpx.AsyncClient`` that checks the caller's block before each request.

    It takes the options of ``httpx.AsyncClient``, for example ``base_url``,
    ``timeout``, ``verify``, ``auth`` and ``follow_redirects`` (``False`` by
    default: the client follows no redirects). When it follows redirects, the
    check also runs before each redirect hop.

    *event_hooks* may hold hooks of the package. The check is added as the last
    ``"request"`` hook, so it runs right before the request goes out.

    A transport (*transport*, or one in *mounts*) must not retry by itself:
    such a retry sends again without the hook. So the function takes only
    ``None``, an ``httpx.MockTransport`` and an ``httpx.AsyncHTTPTransport``
    with ``retries=0``. A transport class with its own send method
    (``handle_async_request``) is refused. It refuses every other transport with
    :class:`ValueError`, because it cannot know whether that transport sends
    again by itself. A package that wants a retry sends the request again
    through the client, and the check runs again.
    """
    for name, given in [
        ("transport", transport),
        *((f"mounts[{k!r}]", v) for k, v in (mounts or {}).items()),
    ]:
        if _retries(given) != 0:
            raise ValueError(
                f"build_http_client: {name} retries by itself, without the check of the "
                "caller's block; use httpx.AsyncHTTPTransport(retries=0) and send a retry "
                "again through the client"
            )
    hooks = {key: list(value) for key, value in (event_hooks or {}).items()}
    hooks["request"] = [*hooks.get("request", []), check_before_send]
    return _TrackedHttpClient(event_hooks=hooks, transport=transport, mounts=mounts, **options)
