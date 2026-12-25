# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""msad LDAPS ops: the certificate a domain controller shows on port 636.

* ``msad.ldaps.certificate.get`` (safe): which certificate port 636 serves.
* ``msad.ldaps.certificate.set`` (dangerous, a person approves): installs a
  certificate and its key from the secret store.

The certificate comes from the caller's own certificate authority. MEHO makes
none, and refuses a self-signed one: no client trusts it by itself. Before
anything changes, MEHO checks what Microsoft asks for: the key fits, the
certificate is valid now, it is for server authentication, and it names the
domain controller.

Windows may pick another certificate: one in the NTDS service's own store wins,
and with several in the computer's store the choice is open. So ``set`` reads
port 636 after the install and says whether the new certificate is in use.

The private key travels on standard input only, as a PFX file made in memory
with a one-time password. MEHO never writes it to a file. A root certificate in
the secret is left out: this operation never adds a trusted root to the server.

https://learn.microsoft.com/en-us/troubleshoot/windows-server/active-directory/enable-ldap-over-ssl-3rd-certification-authority
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import asyncssh
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    load_pem_private_key,
)
from cryptography.hazmat.primitives.serialization.pkcs12 import serialize_key_and_certificates
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from meho_backplane.connectors._shared.pwsh import PwshRunError, pwsh_run
from meho_backplane.connectors._shared.vault_creds import (
    load_param_secret_data,
    strip_credential_value,
)
from meho_backplane.connectors.base import ConnectorInvalidParamsError, ConnectorOwnMessage
from meho_backplane.connectors.msad.ops import SSH_TRANSPORT_NOTE, MsadOp
from meho_backplane.operations._preview import PreviewContext, register_preview_builder

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.msad.connector import MsadConnector

__all__ = [
    "GET_OP_ID",
    "LDAPS_OPS",
    "SET_OP_ID",
    "LdapsCertificateError",
    "msad_ldaps_certificate_get",
    "msad_ldaps_certificate_set",
]

GET_OP_ID: Final[str] = "msad.ldaps.certificate.get"
SET_OP_ID: Final[str] = "msad.ldaps.certificate.set"

REF_PATTERN: Final[str] = r"^[^#\s]+#[^#\s]+$"
_CERTIFICATE: Final[str] = "certificate_ref"
_KEY: Final[str] = "private_key_ref"
_MIN_KEY_BITS: Final[int] = 2048
_INSTALL_TIMEOUT_SECONDS: Final[float] = 120.0

#: Fills ``$state``, ``$raw`` and ``$thumb`` with what port 636 serves. The TLS
#: check is off on purpose: this only reads the certificate and sends nothing.
#: The call names TLS 1.2, because Windows PowerShell 5.1 can choose TLS 1.0 by
#: itself, and a hardened server refuses that.
_READ_PORT: Final[str] = (
    "$state = 'not_listening'; $raw = $null; $thumb = $null; "
    "$tcp = New-Object System.Net.Sockets.TcpClient; "
    "try { try { $tcp.Connect('localhost', 636); $state = 'tls_failed' } catch { }; "
    "if ($state -eq 'tls_failed') { "
    "$tcp.ReceiveTimeout = 10000; $tcp.SendTimeout = 10000; "
    "$tls = New-Object System.Net.Security.SslStream($tcp.GetStream(), $false, "
    "[System.Net.Security.RemoteCertificateValidationCallback]{ $true }); "
    "try { $tls.AuthenticateAsClient('localhost', $null, "
    "[System.Security.Authentication.SslProtocols]::Tls12, $false); "
    "$c = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2("
    "$tls.RemoteCertificate); "
    "$raw = [System.Convert]::ToBase64String($c.RawData); $thumb = $c.Thumbprint; "
    "$state = 'serving' } catch { } finally { $tls.Dispose() } } } "
    "finally { $tcp.Close() }; "
)

