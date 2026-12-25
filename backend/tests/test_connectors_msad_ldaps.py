# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``msad.ldaps.certificate.get`` and ``msad.ldaps.certificate.set``.

The certificates are real and made here, in memory. The server is a fake that
answers each script. The tests check that a certificate Windows could not use
stops before anything changes, that the key reaches only standard input, and
that a certificate that is not in use is never shown as in use.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import asyncssh
import pytest
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization.pkcs12 import load_pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from meho_backplane.broadcast.events import classify_op
from meho_backplane.connectors._shared.vault_creds import TargetSecretForbiddenError
from meho_backplane.connectors.base import ConnectorInvalidParamsError
from meho_backplane.connectors.msad import MSAD_OPS, MsadConnector, ops_ldaps
from meho_backplane.connectors.msad.ops_ldaps import (
    GET_OP_ID,
    SET_OP_ID,
    LdapsCertificateError,
    msad_ldaps_certificate_get,
    msad_ldaps_certificate_set,
)
from meho_backplane.operations._errors import result_connector_error
from meho_backplane.operations._preview import _PREVIEW_BUILDERS, PreviewContext
from meho_backplane.settings import get_settings

_LOAD = "meho_backplane.connectors.msad.ops_ldaps.load_param_secret_data"
_HOST = "dc1.ad.example.test"
_REFS = {"certificate_ref": "tenants/a/ldaps#cert", "private_key_ref": "tenants/a/ldaps#key"}
_TARGET = SimpleNamespace(
    name="dc-1", host="dc.test.invalid", port=22, secret_ref="tenants/a/login", tenant_id="a"
)
_OPERATOR: Any = SimpleNamespace(sub="person-1", tenant_id="a")
_NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _rsa() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


_CA_KEY, _LEAF_KEY, _OTHER_KEY = _rsa(), _rsa(), _rsa()


def _name(value: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])


def _certificate(
    subject: str = "example ldaps",
    *,
    issuer: str = "example issuing ca",
    key: Any = _LEAF_KEY,
    names: tuple[str, ...] = (_HOST,),
    usage: Any = ExtendedKeyUsageOID.SERVER_AUTH,
    start: timedelta = timedelta(days=-1),
    end: timedelta = timedelta(days=90),
) -> x509.Certificate:
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW + start)
        .not_valid_after(_NOW + end)
    )
    if names:
        dns = [x509.DNSName(name) for name in names]
        builder = builder.add_extension(x509.SubjectAlternativeName(dns), critical=False)
    if usage is not None:
        builder = builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
    return builder.sign(_CA_KEY, hashes.SHA256())


def _pem(*certificates: x509.Certificate) -> str:
    return "".join(item.public_bytes(serialization.Encoding.PEM).decode() for item in certificates)


def _key_pem(key: Any = _LEAF_KEY, password: bytes | None = None) -> str:
    text: bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption(),
    )
    return text.decode()


_LEAF = _certificate()
_ISSUER = _certificate("example issuing ca", issuer="example root", key=_CA_KEY)
_ROOT = _certificate("example root", issuer="example root", key=_CA_KEY)
_OLD = _certificate("example old")


def _port(certificate: x509.Certificate | None = None, **more: Any) -> dict[str, Any]:
    """What the server says about port 636."""
    raw = (
        certificate
        and base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()
    )
    return {
        "host": _HOST,
        "domain_role": 5,
        "state": "serving" if certificate else "tls_failed",
        "certificate": raw,
        "thumbprint": "OLD" if certificate else None,
        **more,
    }


_DONE = {"installed": "NEW", "renewed": True, "state": "serving", "thumbprint": "NEW"}


@dataclass
class _Server:
    """Answers the read and the install script. An exception is raised."""

    port: Any = field(default_factory=_port)
    install: Any = field(default_factory=lambda: dict(_DONE))
    steps: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    stdin: list[str | None] = field(default_factory=list)

    async def run(self, _target: Any, command: str, **kwargs: Any) -> Any:
        script = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")
        step = "install" if "X509Store" in script else "port"
        self.steps.append(step)
        self.commands += [command, script]
        self.stdin.append(kwargs.get("stdin"))
        answer = getattr(self, step)
        if isinstance(answer, BaseException):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return SimpleNamespace(stdout=text, stderr="", exit_status=0)


