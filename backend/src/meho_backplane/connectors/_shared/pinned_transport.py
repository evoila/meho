# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Address-pinning httpx transports that close the SSRF check/use gap.

A destination guard that resolves a hostname, screens the answer, and
then hands the *hostname* to httpx leaves a check/use gap: httpx
re-resolves the name at connect time, so a resolver that changes its
answer between the screen and the connect (DNS rebinding, or a
split-horizon flip) can steer the socket at a blocked address the guard
never saw (F13).

This module removes the gap by moving the decision to the socket
boundary. A pinning transport wraps httpcore's connection pool with a
network backend whose ``connect_tcp`` resolves-and-screens the host in
one step and then dials **only** a validated address literal from that
same resolution. Because the address the socket reaches is the address
that was screened, there is no second, unscreened resolution to exploit.

What is deliberately *not* touched:

* **TLS SNI / certificate verification.** httpcore derives the TLS
  ``server_hostname`` from the request origin (or the ``sni_hostname``
  request extension), never from the value ``connect_tcp`` was handed,
  so rewriting the TCP target to an IP literal leaves the handshake
  offering the original hostname as SNI and verifying the presented
  cert's CN/SAN against it. Chain, hostname, and any per-target CA pin
  keep biting.
* **The ``Host:`` header**, which httpx builds from the request URL.
* **Connection reuse.** ``connect_tcp`` runs only when the pool opens a
  *new* connection; a warm pooled connection (already pinned to a
  screened address) is reused untouched, and the next new connection
  re-screens.

The screening itself is supplied by the caller as a
:data:`PinnedResolver`: the target-dispatch path passes the target SSRF
guard (:mod:`meho_backplane.targets.ssrf_guard`), the connector
spec-ingest path passes its own stricter fetch guard. Each resolver
owns its own policy (allowlist, fail-open vs fail-closed, error type);
this module only enforces *connect to what you screened*.