GET_SCRIPT: Final[str] = (
    "$ErrorActionPreference = 'Stop'; "
    "$cs = Get-CimInstance -ClassName Win32_ComputerSystem; "
    + _READ_PORT
    + "ConvertTo-Json -Compress -InputObject @{ "
    "host = ([string]$cs.DNSHostName + '.' + [string]$cs.Domain); "
    "domain_role = [int]$cs.DomainRole; "
    "state = $state; certificate = $raw; thumbprint = $thumb }"
)

#: Standard input holds two lines: the PFX file and its one-time password.
SET_SCRIPT: Final[str] = (
    "$ErrorActionPreference = 'Stop'; "
    "$in = @($input); "
    "if ($in.Count -lt 2) { throw 'No certificate arrived on standard input.' }; "
    "$n = 'System.Security.Cryptography.X509Certificates.'; "
    "$all = New-Object ($n + 'X509Certificate2Collection'); "
    "$all.Import([System.Convert]::FromBase64String($in[0]), $in[1], "
    "'MachineKeySet,PersistKeySet'); "
    "Remove-Variable -Name in; $mine = $null; "
    "foreach ($c in $all) { "
    "$name = 'CA'; if ($c.HasPrivateKey) { $name = 'My'; $mine = $c.Thumbprint }; "
    "$store = New-Object ($n + 'X509Store') -ArgumentList $name, 'LocalMachine'; "
    "$store.Open('ReadWrite'); try { $store.Add($c) } finally { $store.Close() } }; "
    "$renewed = $false; "
    "try { $root = [ADSI]'LDAP://localhost/RootDSE'; "
    "[void]$root.Properties['renewServerCertificate'].Add(1); "
    "$root.CommitChanges(); $renewed = $true } catch { }; "
    "foreach ($try in 1..5) { Start-Sleep -Seconds 2; "
    + _READ_PORT
    + "if ($thumb -eq $mine) { break } }; "
    "ConvertTo-Json -Compress -InputObject @{ "
    "installed = $mine; renewed = $renewed; state = $state; thumbprint = $thumb }"
)


class LdapsCertificateError(ConnectorOwnMessage, ValueError):
    """The certificate was not installed, or MEHO cannot tell. The text says which.

    Each message is a fixed sentence of MEHO, with no server text and no input.
    """

    def __init__(self, message: str, *, remediation: str | None = None) -> None:
        super().__init__(message)
        self.remediation = remediation


@dataclass(frozen=True, slots=True)
class _RefTarget:
    """Points the secret read at the reference of the call, not at the target's own login."""

    name: str
    host: str
    secret_ref: str


async def _read_port(
    connector: MsadConnector, target: Any, operator: Operator | None
) -> dict[str, Any]:
    """The server's answer to :data:`GET_SCRIPT`, checked."""
    answer = await pwsh_run(connector, target, GET_SCRIPT, operator=operator, timeout=60.0)
    if (
        not isinstance(answer, dict)
        or answer.get("state") not in ("serving", "tls_failed", "not_listening")
        or not isinstance(answer.get("host"), str)
        or not isinstance(answer.get("domain_role"), int)
    ):
        raise LdapsCertificateError("The server did not say what it serves on port 636.")
    if answer["domain_role"] < 4:
        raise LdapsCertificateError("The server is not a domain controller.")
    return answer


def _served(answer: dict[str, Any]) -> x509.Certificate | None:
    """The certificate on port 636, or ``None`` when there is none."""
    if answer["state"] != "serving":
        return None
    try:
        return x509.load_der_x509_certificate(base64.b64decode(answer["certificate"]))
    except (TypeError, ValueError, binascii.Error) as exc:
        raise LdapsCertificateError("MEHO cannot read the certificate on port 636.") from exc


def _dns_names(certificate: x509.Certificate) -> list[str]:
    try:
        found = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return []
    return found.value.get_values_for_type(x509.DNSName)


def _time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