async def _set(
    server: _Server,
    cert: Any = None,
    key: Any = None,
    *,
    params: dict[str, Any] | None = None,
    operator: Any = _OPERATOR,
    load: AsyncMock | None = None,
) -> dict[str, Any]:
    connector = MsadConnector()
    data = {
        "cert": _pem(_LEAF) if cert is None else cert,
        "key": _key_pem() if key is None else key,
    }
    load = load or AsyncMock(return_value=data)
    with patch.object(connector, "_run_command", server.run), patch(_LOAD, load):
        return await msad_ldaps_certificate_set(connector, _TARGET, params or _REFS, operator)


async def _get(server: _Server) -> dict[str, Any]:
    connector = MsadConnector()
    with patch.object(connector, "_run_command", server.run):
        return await msad_ldaps_certificate_get(connector, _TARGET, {}, _OPERATOR)


# --- set --------------------------------------------------------------------


async def test_set_installs_and_says_it_is_in_use() -> None:
    server = _Server()
    answer = await _set(server)
    assert server.steps == ["port", "install"]
    assert answer["outcome"] == "in_use"
    assert answer["thumbprint"] == answer["served_thumbprint"] == "NEW"
    assert answer["host"] == _HOST


async def test_the_key_goes_only_on_standard_input_in_a_locked_file() -> None:
    server = _Server()
    answer = await _set(server, _pem(_LEAF, _ISSUER, _ROOT))
    assert server.stdin[0] is None
    pfx_line, password = str(server.stdin[1]).splitlines()
    bundle = load_pkcs12(base64.b64decode(pfx_line), password.encode())
    assert isinstance(bundle.key, rsa.RSAPrivateKey)
    assert bundle.key.private_numbers() == _LEAF_KEY.private_numbers()
    assert bundle.cert is not None
    assert bundle.cert.certificate == _LEAF
    # The issuing certificate goes along. The root does not: MEHO adds no trust.
    assert [item.certificate for item in bundle.additional_certs] == [_ISSUER]
    with pytest.raises(ValueError):
        load_pkcs12(base64.b64decode(pfx_line), None)
    for text in (*server.commands, json.dumps(answer)):
        assert pfx_line not in text
        assert password not in text
        assert "PRIVATE KEY" not in text


async def test_each_install_has_its_own_password() -> None:
    servers = _Server(), _Server()
    for server in servers:
        await _set(server)
    first, second = (str(server.stdin[1]).splitlines()[1] for server in servers)
    assert first != second


@pytest.mark.parametrize(
    "answer",
    [
        {**_DONE, "thumbprint": "OLD"},
        {**_DONE, "thumbprint": None, "state": "tls_failed"},
        {**_DONE, "state": "not_listening"},
        {"installed": "NEW"},
    ],
)
async def test_another_certificate_on_the_port_is_not_in_use(answer: dict[str, Any]) -> None:
    assert (await _set(_Server(install=answer)))["outcome"] == "installed_not_in_use"


async def test_the_same_certificate_again_changes_nothing() -> None:
    server = _Server(port=_port(_LEAF))
    assert (await _set(server))["outcome"] == "already_done"
    assert server.steps == ["port"]


@pytest.mark.parametrize(
    ("cert", "message"),
    [
        (_certificate(names=("other.example.test",)), "full name"),
        (_certificate(names=("*.ad.example.test",)), "full name"),
        (_certificate(names=()), "full name"),
        (_certificate(usage=None), "server authentication"),
        (_certificate(usage=ExtendedKeyUsageOID.CLIENT_AUTH), "server authentication"),
        (_certificate(end=timedelta(hours=-1)), "not valid now"),
        (_certificate(start=timedelta(days=1)), "not valid now"),
        (_certificate("same", issuer="same"), "self-signed"),
        (_certificate(key=_OTHER_KEY), "does not fit"),
        (_ISSUER, "does not fit"),
    ],
)
async def test_a_certificate_windows_cannot_use_stops_before_the_install(
    cert: x509.Certificate, message: str
) -> None:
    server = _Server()
    with pytest.raises(ConnectorInvalidParamsError, match=message):
        await _set(server, _pem(cert))
    assert server.steps == ["port"]


