# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One connect-time address check for every connector driver.

A target's address is checked when the target is saved (the target
address check in :mod:`meho_backplane.targets`). This module checks it again at
the moment a connector opens a connection, for every driver: the HTTP
transport, SSH, Postgres, MSSQL, MongoDB, Kubernetes, and the OVF upload
client. It uses the same rules, the same operator allowlist and the same
DNS lookup as the save-time check, so the two can never disagree about an
address.

The rules at connect time:

* An IP literal is checked directly.
* A host name is resolved once. Every answer is checked, and the caller
  dials only those checked addresses: the first one, then the next when a
  connection attempt fails (:func:`connect_checked`). The driver never
  looks the name up a second time, so the address it reaches is the
  address that was checked. This holds for a name listed verbatim on the
  allowlist too: it admits its private answers, but never one in a
  protected range (loopback, link-local, the cluster's own ranges; see
  :mod:`meho_backplane.targets.ssrf_guard`).
* A host name that does not resolve is refused
  (:class:`DialHostUnresolvedError`), also a name listed verbatim on the
  allowlist. MEHO does not connect to an address it could not check, and
  a driver that looked the name up itself could get an answer that was
  never checked. At save time such a name is still accepted, because the
  backplane may not share the target's DNS view yet.
* Only a destination that MEHO hands to a proxy (the Kubernetes client
  behind a proxy) keeps a listed name that does not resolve here: the
  proxy looks it up in its own network (``name_for_proxy``).

A refusal raises ``TargetDestinationBlockedError`` (a
:class:`ValueError`), so each connector's existing error mapping turns
it into a normal connector error. The message never names the resolved
address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

from aiohttp import ClientHttpProxyError
from aiohttp.abc import ResolveResult

from meho_backplane.targets.ssrf_guard import (
    TARGET_NETWORKS_COMMAND,
    TARGET_SSRF_ALLOWLIST_ENV,
    TargetDestinationBlockedError,
    _dialed_host,
    _effective_port,
    is_allowlisted,
    screen_and_resolve,
)

if TYPE_CHECKING:
    from aiohttp import ClientRequest, ClientTimeout, TCPConnector
    from aiohttp.tracing import Trace

__all__ = [
    "DialHostUnresolvedError",
    "connect_checked",
    "screen_connector_dials",
    "screen_dial_addresses",
    "screen_dial_addresses_async",
]

_NUMERIC_FLAGS = socket.AI_NUMERICHOST | socket.AI_NUMERICSERV

#: A proxy answers one of these to a tunnel request it could not open.
_PROXY_COULD_NOT_CONNECT = frozenset({502, 503, 504})


class DialHostUnresolvedError(TargetDestinationBlockedError):
    """The host name did not resolve when the connector was about to connect."""


def _unresolved(host: str) -> list[str] | None:
    """Refuse a host name that did not resolve at connect time.

    A separate function so the test suite can keep its synthetic host names
    (``*.invalid``) dialable by name, the same way it stubs the DNS lookup.
    """
    raise DialHostUnresolvedError(
        "target host name does not resolve, so MEHO cannot check its address; "
        "refusing to connect (fix the DNS record or use an IP address; for a "
        "Kubernetes target behind a proxy, list the exact host name in "
        f"{TARGET_SSRF_ALLOWLIST_ENV}; on a Linux server install, "
        f"{TARGET_NETWORKS_COMMAND} takes no host names, so use an IP address there)"
    )


def screen_dial_addresses(
    host: str,
    port: int | None = None,
    *,
    use_embedded_port: bool = True,
    name_for_proxy: bool = False,
) -> list[str] | None:
    """Check *host* at connect time and return the addresses to dial.

    Returns the checked IP addresses, in resolver order, also for a host
    name listed verbatim on the allowlist. Raises
    ``TargetDestinationBlockedError`` when the host is, or resolves to, a
    blocked address (for a listed name: an address in a protected range),
    and :class:`DialHostUnresolvedError` when the name does not resolve
    (or the host is empty), listed or not: the caller never gets a name
    whose answer nobody checked.

    *name_for_proxy* is for a destination that the caller hands to a proxy,
    which looks the name up in its own network. Then a name listed verbatim
    on the allowlist that does not resolve here returns ``None``, and the
    caller hands the proxy that name unchanged.

    *port* is the port the caller will dial, when it knows it; an allowlist
    entry written with a port matches only that port. A port embedded in
    *host* wins, unless *use_embedded_port* is false: then *port* is the
    port that is checked (a driver that dials only the checked address).
    """
    addresses = screen_and_resolve(host, port, use_embedded_port=use_embedded_port)
    if addresses:
        return addresses
    candidate = host.strip()
    if (
        name_for_proxy
        and candidate
        and is_allowlisted(
            _dialed_host(candidate),
            _effective_port(candidate, port, use_embedded_port=use_embedded_port),
        )
    ):
        return None
    return _unresolved(host)


async def screen_dial_addresses_async(
    host: str,
    port: int | None = None,
    *,
    use_embedded_port: bool = True,
    name_for_proxy: bool = False,
) -> list[str] | None:
    """Run :func:`screen_dial_addresses` in a worker thread.

    The DNS lookup blocks, so it must not run on the event loop.
    """
    return await asyncio.to_thread(
        screen_dial_addresses,
        host,
        port,
        use_embedded_port=use_embedded_port,
        name_for_proxy=name_for_proxy,
    )