async def msad_ldaps_certificate_get(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.ldaps.certificate.get``."""
    del params
    answer = await _read_port(connector, target, operator)
    certificate = _served(answer)
    row: dict[str, Any] = {"state": answer["state"], "host": answer["host"]}
    if certificate is None:
        return {
            **row,
            "thumbprint": None,
            "subject": None,
            "issuer": None,
            "dns_names": [],
            "valid_from": None,
            "valid_to": None,
            "days_left": None,
        }
    return {
        **row,
        "thumbprint": answer.get("thumbprint"),
        "subject": certificate.subject.rfc4514_string(),
        "issuer": certificate.issuer.rfc4514_string(),
        "dns_names": _dns_names(certificate),
        "valid_from": _time(certificate.not_valid_before_utc),
        "valid_to": _time(certificate.not_valid_after_utc),
        "days_left": (certificate.not_valid_after_utc - datetime.now(UTC)).days,
    }


def _ref(params: dict[str, Any], param: str) -> tuple[str, str]:
    """Path and field of one reference. The error never repeats it: it could be a secret."""
    raw = params.get(param)
    if not isinstance(raw, str) or re.fullmatch(REF_PATTERN, raw) is None:
        raise ConnectorInvalidParamsError(
            f"{param} must be one '<vault-path>#<field>' reference", param=param
        )
    path, _, field = raw.partition("#")
    return path, field


async def _read_secret(
    target: Any, operator: Operator | None, ref: tuple[str, str], *, param: str
) -> bytes:
    """One field of the secret store, read under the caller's own rights."""
    if operator is None:
        raise ConnectorInvalidParamsError(f"{param} needs the login of a person", param=param)
    path, field = ref
    data = await load_param_secret_data(
        _RefTarget(
            name=str(getattr(target, "name", "")),
            host=str(getattr(target, "host", "")),
            secret_ref=path,
        ),
        operator,
        param=param,
    )
    raw = data.get(field)
    value = strip_credential_value(raw) if isinstance(raw, str) else ""
    if not value:
        raise ConnectorInvalidParamsError(
            f"the secret of {param} has no text under its field", param=param
        )
    return value.encode()


def _load(pem: bytes, key_pem: bytes) -> tuple[list[x509.Certificate], RSAPrivateKey]:
    """Read both PEM texts. The parser's own error text is never shown."""
    try:
        chain = x509.load_pem_x509_certificates(pem)
    except ValueError:
        chain = []
    if not chain:
        raise ConnectorInvalidParamsError(
            f"the secret of {_CERTIFICATE} holds no PEM certificate", param=_CERTIFICATE
        )
    try:
        key = load_pem_private_key(key_pem, password=None)
    except (TypeError, ValueError, ArithmeticError, NotImplementedError, UnsupportedAlgorithm):
        key = None
    if not isinstance(key, RSAPrivateKey) or key.key_size < _MIN_KEY_BITS:
        raise ConnectorInvalidParamsError(
            f"the secret of {_KEY} holds no RSA private key in PEM form, without a password "
            f"and with at least {_MIN_KEY_BITS} bits",
            param=_KEY,
        )
    return chain, key


def _check(leaf: x509.Certificate, key: RSAPrivateKey, host: str) -> None:
    """What Microsoft asks of an LDAPS certificate. The first broken rule raises."""

    def refuse(rule: str, param: str = _CERTIFICATE) -> None:
        raise ConnectorInvalidParamsError(f"{rule}. Nothing was changed", param=param)

    try:
        fits = leaf.public_key() == key.public_key()
    except (ValueError, UnsupportedAlgorithm):
        fits = False
    if not fits:
        refuse("the private key does not fit the first certificate", _KEY)
    if leaf.issuer == leaf.subject:
        refuse("the certificate is self-signed, so no client trusts it by itself")
    if not leaf.not_valid_before_utc <= datetime.now(UTC) < leaf.not_valid_after_utc:
        refuse("the certificate is not valid now")
    try:
        usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        names = _dns_names(leaf)
    except (x509.ExtensionNotFound, ValueError):
        usage, names = None, []
    if usage is None or ExtendedKeyUsageOID.SERVER_AUTH not in usage:
        refuse("the certificate is not for server authentication")
    common = [str(name.value) for name in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    if host.lower() not in {name.lower() for name in (*names, *common)}:
        refuse("the certificate does not hold the full name of the domain controller")


def _stdin(chain: list[x509.Certificate], key: RSAPrivateKey) -> str:
    """The PFX file and its one-time password, one per line. A root is left out."""
    password = secrets.token_urlsafe(32)
    issuers = [item for item in chain[1:] if item.issuer != item.subject]
    pfx = serialize_key_and_certificates(
        None, key, chain[0], issuers, BestAvailableEncryption(password.encode())
    )
    return f"{base64.b64encode(pfx).decode()}\n{password}\n"


async def msad_ldaps_certificate_set(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.ldaps.certificate.set``. Runs only after a person approved the call."""
    refs = {param: _ref(params, param) for param in (_CERTIFICATE, _KEY)}
    before = await _read_port(connector, target, operator)
    pem = await _read_secret(target, operator, refs[_CERTIFICATE], param=_CERTIFICATE)
    key_pem = await _read_secret(target, operator, refs[_KEY], param=_KEY)
    chain, key = _load(pem, key_pem)
    _check(chain[0], key, before["host"])
    result = {
        "host": before["host"],
        "valid_to": _time(chain[0].not_valid_after_utc),
        "op_class": "write",
    }
    if _served(before) == chain[0]:
        thumbprint = before.get("thumbprint")
        return {
            **result,
            "outcome": "already_done",
            "thumbprint": thumbprint,
            "served_thumbprint": thumbprint,
        }
    try:
        answer = await pwsh_run(
            connector,
            target,
            SET_SCRIPT,
            operator=operator,
            timeout=_INSTALL_TIMEOUT_SECONDS,
            stdin=_stdin(chain, key),
        )
    except (TimeoutError, OSError, asyncssh.Error, PwshRunError) as exc:
        raise LdapsCertificateError(
            "The install failed or MEHO lost the server's answer, so the certificate may be "
            "installed or not.",
            remediation=f"Call {GET_OP_ID} first. It is safe to run this operation again.",
        ) from exc
    installed = answer.get("installed") if isinstance(answer, dict) else None
    if not isinstance(installed, str) or not installed:
        raise LdapsCertificateError(
            "The server did not say that the certificate is installed.",
            remediation=f"Call {GET_OP_ID} first. It is safe to run this operation again.",
        )
    in_use = answer.get("state") == "serving" and answer.get("thumbprint") == installed
    return {
        **result,
        "outcome": "in_use" if in_use else "installed_not_in_use",
        "thumbprint": installed,
        "served_thumbprint": answer.get("thumbprint"),
    }


async def _set_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """What the approver reads: the server and the two references, never a value."""
    try:
        refs = {param: "#".join(_ref(ctx.params, param)) for param in (_CERTIFICATE, _KEY)}
    except ConnectorInvalidParamsError:
        return None
    return {"target": getattr(ctx.target, "name", None), **refs}


register_preview_builder(SET_OP_ID, _set_preview)


def _field(kind: str, description: str) -> dict[str, Any]:
    return {"type": [kind, "null"], "description": description}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _ref_schema(description: str) -> dict[str, Any]:
    return {
        "x-meho-secret-ref": True,
        "type": "string",
        "pattern": REF_PATTERN,
        "description": f"{description} The form is '<vault-path>#<field>', never the value.",
    }


_HOST: Final[dict[str, Any]] = {
    "type": "string",
    "description": "Full DNS name of the domain controller.",
}

LDAPS_OPS: tuple[MsadOp, ...] = (
    MsadOp(
        op_id=GET_OP_ID,
        handler_attr="msad_ldaps_certificate_get",
        summary="Show the certificate a domain controller serves for LDAPS on port 636.",
        description=(
            "Opens port 636 on the domain controller itself and returns the certificate it "
            "shows: names, issuer, validity and the days left. Read-only."
        ),
        parameter_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "examples": [{}],
        },
        response_schema=_object(
            {
                "state": {
                    "type": "string",
                    "enum": ["serving", "tls_failed", "not_listening"],
                    "description": (
                        "serving: LDAPS works. tls_failed: the port is open, but no TLS 1.2 "
                        "connection came up. Most often the server has no certificate it can "
                        "use. not_listening: MEHO could not connect to the port."
                    ),
                },
                "host": _HOST,
                "thumbprint": _field("string", "The certificate's thumbprint on Windows."),
                "subject": _field("string", "Who the certificate is for."),
                "issuer": _field("string", "Who signed it."),
                "dns_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The DNS names in it.",
                },
                "valid_from": _field("string", "ISO 8601 UTC."),
                "valid_to": _field("string", "ISO 8601 UTC."),
                "days_left": _field("integer", "Whole days left; below 0 once expired."),
            }
        ),
        group_key="domain",
        tags=("read-only", "ldaps", "certificate"),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_call": (
                "Call to see whether LDAPS works on a domain controller and when its "
                "certificate ends. A sensor can watch days_left. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {},
            "output_shape": (
                "{state, host, thumbprint, subject, issuer, dns_names, valid_from, valid_to, "
                "days_left}. Only state and host are set when state is not serving."
            ),
            "next_step": (
                "tls_failed, not_listening, or the certificate ends soon: call "
                "msad.ldaps.certificate.set."
            ),
        },
    ),
    MsadOp(
        op_id=SET_OP_ID,
        handler_attr="msad_ldaps_certificate_set",
        summary="Install the LDAPS certificate of a domain controller from the secret store.",
        description=(
            "Reads a certificate and its key from the secret store, checks them, installs them "
            "on the domain controller and reads port 636 to see whether the server uses the new "
            "one. The old one stays installed. A person must approve it."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                _CERTIFICATE: _ref_schema(
                    "Where the PEM certificate is in the secret store. The issuing certificates "
                    "can follow it."
                ),
                _KEY: _ref_schema("Where its RSA private key is in the secret store, in PEM form."),
            },
            "required": [_CERTIFICATE, _KEY],
            "additionalProperties": False,
            "examples": [{_CERTIFICATE: "<vault-path>#<field>", _KEY: "<vault-path>#<field>"}],
        },
        response_schema=_object(
            {
                "outcome": {
                    "type": "string",
                    "enum": ["in_use", "installed_not_in_use", "already_done"],
                    "description": (
                        "in_use: port 636 serves the new certificate. installed_not_in_use: it "
                        "is installed, but port 636 does not serve it. already_done: port 636 "
                        "served it before, nothing was changed."
                    ),
                },
                "host": _HOST,
                "thumbprint": _field("string", "Thumbprint of the certificate you asked for."),
                "served_thumbprint": _field("string", "Thumbprint of the one port 636 serves."),
                "valid_to": _field("string", "Until when the certificate is valid (UTC)."),
                "op_class": {"type": "string", "enum": ["write"], "description": "Always write."},
            }
        ),
        group_key="domain",
        tags=("write", "ldaps", "certificate", "credential"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="write",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_call": (
                "Call to turn LDAPS on for a domain controller, or before its certificate ends. "
                + SSH_TRANSPORT_NOTE
            ),
            "preconditions": (
                "Your certificate authority signed the certificate. It is for server "
                "authentication and holds the full name of the domain controller. The clients "
                "trust that authority. A person approves the call."
            ),
            "parameter_hints": {
                _CERTIFICATE: "Required. '<vault-path>#<field>'.",
                _KEY: "Required. '<vault-path>#<field>'. Can be the same path, another field.",
            },
            "output_shape": (
                "{outcome: in_use | installed_not_in_use | already_done, host, thumbprint, "
                "served_thumbprint, valid_to, op_class}."
            ),
            "next_step": (
                "For installed_not_in_use: Windows chose another certificate. A person looks "
                "for one in the store of the NTDS service, removes the old one, or restarts the "
                "server. Then call msad.ldaps.certificate.get."
            ),
        },
    ),
)
