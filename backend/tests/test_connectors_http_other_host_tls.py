# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The target's TLS setting holds only for the target's own host and port.

A request on the pooled client of :class:`HttpConnector` to any other host,
or to the target's host on another port, gets the normal certificate check
of the default trust store, whatever the target's ``verify_tls`` or CA pin
says. These tests run real TLS handshakes against local servers.

* ``SSL_CERT_FILE`` holds the made-up CA "trusted": the default trust store
  of the test.
* The made-up CA "unknown" is in no trust store; a target can pin it.
* All host names are made up and dial ``127.0.0.1``.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import ssl
import types
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpcore
import httpx
import meho_connector_kit as kit
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from tenacity import wait_none

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.pinned_transport import _PortPinnedAsyncBackend
from meho_backplane.connectors.adapters import http as http_adapter
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.profile import (
    AuthSpec,
    ExecutionProfile,
    FingerprintSpec,
    PaginationSpec,
)
from meho_backplane.connectors.profiled import ProfiledRestConnector

_TARGET_HOST = "target.example.test"
_LOGIN_HOST = "login.example.test"
_SERVER_NAME = "name.example.test"


@dataclass
class _Ca:
    key: ec.EllipticCurvePrivateKey
    cert: x509.Certificate

    @property
    def pem(self) -> str:
        return self.cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _make_ca(name: str) -> _Ca:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = _dt.datetime.now(_dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=1))
        .not_valid_after(now + _dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return _Ca(key, cert)


def _server_context(ca: _Ca, hostname: str, tmp_path: Path) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    now = _dt.datetime.now(_dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
        .issuer_name(ca.cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=1))
        .not_valid_after(now + _dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca.key, hashes.SHA256())
    )
    chain = tmp_path / f"{hostname}-{x509.random_serial_number()}.pem"
    chain.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(chain)
    return ctx


@dataclass
class _Server:
    """A local TLS server that answers ``{}`` and keeps every body it got."""

    port: int
    bodies: list[bytes] = field(default_factory=list)


async def _read_request(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    return await reader.readexactly(length) if length else b""


async def _start_server(
    ctx: ssl.SSLContext, servers: list[asyncio.Server], port: int = 0
) -> _Server:
    record = _Server(port=0)

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            record.bodies.append(await _read_request(reader))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n\r\n{}"
            )
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", port, ssl=ctx)
    servers.append(server)
    record.port = server.sockets[0].getsockname()[1]
    return record


