# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a failed probe stores and shows, for every connector kind and case.

Each test runs step 2 of the "Test connection" card
(``connection_check._check_product``), which runs the real probe path
(``probe_and_store_fingerprint`` and the real connector class) and the real
address rule. Only the name lookup is faked, plus the credential read. The
fake systems run on the loopback range, and only that range is allowed.

The cases:

* ``a`` -- the address rule refuses the address (``address_refused``);
* ``b`` -- the name has no address (``name_unresolved``);
* ``c`` -- nothing listens on the port (``connect_failed``);
* ``d`` -- the system refuses the login (``auth_failed``);
* ``e`` -- the certificate of the system is not trusted (``tls_failed``),
  for the kinds that use TLS.

MSSQL and MongoDB have no fake server: for ``d`` the driver's own login
error is raised in place of the connect. Each test also checks that the
stored result holds no URL and no text of the system.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import re
import socket
import ssl
import struct
import tempfile
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import asyncssh
import pytds
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pymongo.errors import OperationFailure

from meho_backplane.api.v1 import targets as targets_api
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared import dial_guard
from meho_backplane.connectors.harbor.connector import HarborConnector
from meho_backplane.connectors.mongodb import session as mongo_session
from meho_backplane.connectors.mssql import session as mssql_session
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.ui.routes.connectors import connection_check

_TENANT = UUID("00000000-0000-0000-0000-00000000aaaa")
_REAL_UNRESOLVED = dial_guard._unresolved
_LOOPBACK = ipaddress.ip_address("127.0.0.1")
_REFUSED_HOST = "refused.test"
_ADDRESSES = {
    _REFUSED_HOST: [ipaddress.ip_address("10.20.30.40")],
    "nodns.test": [],
    "down.test": [_LOOPBACK],
    "up.test": [_LOOPBACK],
}
_CASES = {
    "a": ("refused.test", "address_refused"),
    "b": ("nodns.test", "name_unresolved"),
    "c": ("down.test", "connect_failed"),
    "d": ("up.test", "auth_failed"),
    "e": ("up.test", "tls_failed"),
}
#: Words of the systems' own error texts and of the dialed URL: never stored.
_SYSTEM_TEXT = re.compile(
    r"://|127\.0\.0\.1|10\.20\.30\.40|unauthorized|permission denied|"
    r"password authentication|login failed|authentication failed|certificate verify",
    re.IGNORECASE,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _self_signed(folder: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "up.test")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("up.test")]), False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _RefusingSystems:
    """Fake systems on 127.0.0.1 that refuse every login, on their own event loop."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.http = _free_port()
        self.https = _free_port()
        self.ssh = _free_port()
        self.pg = _free_port()
        self._folder = tempfile.TemporaryDirectory(prefix="probe-reason-")
        self.ssh_key = asyncssh.generate_private_key("ssh-ed25519")
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._start(), self.loop).result(30)

    async def _start(self) -> None:
        async def deny(_request: web.Request) -> web.Response:
            return web.json_response({"message": "unauthorized"}, status=401)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", deny)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", self.http).start()
        cert, key = _self_signed(Path(self._folder.name))
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert, key)
        await web.TCPSite(self._runner, "127.0.0.1", self.https, ssl_context=context).start()

        class _DenyEveryPassword(asyncssh.SSHServer):
            def begin_auth(self, username: str) -> bool:
                return True

            def password_auth_supported(self) -> bool:
                return True

            def validate_password(self, username: str, password: str) -> bool:
                return False

        self._ssh = await asyncssh.create_server(
            _DenyEveryPassword, "127.0.0.1", self.ssh, server_host_keys=[self.ssh_key]
        )
        self._pg = await asyncio.start_server(self._postgres, "127.0.0.1", self.pg)

    @staticmethod
    async def _postgres(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer every startup with "password authentication failed" (code 28P01)."""
        try:
            while True:
                (length,) = struct.unpack("!I", await reader.readexactly(4))
                body = await reader.readexactly(length - 4)
                if struct.unpack("!I", body[:4])[0] in (80877103, 80877104):
                    writer.write(b"N")  # no TLS, no GSS encryption
                    await writer.drain()
                    continue
                fields = b"SFATAL\0VFATAL\0C28P01\0Mpassword authentication failed\0\0"
                writer.write(b"E" + struct.pack("!I", len(fields) + 4) + fields)
                await writer.drain()
                return
        except asyncio.IncompleteReadError:
            return
        finally:
            writer.close()

    async def _stop(self) -> None:
        self._ssh.close()
        self._pg.close()
        await self._runner.cleanup()

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._stop(), self.loop).result(30)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(10)
        self._folder.cleanup()

    def known_hosts(self, port: int) -> str:
        key = self.ssh_key.export_public_key().decode().strip()
        return f"[127.0.0.1]:{port} {key}\n[up.test]:{port} {key}"