async def test_the_name_can_be_the_common_name_in_any_case() -> None:
    cert = _certificate(_HOST.upper(), names=())
    assert (await _set(_Server(), _pem(cert)))["outcome"] == "in_use"


_BROKEN_KEY = _key_pem().replace("A", "B")


@pytest.mark.parametrize(
    ("cert", "key", "param"),
    [
        ("not a certificate", None, "certificate_ref"),
        ("", None, "certificate_ref"),
        (5, None, "certificate_ref"),
        (_key_pem(), None, "certificate_ref"),
        (None, "not a key", "private_key_ref"),
        (None, "", "private_key_ref"),
        (None, ["x"], "private_key_ref"),
        (None, _BROKEN_KEY, "private_key_ref"),
        (None, _key_pem(password=b"made-up"), "private_key_ref"),
        (None, _key_pem(ec.generate_private_key(ec.SECP256R1())), "private_key_ref"),
    ],
)
async def test_a_broken_secret_stops_before_the_install(cert: Any, key: Any, param: str) -> None:
    server = _Server()
    with pytest.raises(ConnectorInvalidParamsError, match=param) as error:
        await _set(server, cert, key)
    assert server.steps == ["port"]
    for value in (cert, key):
        if isinstance(value, str) and value:
            assert value not in str(error.value)


async def test_a_key_below_the_smallest_size_stops_before_the_install() -> None:
    """The limit goes above the 2048 bits of the test key, so no weak key is made here."""
    assert ops_ldaps._MIN_KEY_BITS == 2048
    server = _Server()
    with (
        patch.object(ops_ldaps, "_MIN_KEY_BITS", 2049),
        pytest.raises(ConnectorInvalidParamsError, match="at least 2049 bits"),
    ):
        await _set(server)
    assert server.steps == ["port"]


async def test_a_key_type_the_parser_does_not_know_stops_before_the_install() -> None:
    server = _Server()
    unknown = UnsupportedAlgorithm("made-up parser text")
    with (
        patch("meho_backplane.connectors.msad.ops_ldaps.load_pem_private_key", side_effect=unknown),
        pytest.raises(ConnectorInvalidParamsError, match="private_key_ref") as error,
    ):
        await _set(server)
    assert server.steps == ["port"]
    assert "made-up parser text" not in str(error.value)


async def test_a_secret_of_another_tenant_stops_before_the_install() -> None:
    server = _Server()
    load = AsyncMock(
        side_effect=TargetSecretForbiddenError(
            target_name="dc-1", secret_ref="tenants/b/ldaps", refused_by="tenant_scope"
        )
    )
    params = {**_REFS, "certificate_ref": "tenants/b/ldaps#cert"}
    with pytest.raises(TargetSecretForbiddenError):
        await _set(server, params=params, load=load)
    assert server.steps == ["port"]


async def test_both_secrets_are_read_as_the_caller() -> None:
    load = AsyncMock(return_value={"c": _pem(_LEAF), "k": _key_pem()})
    refs = {"certificate_ref": "tenants/a/one#c", "private_key_ref": "tenants/a/two#k"}
    await _set(_Server(), params=refs, load=load)
    assert [call.args[0].secret_ref for call in load.await_args_list] == [
        "tenants/a/one",
        "tenants/a/two",
    ]
    assert {id(call.args[1]) for call in load.await_args_list} == {id(_OPERATOR)}


async def test_without_a_login_no_secret_is_read() -> None:
    with pytest.raises(ConnectorInvalidParamsError):
        await _set(_Server(), operator=None)