async def connect_checked[T](
    host: str,
    connect: Callable[[str], Awaitable[T]],
    *,
    port: int | None = None,
    retry_on: tuple[type[BaseException], ...] = (OSError,),
) -> T:
    """Check *host*, then call *connect* with one checked address at a time.

    For drivers that take one host and resolve it themselves (asyncssh,
    asyncpg, pytds, pymongo). *connect* gets an IP literal, so the driver
    connects to the checked address and never looks the name up again.

    The name is resolved once. When *connect* fails with one of *retry_on*
    (by default ``OSError``: refused, unreachable, timed out), the next
    checked address from that same answer is tried. When every address
    fails, the last error is raised. Any other error is raised at once. A
    host name listed verbatim on the allowlist gets its checked addresses
    the same way. A name that does not resolve is refused, listed or not,
    and *connect* is never called.

    *port* is the port the driver dials. It is the port that is checked: a
    port embedded in *host* is ignored, because the driver gets only the
    address and dials *port*. (The test suite lets a name that does not
    resolve through by name; such a name reaches *connect* without a port
    written in it.)
    """
    addresses = await screen_dial_addresses_async(host, port, use_embedded_port=False)
    if addresses is None:
        candidate = host.strip()
        if _effective_port(candidate, None) is not None:
            return await connect(_dialed_host(candidate))
        return await connect(host)
    last_exc: BaseException | None = None
    for address in addresses:
        try:
            return await connect(address)
        except retry_on as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _family_of(address: str) -> socket.AddressFamily:
    if ipaddress.ip_address(address).version == 6:
        return socket.AF_INET6
    return socket.AF_INET


def _resolve_results(
    host: str, port: int, addresses: Sequence[str], family: socket.AddressFamily
) -> list[ResolveResult]:
    results = [
        ResolveResult(
            hostname=host,
            host=address,
            port=port,
            family=_family_of(address),
            proto=0,
            flags=_NUMERIC_FLAGS,
        )
        for address in addresses
        if family == socket.AF_UNSPEC or _family_of(address) == family
    ]
    if not results:
        raise OSError(f"target host has no checked address in address family {family!r}")
    return results


def screen_connector_dials(connector: TCPConnector) -> None:
    """Make an aiohttp connector check every host before it dials it.

    For clients that build their own :class:`aiohttp.TCPConnector` (the
    Kubernetes client). aiohttp resolves a host right before it opens a
    new connection, through the connector's ``_resolve_host`` method: the
    request host, the host of a redirect it follows, and a proxy host all
    pass through it. aiohttp answers an IP literal there without asking
    its resolver, and may answer a name from its DNS cache. So this hooks
    that method instead of the resolver: every new connection is checked,
    to a literal or to a name, and a name gets only the checked addresses
    of one fresh lookup, also a name listed verbatim on the allowlist. A
    name that does not resolve is refused. A connection that is already
    open is reused as it is.

    Through a proxy, aiohttp resolves only the proxy and hands the
    destination to the proxy by name. So the connector's
    ``_create_proxy_connection`` method is hooked as well. A request
    through a proxy must use TLS: a plain HTTP request is refused before
    the proxy is dialed. For a TLS request the destination is checked
    before the proxy is dialed, and the tunnel request (``CONNECT``)
    names a checked address instead of the name. The ``Host`` header and
    the TLS name check keep the destination's name. Only a name listed
    verbatim on the allowlist that does not resolve here goes to the proxy
    by name: the proxy looks it up in its own network. The next checked
    address is asked for when the proxy answers that it could not
    connect. This holds for the first request and for every redirect the
    client follows through the proxy, because each new destination opens
    a new connection.

    aiohttp has no public seam for either hook. It is the same kind of
    private seam :mod:`.pinned_transport` uses for httpcore's network
    backend.
    """
    original_resolve = connector._resolve_host
    original_proxy_connect = connector._create_proxy_connection
    family: socket.AddressFamily = connector._family

    async def _resolve_host(
        host: str, port: int, traces: Sequence[Trace] | None = None
    ) -> list[ResolveResult]:
        addresses = await screen_dial_addresses_async(host)
        if addresses is None:
            return await original_resolve(host, port, traces)
        return _resolve_results(host, port, addresses, family)

    async def _create_proxy_connection(
        req: ClientRequest, traces: list[Trace], timeout: ClientTimeout
    ) -> tuple[asyncio.BaseTransport, Any]:
        if not req.is_ssl():
            raise TargetDestinationBlockedError(
                "a Kubernetes target behind a proxy must use TLS; MEHO sends "
                "only TLS requests through a proxy, so the API server address "
                "must start with https://"
            )
        host = req.url.raw_host
        assert host is not None
        addresses = await screen_dial_addresses_async(host, name_for_proxy=True)
        if addresses is None:
            return await original_proxy_connect(req, traces, timeout)
        # The TLS name check keeps the name; the tunnel request gets the address.
        req.server_hostname = req.server_hostname or host.rstrip(".")
        last_exc: ClientHttpProxyError | None = None
        for address in addresses:
            req.url = req.url.with_host(address)
            try:
                return await original_proxy_connect(req, traces, timeout)
            except ClientHttpProxyError as exc:
                if exc.status not in _PROXY_COULD_NOT_CONNECT:
                    raise
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    connector._resolve_host = _resolve_host  # type: ignore[method-assign]
    connector._create_proxy_connection = _create_proxy_connection  # type: ignore[method-assign]