@pytest.fixture(scope="module")
def systems() -> Iterator[_RefusingSystems]:
    fakes = _RefusingSystems()
    yield fakes
    fakes.close()


class _Session:
    async def flush(self) -> None:
        return None


def _operator() -> Operator:
    return Operator(
        sub="probe-reason-test",
        raw_jwt="a.b.c",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


def _kubeconfig() -> str:
    return json.dumps(
        {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [{"name": "c", "cluster": {"server": "https://x:1"}}],
            "users": [{"name": "u", "user": {"token": "made-up-token"}}],
            "contexts": [{"name": "x", "context": {"cluster": "c", "user": "u"}}],
            "current-context": "x",
        }
    )


#: kind -> (product, port of the fake system, target extras, TLS cases, class names for a/b/d/e)
_KINDS: dict[str, dict[str, Any]] = {
    "http": {
        "product": "harbor",
        "port": "http",
        "extras": {"scheme": "http"},
        "classes": {
            "a": "SsrfBlockedError",
            "b": "SsrfBlockedError",
            "d": "HTTPStatusError",
            "e": "ConnectError",
        },
    },
    "ssh": {
        "product": "linux",
        "port": "ssh",
        "classes": {
            "a": "TargetDestinationBlockedError",
            "b": "DialHostUnresolvedError",
            "d": "PermissionDenied",
        },
    },
    "postgres": {
        "product": "postgres",
        "port": "pg",
        "classes": {
            "a": "TargetDestinationBlockedError",
            "b": "DialHostUnresolvedError",
            "d": "InvalidPasswordError",
        },
    },
    "mssql": {
        "product": "mssql",
        "port": "faked",
        "classes": {
            "a": "TargetDestinationBlockedError",
            "b": "DialHostUnresolvedError",
            "d": "LoginError",
        },
    },
    "mongodb": {
        "product": "mongodb",
        "port": "faked",
        "classes": {
            "a": "TargetDestinationBlockedError",
            "b": "DialHostUnresolvedError",
            "d": "OperationFailure",
        },
    },
    "kubernetes": {
        "product": "k8s",
        "port": "https",
        "classes": {
            "a": "TargetDestinationBlockedError",
            "b": "DialHostUnresolvedError",
            "d": "ApiException",
            "e": "ClientConnectorCertificateError",
        },
    },
}

#: The card text for each reason (a refusal shows the rule's own text).
_CARD_TEXT = {
    "connect_failed": "MEHO could not reach the system at this address.",
    "auth_failed": "The system refused the login.",
    "tls_failed": "MEHO could not trust the certificate of the system.",
}


def _params() -> list[Any]:
    params = []
    for kind, spec in _KINDS.items():
        for case in _CASES:
            if case == "e" and "e" not in spec["classes"]:
                continue
            params.append(pytest.param(kind, case, id=f"{kind}-{case}"))
    return params


def _fake_logins(monkeypatch: pytest.MonkeyPatch, systems: _RefusingSystems, port: int) -> None:
    """A fixed, wrong login for every kind; MSSQL and MongoDB refuse it themselves."""

    async def _basic(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"username": "u", "password": "p", "sql_username": "u", "sql_password": "p"}

    async def _secret(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {
            "username": "u",
            "password": "p",
            "known_hosts": systems.known_hosts(port),
            "kubeconfig": _kubeconfig(),
        }

    async def _harbor_auth(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"Authorization": "Basic dTpw"}

    for module in ("postgres.session", "mssql.session", "mongodb.session"):
        monkeypatch.setattr(f"meho_backplane.connectors.{module}.load_basic_credentials", _basic)
    monkeypatch.setattr("meho_backplane.connectors.adapters.ssh.load_vault_secret_data", _secret)
    monkeypatch.setattr(
        "meho_backplane.connectors.kubernetes.kubeconfig.load_vault_secret_data", _secret
    )
    monkeypatch.setattr(HarborConnector, "auth_headers", _harbor_auth)


def _fake_driver_logins(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """MSSQL and MongoDB: the driver's own answer to a wrong login, for case ``d``."""
    real_connect = mssql_session._blocking_connect
    real_ping = mongo_session._ping

    def _mssql(**kwargs: Any) -> Any:
        if case == "d":
            raise pytds.LoginError("Login failed for user 'u'.")
        return real_connect(**kwargs)

    async def _mongo_ping(client: Any) -> None:
        if case == "d":
            raise OperationFailure("Authentication failed.", code=18)
        await real_ping(client)

    monkeypatch.setattr(mssql_session, "_blocking_connect", _mssql)
    # A closed port: pytds waits out its login timeout; keep the test short.
    monkeypatch.setattr(mssql_session, "DEFAULT_LOGIN_TIMEOUT_S", 2)
    monkeypatch.setattr(mongo_session, "_ping", _mongo_ping)


@pytest.mark.parametrize(("kind", "case"), _params())
def test_a_failed_probe_stores_and_shows_its_reason(
    monkeypatch: pytest.MonkeyPatch, systems: _RefusingSystems, kind: str, case: str
) -> None:
    spec = _KINDS[kind]
    host, reason = _CASES[case]
    # The real address rule: only the loopback range of the fake systems is allowed.
    monkeypatch.setenv("MEHO_TARGET_SSRF_ALLOWLIST", "127.0.0.0/8")
    monkeypatch.setattr(
        "meho_backplane.targets.ssrf_guard._resolve_addrs", lambda h: list(_ADDRESSES.get(h, []))
    )
    monkeypatch.setattr(dial_guard, "_unresolved", _REAL_UNRESOLVED)
    ports = {"http": systems.http, "https": systems.https, "ssh": systems.ssh, "pg": systems.pg}
    port = _free_port() if case == "c" else ports.get(spec["port"], 4999)
    extras = dict(spec.get("extras", {}))
    if case == "e":
        extras["scheme"] = "https"
        port = systems.https
    _fake_logins(monkeypatch, systems, port)
    _fake_driver_logins(monkeypatch, case)
    monkeypatch.setattr(
        "meho_backplane.connectors.vault.connector.get_settings",
        lambda: SimpleNamespace(
            vault_addr="http://127.0.0.1:1", vault_namespace=None, vault_timeout_seconds=3
        ),
    )
    target = TargetORM(
        id=uuid.uuid4(),
        tenant_id=_TENANT,
        name=f"t-{kind}-{case}",
        aliases=[],
        product=spec["product"],
        version=None,
        host=host,
        port=port,
        secret_ref="tenants/x/t",
        auth_model="shared_service_account",
        vpn_required=False,
        # Case d of Kubernetes reaches the login: its self-signed certificate is not checked.
        verify_tls=not (kind == "kubernetes" and case == "d"),
        extras=extras,
    )

    async def _run() -> Any:
        return await connection_check._check_product(_Session(), _operator(), target)

    step = asyncio.run(asyncio.wait_for(_run(), 60))

    stored = target.fingerprint
    assert stored is not None, "the probe stores a result, it does not raise"
    assert stored["reachable"] is False
    assert stored["reason"] == reason
    error = stored["extras"]["error"]
    expected_class = spec["classes"].get(case, r"\w+")
    assert re.fullmatch(rf"{expected_class}: {reason}", error), error
    # No URL, no address and no text of the system in the stored result.
    assert not _SYSTEM_TEXT.search(json.dumps(stored)), stored
    assert step.state == "failed"
    if reason in ("address_refused", "name_unresolved"):
        assert stored["refusal"]
        assert (
            step.text == f"MEHO did not call the address. {stored['refusal']} Nothing was probed."
        )
        word = "does not resolve" if reason == "name_unresolved" else "not a public address"
        assert word in stored["refusal"]
    else:
        assert stored["refusal"] is None
        assert step.text == _CARD_TEXT[reason]


def test_the_probe_route_and_the_operation_share_the_reason(
    monkeypatch: pytest.MonkeyPatch, systems: _RefusingSystems
) -> None:
    """``targets.probe`` reads the same stored result as the card (case ``b`` of SSH)."""
    del systems
    monkeypatch.setenv("MEHO_TARGET_SSRF_ALLOWLIST", "127.0.0.0/8")
    monkeypatch.setattr("meho_backplane.targets.ssrf_guard._resolve_addrs", lambda h: [])
    monkeypatch.setattr(dial_guard, "_unresolved", _REAL_UNRESOLVED)
    target = TargetORM(
        id=uuid.uuid4(),
        tenant_id=_TENANT,
        name="t-op",
        aliases=[],
        product="postgres",
        version=None,
        host="nodns.test",
        port=5432,
        secret_ref=None,
        auth_model="shared_service_account",
        vpn_required=False,
        verify_tls=True,
        extras={},
    )
    fp = asyncio.run(
        targets_api.probe_and_store_fingerprint(_Session(), target, operator=_operator())  # type: ignore[arg-type]
    )
    assert fp.reason == "name_unresolved"
    assert fp.model_dump(mode="json")["reason"] == target.fingerprint["reason"]