@pytest.mark.parametrize("param", ["certificate_ref", "private_key_ref"])
@pytest.mark.parametrize("value", [None, "", "no-field", "a#b#c", "a b#c", 5])
async def test_a_bad_reference_is_refused_and_not_repeated(param: str, value: Any) -> None:
    server = _Server()
    with pytest.raises(ConnectorInvalidParamsError, match=param) as error:
        await _set(server, params={**_REFS, param: value})
    assert server.steps == []
    if isinstance(value, str) and value:
        assert value not in str(error.value)


@pytest.mark.parametrize("lost", [TimeoutError(), OSError("x"), asyncssh.ConnectionLost("x"), ""])
async def test_a_lost_answer_says_the_outcome_is_unknown(lost: Any) -> None:
    with pytest.raises(LdapsCertificateError, match="installed or not") as error:
        await _set(_Server(install=lost))
    assert GET_OP_ID in str(error.value.remediation)


@pytest.mark.parametrize("answer", [[], {}, {"installed": None}, {"installed": True}])
async def test_an_answer_without_a_thumbprint_is_an_error(answer: Any) -> None:
    with pytest.raises(LdapsCertificateError, match="did not say"):
        await _set(_Server(install=answer))


async def test_the_error_answer_holds_no_server_text() -> None:
    with pytest.raises(LdapsCertificateError) as error:
        await _set(_Server(install=OSError("made-up server text")))
    answer = result_connector_error(SET_OP_ID, error.value, 1.0).model_dump_json()
    assert "installed or not" in answer
    assert "made-up server text" not in answer


async def test_the_approval_card_shows_the_references_only() -> None:
    connector = MsadConnector()
    context = PreviewContext(
        descriptor=SimpleNamespace(op_id=SET_OP_ID),  # type: ignore[arg-type]
        params=_REFS,
        target=_TARGET,
        connector_instance=connector,
        operator=_OPERATOR,
    )
    load = AsyncMock()
    with patch(_LOAD, load):
        card = await _PREVIEW_BUILDERS[SET_OP_ID](context)
    assert card == {"target": "dc-1", **_REFS}
    load.assert_not_awaited()


def test_set_waits_for_a_person_and_is_a_credential_write() -> None:
    op = next(op for op in MSAD_OPS if op.op_id == SET_OP_ID)
    assert (op.safety_level, op.requires_approval) == ("dangerous", True)
    assert classify_op(SET_OP_ID) == "credential_write"
    for param in _REFS:
        assert op.parameter_schema["properties"][param]["x-meho-secret-ref"] is True


# --- get --------------------------------------------------------------------


async def test_get_shows_the_certificate_of_the_port() -> None:
    answer = await _get(_Server(port=_port(_LEAF)))
    assert answer["state"] == "serving"
    assert answer["dns_names"] == [_HOST]
    assert answer["issuer"] == "CN=example issuing ca"
    assert answer["days_left"] in (89, 90)


async def test_an_expired_certificate_has_a_number_below_zero() -> None:
    old = _certificate(start=timedelta(days=-9), end=timedelta(days=-2))
    assert (await _get(_Server(port=_port(old))))["days_left"] < 0


@pytest.mark.parametrize("state", ["tls_failed", "not_listening"])
async def test_get_without_a_certificate(state: str) -> None:
    answer = await _get(_Server(port=_port(state=state)))
    assert answer["state"] == state
    assert answer["thumbprint"] is None
    assert answer["days_left"] is None


@pytest.mark.parametrize(
    "answer",
    [
        [],
        {},
        _port(state="other"),
        _port(host=None),
        _port(domain_role=None),
        _port(domain_role=3),
        _port(state="serving"),
        {**_port(_LEAF), "certificate": "!!"},
        {**_port(_LEAF), "certificate": "AAAA"},
    ],
)
async def test_an_answer_meho_cannot_read_is_an_error(answer: Any) -> None:
    with pytest.raises(LdapsCertificateError):
        await _get(_Server(port=answer))
    server = _Server(port=answer)
    with pytest.raises(LdapsCertificateError):
        await _set(server)
    assert "install" not in server.steps


async def test_a_refused_login_is_an_error() -> None:
    with pytest.raises(asyncssh.PermissionDenied):
        await _get(_Server(port=asyncssh.PermissionDenied("no")))