@pytest.fixture
def trusted_ca(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Ca:
    """The made-up CA of the default trust store (``SSL_CERT_FILE``)."""
    ca = _make_ca("meho-test-trusted-ca")
    bundle = tmp_path / "trusted-ca.pem"
    bundle.write_text(ca.pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    return ca


@pytest.fixture
def unknown_ca() -> _Ca:
    """A made-up CA that no trust store holds."""
    return _make_ca("meho-test-unknown-ca")


@pytest.fixture(autouse=True)
def _made_up_hosts_dial_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The made-up host names dial ``127.0.0.1``; the address checks pass them."""

    def _resolve(host: str, port: int | None = None) -> Sequence[str]:
        del port
        assert host in (_TARGET_HOST, _LOGIN_HOST), host
        return ["127.0.0.1"]

    async def _public(host: str, port: int | None = None) -> None:
        del host, port

    monkeypatch.setattr(http_adapter, "_pin_target_addresses", _resolve)
    monkeypatch.setattr(http_adapter, "assert_public_destination_async", _public)
    monkeypatch.setattr(HttpConnector._request_json.retry, "wait", wait_none())  # type: ignore[attr-defined]


@pytest.fixture
async def servers() -> AsyncIterator[list[asyncio.Server]]:
    started: list[asyncio.Server] = []
    yield started
    for server in started:
        server.close()
        await server.wait_closed()


class _Connector(kit.HttpConnector):
    product = "other-host-tls-test"
    names_its_logins = True

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        return {"Authorization": "Bearer made-up"}

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:  # type: ignore[override]
        raise NotImplementedError


def _target(
    port: int,
    *,
    verify_tls: bool = True,
    tls_ca_pin: str | None = None,
    tls_server_name: str | None = None,
) -> Any:
    return types.SimpleNamespace(
        name="other-host-tls",
        host=_TARGET_HOST,
        port=port,
        id="44444444-4444-4444-4444-444444444444",
        tenant_id="00000000-0000-0000-0000-000000000000",
        auth_model="impersonation",
        verify_tls=verify_tls,
        tls_ca_pin=tls_ca_pin,
        tls_server_name=tls_server_name,
        extras={},
        secret_ref=None,
    )


def _operator() -> Operator:
    return Operator(
        sub="op-other-host-tls",
        name=None,
        email=None,
        raw_jwt="made-up.jwt",
        tenant_id=UUID(int=0),
        tenant_role=TenantRole.OPERATOR,
    )


_Send = Callable[[HttpConnector, Any, str], Awaitable[object]]


async def _send_login(conn: HttpConnector, target: Any, url: str) -> object:
    resp = await kit.send_login_request(conn, target, "POST", url, json={"secret": "made-up"})
    return resp.raise_for_status()


async def _post_json(conn: HttpConnector, target: Any, url: str) -> object:
    return await conn._post_json(target, url, operator=_operator(), json={"secret": "made-up"})


async def _get_json(conn: HttpConnector, target: Any, url: str) -> object:
    return await conn._get_json(target, url, operator=_operator())


_WAYS = pytest.mark.parametrize(
    "send", [_send_login, _post_json, _get_json], ids=["send_login_request", "post", "get"]
)


async def _run(send: _Send, target: Any, url: str) -> None:
    conn = _Connector()
    try:
        await send(conn, target, url)
    finally:
        await conn.aclose()


@_WAYS
async def test_another_host_whose_certificate_does_not_verify_gets_nothing(
    send: _Send, trusted_ca: _Ca, unknown_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    login = await _start_server(_server_context(unknown_ca, _LOGIN_HOST, tmp_path), servers)
    target = _target(443, verify_tls=False)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        await _run(send, target, f"https://{_LOGIN_HOST}:{login.port}/token")

    assert login.bodies == []


@_WAYS
async def test_another_host_whose_certificate_verifies_gets_the_request(
    send: _Send, trusted_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    login = await _start_server(_server_context(trusted_ca, _LOGIN_HOST, tmp_path), servers)
    target = _target(443, verify_tls=False)

    await _run(send, target, f"https://{_LOGIN_HOST}:{login.port}/token")

    assert len(login.bodies) == 1


@_WAYS
async def test_the_target_host_keeps_verify_tls_false(
    send: _Send, trusted_ca: _Ca, unknown_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    own = await _start_server(_server_context(unknown_ca, _TARGET_HOST, tmp_path), servers)
    target = _target(own.port, verify_tls=False)

    await _run(send, target, "/token")
    await _run(send, target, f"https://{_TARGET_HOST}:{own.port}/token")

    assert len(own.bodies) == 2


async def test_the_target_host_on_another_port_is_another_host(
    trusted_ca: _Ca, unknown_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    own = await _start_server(_server_context(unknown_ca, _TARGET_HOST, tmp_path), servers)
    other_port = await _start_server(_server_context(unknown_ca, _TARGET_HOST, tmp_path), servers)
    target = _target(own.port, verify_tls=False)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        await _run(_send_login, target, f"https://{_TARGET_HOST}:{other_port.port}/token")

    assert other_port.bodies == []


@_WAYS
async def test_the_ca_pin_holds_for_the_target_host_only(
    send: _Send, trusted_ca: _Ca, unknown_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    own = await _start_server(_server_context(unknown_ca, _TARGET_HOST, tmp_path), servers)
    pinned_login = await _start_server(_server_context(unknown_ca, _LOGIN_HOST, tmp_path), servers)
    trusted_login = await _start_server(_server_context(trusted_ca, _LOGIN_HOST, tmp_path), servers)
    target = _target(own.port, tls_ca_pin=unknown_ca.pem)

    await _run(send, target, "/token")
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        await _run(send, target, f"https://{_LOGIN_HOST}:{pinned_login.port}/token")
    await _run(send, target, f"https://{_LOGIN_HOST}:{trusted_login.port}/token")

    assert len(own.bodies) == 1
    assert pinned_login.bodies == []
    assert len(trusted_login.bodies) == 1


async def test_another_host_is_checked_against_its_own_name_not_the_tls_server_name(
    trusted_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    login = await _start_server(_server_context(trusted_ca, _LOGIN_HOST, tmp_path), servers)
    target = _target(443, tls_server_name=_SERVER_NAME)

    await _run(_get_json, target, f"https://{_LOGIN_HOST}:{login.port}/token")

    assert len(login.bodies) == 1


async def test_another_host_with_a_certificate_for_the_tls_server_name_gets_nothing(
    trusted_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    login = await _start_server(_server_context(trusted_ca, _SERVER_NAME, tmp_path), servers)
    target = _target(443, tls_server_name=_SERVER_NAME)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        await _run(_get_json, target, f"https://{_LOGIN_HOST}:{login.port}/token")

    assert login.bodies == []


@_WAYS
async def test_a_trust_store_that_cannot_load_refuses_only_the_other_host(
    send: _Send,
    unknown_ca: _Ca,
    servers: list[asyncio.Server],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing-ca.pem"))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    own = await _start_server(_server_context(unknown_ca, _TARGET_HOST, tmp_path), servers)
    login = await _start_server(_server_context(unknown_ca, _LOGIN_HOST, tmp_path), servers)
    target = _target(own.port, verify_tls=False)
    conn = _Connector()
    try:
        await send(conn, target, "/token")
        with pytest.raises(httpx.ConnectError, match="trust store"):
            await send(conn, target, f"https://{_LOGIN_HOST}:{login.port}/token")
        await send(conn, target, f"https://{_TARGET_HOST}:{own.port}/token")
    finally:
        await conn.aclose()

    assert len(own.bodies) == 2
    assert login.bodies == []


class _RecordingStream(httpcore.AsyncNetworkStream):
    """A network stream that counts its closes and refuses a handshake."""

    def __init__(self) -> None:
        self.closes = 0

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        raise AssertionError("no read is expected")

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        raise AssertionError("no write is expected")

    async def aclose(self) -> None:
        self.closes += 1

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("no handshake is expected")


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.streams: list[_RecordingStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = _RecordingStream()
        self.streams.append(stream)
        return stream

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


async def test_a_trust_store_that_cannot_load_closes_the_connection_to_the_other_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing-ca.pem"))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    inner = _RecordingBackend()
    backend = _PortPinnedAsyncBackend(
        lambda host, port: ["127.0.0.1"],
        inner,
        own_origin=(_TARGET_HOST, 443),
        system_trust_for_other_hosts=True,
    )

    stream = await backend.connect_tcp(_LOGIN_HOST, 8443)
    with pytest.raises(httpcore.ConnectError, match="trust store"):
        await stream.start_tls(ssl.create_default_context(), server_hostname=_LOGIN_HOST)

    assert [s.closes for s in inner.streams] == [1]


async def test_a_profile_login_with_a_full_token_url_on_another_host_gets_nothing(
    trusted_ca: _Ca, unknown_ca: _Ca, servers: list[asyncio.Server], tmp_path: Path
) -> None:
    login = await _start_server(_server_context(unknown_ca, _LOGIN_HOST, tmp_path), servers)
    profile = ExecutionProfile(
        product="other-host-tls-test",
        version="1.0",
        auth=AuthSpec(
            scheme="oauth2_mint",
            secret_fields=("client_id", "client_secret"),
            token_url=f"https://{_LOGIN_HOST}:{login.port}/token",
        ),
        fingerprint=FingerprintSpec(path="/version", version_key="version"),
        probe="delegate",
        pagination=PaginationSpec(strategy="none", items_key="value"),
    )

    async def _loader(_target: object, _operator: Operator) -> dict[str, str]:
        return {"client_id": "made-up", "client_secret": "made-up"}

    target = _target(443, verify_tls=False)
    target.auth_model = "shared_service_account"
    conn = ProfiledRestConnector(profile=profile, credentials_loader=_loader)
    try:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await conn.auth_headers(target, _operator())
    finally:
        await conn.aclose()

    assert login.bodies == []


class _NoDefaultPortConnector(_Connector):
    def _base_url(self, target: Any) -> str:
        return f"ftp://{target.host}"


async def test_a_base_address_without_a_default_port_builds_no_client() -> None:
    conn = _NoDefaultPortConnector()
    target = _target(443, verify_tls=False)
    try:
        with pytest.raises(ValueError, match=r"other-host-tls.*no default port"):
            conn._own_origin(target)
        with pytest.raises(ValueError, match="no default port"):
            await conn._http_client(target)
        assert conn._clients == {}
    finally:
        await conn.aclose()