**Explicit proxy note.** An httpx client handed an explicit
``transport=`` sends every request through that one transport and does
**not** apply the ambient ``HTTP(S)_PROXY`` mounts it would otherwise
derive from the environment. That is the correct posture here: routing a
vendor dial through an ambient proxy would place the destination
decision on the far side of the proxy, defeating address pinning. MEHO
configures no such proxy; egress restriction, where wanted, is an
independent network boundary (the guard does not replace it).
"""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import Callable, Iterable, Sequence

import httpcore
import httpx

__all__ = [
    "PinnedResolver",
    "PortPinnedResolver",
    "build_pinned_async_transport",
    "build_pinned_sync_transport",
    "build_port_pinned_async_transport",
    "pin_async_transport_ports",
]

#: A destination screen for the pinning backend. Given the host httpcore
#: is about to dial, it returns the IP-literal address set the connection
#: may use — screening already applied, so it **raises** the caller's own
#: destination-blocked error when the host is (or resolves to) a
#: forbidden address — or ``None`` to dial the host unchanged
#: (passthrough: a name that did not resolve, which the policy fails open
#: on, for example an allowlisted host name, and lets the stock resolver
#: handle). An empty sequence is treated as passthrough.
PinnedResolver = Callable[[str], Sequence[str] | None]

#: A :data:`PinnedResolver` that also gets the port the socket dials, for a
#: policy whose verdict depends on the port (a ``host:port`` allowlist entry).
PortPinnedResolver = Callable[[str, int], Sequence[str] | None]


class _PinnedAsyncBackend(httpcore.AsyncNetworkBackend):
    """Async network backend that dials only resolver-validated addresses.

    Wraps the pool's original backend (so trio/asyncio detection and
    every non-TCP concern are preserved) and overrides ``connect_tcp`` to
    screen the host and pin the connection. The screen is a blocking
    ``getaddrinfo`` call, so it runs in a worker thread — the dispatch
    hot path must not stall the event loop for a DNS round-trip (the same
    reason :func:`assert_public_destination_async` offloads).
    """

    def __init__(self, resolver: PinnedResolver, inner: httpcore.AsyncNetworkBackend) -> None:
        self._resolver = resolver
        self._inner = inner

    def _screen(self, host: str, port: int) -> Sequence[str] | None:
        del port
        return self._resolver(host)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await asyncio.to_thread(self._screen, host, port)
        if not addresses:
            # Passthrough: a name the policy fails open on (one that did not
            # resolve) — dial by name via the stock backend.
            return await self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        last_exc: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        # Every screened address failed to connect (IPv6-then-IPv4
        # fallback exhausted); surface the last transport error.
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        # A UDS path names a local file, not a network destination — no
        # host to screen; delegate unchanged.
        return await self._inner.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _port_required(host: str) -> Sequence[str] | None:
    """The base resolver of :class:`_PortPinnedAsyncBackend`; never used.

    That backend always checks with the port. If this is ever called, it
    refuses instead of letting the host through unchecked.
    """
    raise RuntimeError("the port-pinned transport must check the host with its port")


class _OtherHostTlsStream(httpcore.AsyncNetworkStream):
    """A stream to a host that is not the target's own host.

    Its TLS handshake checks the certificate against the host it dials,
    never against the target's ``tls_server_name``. With *ssl_context*, the
    handshake uses the context it returns, not the context of the pool,
    which holds the TLS setting of the target.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkStream,
        host: str,
        ssl_context: Callable[[], ssl.SSLContext] | None,
    ) -> None:
        self._inner = inner
        self._host = host
        self._ssl_context = ssl_context

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._inner.read(max_bytes, timeout=timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._inner.write(buffer, timeout=timeout)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del server_hostname
        if self._ssl_context is not None:
            try:
                ssl_context = self._ssl_context()
            except BaseException:
                await self._inner.aclose()
                raise
        return await self._inner.start_tls(ssl_context, server_hostname=self._host, timeout=timeout)

    def get_extra_info(self, info: str) -> object:
        return self._inner.get_extra_info(info)


class _PortPinnedAsyncBackend(_PinnedAsyncBackend):
    """:class:`_PinnedAsyncBackend` whose resolver also gets the dialed port.

    With *own_origin*, a connection to any other host and port than
    *own_origin* checks the certificate against the host it dials. With
    *system_trust_for_other_hosts*, its handshake uses the system trust
    store. The store is loaded at the first such handshake, once for the
    backend. When it cannot be loaded, only that handshake fails, as a
    connect error.
    """

    def __init__(
        self,
        resolver: PortPinnedResolver,
        inner: httpcore.AsyncNetworkBackend,
        *,
        own_origin: tuple[str, int] | None = None,
        system_trust_for_other_hosts: bool = False,
    ) -> None:
        super().__init__(_port_required, inner)
        self._port_resolver = resolver
        self._own_origin = own_origin
        self._system_trust_for_other_hosts = system_trust_for_other_hosts
        self._other_host_tls: ssl.SSLContext | None = None

    def _other_host_context(self) -> ssl.SSLContext:
        if self._other_host_tls is None:
            try:
                self._other_host_tls = _system_trust_context()
            except OSError as exc:
                raise httpcore.ConnectError(
                    f"cannot load the trust store for other hosts: {exc}"
                ) from exc
        return self._other_host_tls

    def _screen(self, host: str, port: int) -> Sequence[str] | None:
        return self._port_resolver(host, port)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await super().connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        if self._own_origin is None or (host.lower(), port) == self._own_origin:
            return stream
        context = self._other_host_context if self._system_trust_for_other_hosts else None
        return _OtherHostTlsStream(stream, host, context)


class _PinnedSyncBackend(httpcore.NetworkBackend):
    """Synchronous counterpart of :class:`_PinnedAsyncBackend`.

    Used by the connector spec-ingest fetch, which runs on a stock
    synchronous :class:`httpx.Client`. The screen runs inline — there is
    no event loop to protect on this path.
    """

    def __init__(self, resolver: PinnedResolver, inner: httpcore.NetworkBackend) -> None:
        self._resolver = resolver
        self._inner = inner

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        addresses = self._resolver(host)
        if not addresses:
            return self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        last_exc: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in addresses:
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        return self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def build_pinned_async_transport(
    resolver: PinnedResolver,
    *,
    verify: ssl.SSLContext | str | bool = True,
) -> httpx.AsyncHTTPTransport:
    """Return an :class:`httpx.AsyncHTTPTransport` that pins via *resolver*.

    ``verify`` is forwarded to the transport's TLS context exactly as
    :class:`httpx.AsyncClient` would forward it (a ``bool``, a CA-bundle
    path, or a pre-built :class:`ssl.SSLContext` — the CA-pin / insecure
    contexts the HTTP adapter builds), so certificate-trust behaviour is
    unchanged; only the TCP target is pinned. The transport's own
    connection pool is preserved (limits, retries, keepalive) — its
    network backend is the sole thing swapped.
    """
    transport = httpx.AsyncHTTPTransport(verify=verify)
    pool = transport._pool
    pool._network_backend = _PinnedAsyncBackend(resolver, pool._network_backend)
    return transport


def _system_trust_context() -> ssl.SSLContext:
    """A TLS context with the normal certificate check of the system trust store.

    The same context a client with ``verify=True`` gets: it also reads
    ``SSL_CERT_FILE`` and ``SSL_CERT_DIR``. Only HTTP/1.1 is offered, as on
    the transports of this module.
    """
    ctx = httpx.create_ssl_context(verify=True, trust_env=True)
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


def build_port_pinned_async_transport(
    resolver: PortPinnedResolver,
    *,
    verify: ssl.SSLContext | str | bool = True,
    own_origin: tuple[str, int] | None = None,
) -> httpx.AsyncHTTPTransport:
    """Like :func:`build_pinned_async_transport`, for a resolver that gets the port.

    The resolver gets the port the socket really dials, so a check that
    depends on the port uses the same port as the connection.

    *own_origin* is the ``(host, port)`` that *verify* is for, with the host
    in lower case as httpx dials it. When it is set, a connection to any
    other host, or to the same host on another port, gets the normal
    certificate check of the system trust store, whatever *verify* says,
    against the host it dials. The trust store is loaded at the first TLS
    handshake with such a host, not when the transport is built.
    """
    transport = httpx.AsyncHTTPTransport(verify=verify)
    pool = transport._pool
    pool._network_backend = _PortPinnedAsyncBackend(
        resolver,
        pool._network_backend,
        own_origin=own_origin,
        system_trust_for_other_hosts=own_origin is not None and verify is not True,
    )
    return transport


def pin_async_transport_ports(
    transport: httpx.AsyncHTTPTransport, resolver: PortPinnedResolver
) -> None:
    """Make *transport* (or an instance of a subclass) dial only what *resolver* returns."""
    pool = transport._pool
    pool._network_backend = _PortPinnedAsyncBackend(resolver, pool._network_backend)


def build_pinned_sync_transport(
    resolver: PinnedResolver,
    *,
    verify: ssl.SSLContext | str | bool = True,
) -> httpx.HTTPTransport:
    """Return an :class:`httpx.HTTPTransport` that pins via *resolver*.

    Synchronous counterpart of :func:`build_pinned_async_transport`, for
    the spec-ingest fetch's :class:`httpx.Client`.
    """
    transport = httpx.HTTPTransport(verify=verify)
    pool = transport._pool
    pool._network_backend = _PinnedSyncBackend(resolver, pool._network_backend)
    return transport
