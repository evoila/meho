# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``project_approval_params`` (complete non-secret approval card projection)."""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import meho_connector_kit as kit
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.operations._preview import (
    _PARAM_REDACTED,
    _PREVIEW_BUILDERS,
    PreviewContext,
    build_proposed_effect,
)
from meho_backplane.operations.approval_params import project_approval_params
from meho_backplane.redaction.policy import RedactionPolicy, RedactionRule
from meho_backplane.redaction.resolver import clear_overrides, register_policy

_TENANT_A = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
_TENANT_B = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
_CANARY = "CanarySecretValue_9876543210_Xyz"
_DASH5 = "-" * 5


def _pem(
    label: str,
    body: str,
    *,
    end_label: str | None = None,
    headers: tuple[str, ...] = (),
) -> str:
    """Build a synthetic PEM string at runtime without embedding static marker literals."""
    hdr = ("\n".join(headers) + "\n\n") if headers else ""
    return f"{_DASH5}BEGIN {label}{_DASH5}\n{hdr}{body}\n{_DASH5}END {end_label or label}{_DASH5}"


def _cred_url(user: str, secret: str, host: str, path: str = "") -> str:
    """Build a credential-bearing URL at runtime without embedding static URI-cred literals."""
    return f"https://{user}:{secret}@{host}{path}"


def _ctx(
    params: Any,
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    op_id: str = "demo.resource.update",
    connector_id: str | None = "demo-1.x",
) -> PreviewContext:
    operator = Operator(
        sub="user-preview-1",
        raw_jwt="<jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )
    descriptor = SimpleNamespace(
        op_id=op_id,
        connector_id=connector_id or "demo-1.x",
        safety="dangerous",
        requires_approval=True,
    )
    return PreviewContext(
        descriptor=descriptor,  # type: ignore[arg-type]
        connector_instance=None,
        operator=operator,
        target=None,
        params=params,
        connector_id=connector_id,
    )


def _make_key_and_cert(
    *,
    cn: str = "app.example.test",
    sans: list[str] | None = None,
    is_ca: bool = False,
) -> tuple[rsa.RSAPrivateKey, x509.Certificate, str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(0x1234AB)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
    )
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]),
            critical=False,
        )
    cert = builder.sign(key, hashes.SHA256())
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return key, cert, cert_pem, key_pem


def _make_crl(
    key: rsa.RSAPrivateKey, cert: x509.Certificate
) -> tuple[x509.CertificateRevocationList, str]:
    now = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    revoked = x509.RevokedCertificateBuilder().serial_number(999).revocation_date(now).build()
    crl = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(cert.subject)
        .last_update(now)
        .next_update(now + dt.timedelta(days=7))
        .add_revoked_certificate(revoked)
        .sign(key, hashes.SHA256())
    )
    crl_pem = crl.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return crl, crl_pem


def test_connector_kit_exports_project_approval_params() -> None:
    assert kit.project_approval_params is project_approval_params
    assert "project_approval_params" in kit.__all__


def test_keeps_every_non_secret_field_and_empty_params() -> None:
    empty = project_approval_params(_ctx({}))
    assert empty["params"] == {}
    assert empty["params_digest"] == f"sha256:{hashlib.sha256(b'{}').hexdigest()}"

    raw = {
        "vm_id": "vm-101",
        "power_on": True,
        "cpu_count": 4,
        "nested": {"disk_gb": 80, "labels": ["prod", "blue"]},
        "nullable": None,
    }
    snapshot = copy.deepcopy(raw)
    result = project_approval_params(_ctx(raw))
    assert result["params"] == raw
    assert raw == snapshot
    assert result["params_digest"].startswith("sha256:")
    assert len(result["params_digest"]) == 7 + 64


def test_secrets_redacted_at_any_depth_and_in_json_yaml_and_secret_fields() -> None:
    raw = {
        "name": "web-01",
        "password": _CANARY,
        "nested": {
            "client_secret": _CANARY,
            "env": [{"name": "API_KEY", "value": _CANARY}],
            "json_blob": json.dumps({"db_password": _CANARY, "host": "db.example.test"}),
            "yaml_blob": f"host: db.example.test\npassword: {_CANARY}\n",
        },
        "activation_code": 987654,
        "optional_secret": None,
    }
    original = copy.deepcopy(raw)
    result = project_approval_params(
        _ctx(raw), secret_fields=("activation_code", "optional_secret")
    )

    assert raw == original  # never mutated
    serialized = json.dumps(result)
    assert _CANARY not in serialized
    assert "987654" not in serialized
    assert result["params"]["name"] == "web-01"
    assert result["params"]["password"] == _PARAM_REDACTED
    assert result["params"]["nested"]["client_secret"] == _PARAM_REDACTED
    assert result["params"]["nested"]["env"][0]["value"] == _PARAM_REDACTED
    assert result["params"]["activation_code"] == _PARAM_REDACTED
    assert result["params"]["optional_secret"] is None


def test_url_and_address_secrets_redacted_before_digest() -> None:
    """Protocol-relative, schemeless, JSON-escaped, and dict-key URL secrets never leak."""
    raw = {
        "scheme_url": _cred_url("admin", _CANARY, "host.example.test", "/api"),
        "proto_rel": f"//admin:{_CANARY}@host.example.test/path",
        "schemeless": f"admin:{_CANARY}@host.example.test/repo",
        "json_escaped": f'{{"u":"https:\\/\\/admin:{_CANARY}@host.example.test\\/v1"}}',
        _cred_url("admin", _CANARY, "key.example.test"): "enabled",
    }
    result_a = project_approval_params(_ctx(raw))
    serialized = json.dumps(result_a)
    assert _CANARY not in serialized

    # Changing the URL secret must not change params_digest (digest covers only redacted form).
    other = {
        k.replace(_CANARY, "DifferentSecret_000"): v.replace(_CANARY, "DifferentSecret_000")
        for k, v in raw.items()
    }
    result_b = project_approval_params(_ctx(other))
    assert result_a["params_digest"] == result_b["params_digest"]

    # Two distinct dict keys whose redacted forms collide must both be preserved.
    colliding = project_approval_params(
        _ctx(
            {
                _cred_url("admin", "pass_one", "host.example.test"): 1,
                _cred_url("admin", "pass_two", "host.example.test"): 2,
            }
        )
    )
    assert len(colliding["params"]) == 2
    assert set(colliding["params"].values()) == {1, 2}
    assert "pass_one" not in json.dumps(colliding)
    assert "pass_two" not in json.dumps(colliding)


def test_pem_certificate_summary_with_and_without_sans() -> None:
    _key, cert, cert_pem, _key_pem = _make_key_and_cert(
        cn="web.example.test", sans=["web.example.test", "api.example.test"], is_ca=True
    )
    res = project_approval_params(_ctx({"cert": cert_pem}))
    summary = res["params"]["cert"]
    assert summary["pem_type"] == "CERTIFICATE"
    assert summary["sha256"] == cert.fingerprint(hashes.SHA256()).hex(":").upper()
    assert "CN=web.example.test" in summary["subject"]
    assert "CN=web.example.test" in summary["issuer"]
    assert summary["serial_number"] == "1234ab"
    assert summary["sans"] == ["DNS:web.example.test", "DNS:api.example.test"]
    assert summary["is_ca"] is True
    assert "not_before" in summary and "not_after" in summary

    _k2, _c2, cert_no_sans, _kp2 = _make_key_and_cert(cn="nosan.example.test", sans=None)
    res2 = project_approval_params(_ctx({"cert": cert_no_sans}))
    assert res2["params"]["cert"]["sans"] == []
    assert res2["params"]["cert"]["is_ca"] is False


def test_pem_bundle_with_cert_chain_private_key_public_key_and_crl(tmp_path: Path) -> None:
    key, cert, cert_pem, key_pem = _make_key_and_cert(cn="leaf.example.test")
    _crl, crl_pem = _make_crl(key, cert)
    pub_pem = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "csr.example.test")]))
        .sign(key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode("ascii")
    new_csr_pem = csr_pem.replace("CERTIFICATE REQUEST", "NEW CERTIFICATE REQUEST")
    x509_cert_pem = cert_pem.replace("CERTIFICATE", "X509 CERTIFICATE")

    # Standalone private key projects to ***REDACTED*** only (never key bytes).
    res_key = project_approval_params(_ctx({"tls_material": key_pem}))
    assert res_key["params"]["tls_material"] == _PARAM_REDACTED

    # Real encrypted PKCS#8 private key validates and projects to ***REDACTED***.
    pkcs8_enc_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"test-passphrase"),
    ).decode("ascii")
    res_pkcs8_enc = project_approval_params(_ctx({"tls_material": pkcs8_enc_pem}))
    assert res_pkcs8_enc["params"]["tls_material"] == _PARAM_REDACTED

    # Real RFC 1421 encrypted TraditionalOpenSSL key validates and projects to ***REDACTED***.
    rfc1421_key = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.BestAvailableEncryption(b"test-passphrase"),
    ).decode("ascii")
    res_enc = project_approval_params(_ctx({"tls_material": rfc1421_key}))
    assert res_enc["params"]["tls_material"] == _PARAM_REDACTED
    assert "Proc-Type" not in json.dumps(res_enc)

    # Real unencrypted OpenSSH private key validates and projects to ***REDACTED***.
    ssh_key = ed25519.Ed25519PrivateKey.generate()
    ssh_plain_pem = ssh_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode("ascii")
    res_ssh_plain = project_approval_params(_ctx({"ssh_key": ssh_plain_pem}))
    assert res_ssh_plain["params"]["ssh_key"] == _PARAM_REDACTED

    # Real encrypted OpenSSH private key (when ssh-keygen is available) validates cleanly too.
    if shutil.which("ssh-keygen"):
        ssh_path = tmp_path / "id_ed25519_enc"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "test-passphrase", "-f", str(ssh_path), "-q"],
            check=True,
        )
        ssh_enc_pem = ssh_path.read_text(encoding="ascii")
        res_ssh_enc = project_approval_params(_ctx({"ssh_key": ssh_enc_pem}))
        assert res_ssh_enc["params"]["ssh_key"] == _PARAM_REDACTED

    # CRLF line endings validate cleanly per RFC 7468.
    crlf_cert = cert_pem.replace("\n", "\r\n")
    res_crlf = project_approval_params(_ctx({"cert": crlf_cert}))
    assert res_crlf["params"]["cert"]["pem_type"] == "CERTIFICATE"

    # Multi-block bundle: cert + private key.
    res_bundle = project_approval_params(_ctx({"bundle": f"{cert_pem}\n{key_pem}"}))
    blocks = res_bundle["params"]["bundle"]["pem_blocks"]
    assert len(blocks) == 2
    assert blocks[0]["pem_type"] == "CERTIFICATE"
    assert blocks[1] == _PARAM_REDACTED

    # Public key, X509 CERTIFICATE, CERTIFICATE REQUEST, and NEW CERTIFICATE REQUEST summaries.
    res_pub = project_approval_params(_ctx({"pub": pub_pem}))
    assert res_pub["params"]["pub"]["pem_type"] == "PUBLIC KEY"
    assert len(res_pub["params"]["pub"]["sha256"].split(":")) == 32

    res_x509 = project_approval_params(_ctx({"c": x509_cert_pem}))
    assert res_x509["params"]["c"]["pem_type"] == "X509 CERTIFICATE"
    assert "CN=leaf.example.test" in res_x509["params"]["c"]["subject"]

    for csr_label, pem_text in (
        ("CERTIFICATE REQUEST", csr_pem),
        ("NEW CERTIFICATE REQUEST", new_csr_pem),
    ):
        res_csr = project_approval_params(_ctx({"csr": pem_text}))
        assert res_csr["params"]["csr"]["pem_type"] == csr_label
        assert len(res_csr["params"]["csr"]["sha256"].split(":")) == 32

    # X509 CRL block shows issuer, update dates, and revoked_count.
    res_crl = project_approval_params(_ctx({"crl": crl_pem}))
    crl_sum = res_crl["params"]["crl"]
    assert crl_sum["pem_type"] == "X509 CRL"
    assert "CN=leaf.example.test" in crl_sum["issuer"]
    assert crl_sum["revoked_count"] == 1
    assert crl_sum["last_update"] and crl_sum["next_update"]


def test_pem_smuggling_corrupt_empty_and_mixed_text_fail_closed() -> None:
    _k, _c, cert_pem, _kp = _make_key_and_cert(cn="smuggled.example.test")

    # 1. Smuggled certificate wrapped inside PRIVATE KEY markers (Go encoding/pem bypass vector).
    smuggled = _pem("PRIVATE KEY", cert_pem)
    with pytest.raises(ValueError, match="nested or mismatched PEM marker"):
        project_approval_params(_ctx({"material": smuggled}))

    # 2. Even under an explicit secret_fields key, PEM smuggling still raises ValueError.
    with pytest.raises(ValueError, match="nested or mismatched PEM marker"):
        project_approval_params(_ctx({"material": smuggled}), secret_fields=("material",))

    # 3. Non-base64 text inside PRIVATE KEY raises ValueError without echoing body text.
    bad_key = _pem("PRIVATE KEY", f"not base64 {_CANARY}!!!")
    with pytest.raises(ValueError) as exc_info:
        project_approval_params(_ctx({"k": bad_key}))
    assert _CANARY not in str(exc_info.value)

    # 4. Empty PEM body raises ValueError for every block type.
    for label in ("CERTIFICATE", "PRIVATE KEY", "PUBLIC KEY", "X509 CRL"):
        empty_pem = _pem(label, "")
        with pytest.raises(ValueError):
            project_approval_params(_ctx({"b": empty_pem}))

    # 5. Trailing/leading non-PEM text around a certificate raises ValueError.
    with pytest.raises(ValueError, match="unexpected non-PEM text"):
        project_approval_params(_ctx({"c": f"extra text\n{cert_pem}"}))

    # 6. Corrupt DER inside CERTIFICATE and X509 CRL raises ValueError.
    not_der = base64.b64encode(b"definitely-not-asn1-der").decode("ascii")
    with pytest.raises(ValueError, match="unreadable PEM certificate"):
        project_approval_params(_ctx({"c": _pem("CERTIFICATE", not_der)}))
    with pytest.raises(ValueError, match="unreadable PEM X509 CRL"):
        project_approval_params(_ctx({"c": _pem("X509 CRL", not_der)}))

    # 7. Mismatched BEGIN/END labels raise ValueError.
    with pytest.raises(ValueError, match="nested or mismatched PEM marker"):
        project_approval_params(_ctx({"c": _pem("CERTIFICATE", not_der, end_label="PUBLIC KEY")}))

    # 8. DER-level smuggling: cert, CRL, or CSR DER relabelled as PRIVATE KEY / PUBLIC KEY fails.
    crl_obj, _crl_pem = _make_crl(_k, _c)
    csr_obj = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "smug-csr.example.test")]))
        .sign(_k, hashes.SHA256())
    )
    for raw_der in (
        _c.public_bytes(serialization.Encoding.DER),
        crl_obj.public_bytes(serialization.Encoding.DER),
        csr_obj.public_bytes(serialization.Encoding.DER),
    ):
        der_b64 = base64.b64encode(raw_der).decode("ascii")
        for fake_label in ("PRIVATE KEY", "RSA PRIVATE KEY", "PUBLIC KEY", "ENCRYPTED PRIVATE KEY"):
            relabelled = _pem(fake_label, der_b64)
            with pytest.raises(ValueError, match="unreadable PEM"):
                project_approval_params(_ctx({"m": relabelled}))

    # 9. Unknown / non-allowlisted PEM labels and double-space labels fail closed.
    for bad_label in ("PASSWORD", "RSA PRIVATE  KEY", "TRUSTED CERTIFICATE", "EC PUBLIC KEY"):
        unknown = _pem(bad_label, not_der)
        with pytest.raises(ValueError, match="PEM block label"):
            project_approval_params(_ctx({"u": unknown}))

    # 10. Truncated OpenSSH, encrypted OpenSSH with 0 rounds / empty salt, and corrupt PKCS#8 fail.
    ssh_trunc = base64.b64encode(b"openssh-key-v1\x00junk-bytes").decode("ascii")
    with pytest.raises(ValueError, match="unreadable PEM private key"):
        project_approval_params(_ctx({"k": _pem("OPENSSH PRIVATE KEY", ssh_trunc)}))
    # Valid outer encrypted OpenSSH structure but invalid bcrypt params (empty salt / 0 rounds).
    ssh_pub_raw = (
        ed25519.Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    )
    pub_wire = base64.b64decode(ssh_pub_raw.split()[1])

    def _ssh_s(b: bytes) -> bytes:
        return len(b).to_bytes(4, "big") + b

    for bad_salt, bad_rounds in ((b"", 16), (b"\x01" * 16, 0)):
        kdf_opts = _ssh_s(bad_salt) + bad_rounds.to_bytes(4, "big")
        bad_ssh_der = (
            b"openssh-key-v1\x00"
            + _ssh_s(b"aes256-ctr")
            + _ssh_s(b"bcrypt")
            + _ssh_s(kdf_opts)
            + (1).to_bytes(4, "big")
            + _ssh_s(pub_wire)
            + _ssh_s(b"\x22" * 64)
        )
        bad_ssh_pem = _pem("OPENSSH PRIVATE KEY", base64.b64encode(bad_ssh_der).decode("ascii"))
        with pytest.raises(ValueError, match="unreadable PEM private key"):
            project_approval_params(_ctx({"k": bad_ssh_pem}))
    with pytest.raises(ValueError, match="unreadable PEM private key"):
        project_approval_params(_ctx({"k": _pem("ENCRYPTED PRIVATE KEY", not_der)}))

    # 11. RFC 1421 encrypted-header negatives all fail closed.
    valid_16b_b64 = base64.b64encode(b"\x11" * 16).decode("ascii")
    short_4b_b64 = base64.b64encode(b"\x11" * 4).decode("ascii")
    valid_dek = "DEK-Info: AES-256-CBC,00112233445566778899AABBCCDDEEFF"
    bad_header_cases = [
        # Missing DEK-Info
        _pem("RSA PRIVATE KEY", valid_16b_b64, headers=("Proc-Type: 4,ENCRYPTED",)),
        # Duplicate Proc-Type header
        _pem(
            "RSA PRIVATE KEY",
            valid_16b_b64,
            headers=("Proc-Type: 4,ENCRYPTED", "Proc-Type: 4,ENCRYPTED", valid_dek),
        ),
        # Non-ENCRYPTED Proc-Type (substring bypass attempt)
        _pem("RSA PRIVATE KEY", valid_16b_b64, headers=("Proc-Type: 4,UNENCRYPTED", valid_dek)),
        # Unknown cipher in DEK-Info
        _pem(
            "RSA PRIVATE KEY",
            valid_16b_b64,
            headers=(
                "Proc-Type: 4,ENCRYPTED",
                "DEK-Info: BOGUS-CIPHER,00112233445566778899AABBCCDDEEFF",
            ),
        ),
        # Wrong IV length for AES-256-CBC
        _pem(
            "RSA PRIVATE KEY",
            valid_16b_b64,
            headers=("Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-256-CBC,00112233"),
        ),
        # Non-hex IV of correct length
        _pem(
            "RSA PRIVATE KEY",
            valid_16b_b64,
            headers=(
                "Proc-Type: 4,ENCRYPTED",
                "DEK-Info: AES-256-CBC,ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ",
            ),
        ),
        # Non-block-aligned ciphertext body
        _pem("RSA PRIVATE KEY", short_4b_b64, headers=("Proc-Type: 4,ENCRYPTED", valid_dek)),
        # Extra header forbidden
        _pem(
            "RSA PRIVATE KEY",
            valid_16b_b64,
            headers=("Proc-Type: 4,ENCRYPTED", valid_dek, "X-Extra: anything"),
        ),
        # Headers forbidden on PKCS#8 PRIVATE KEY, ENCRYPTED PRIVATE KEY, and OPENSSH PRIVATE KEY
        _pem("PRIVATE KEY", valid_16b_b64, headers=("Proc-Type: 4,ENCRYPTED", valid_dek)),
        _pem("ENCRYPTED PRIVATE KEY", valid_16b_b64, headers=("Proc-Type: 4,ENCRYPTED", valid_dek)),
        _pem("OPENSSH PRIVATE KEY", valid_16b_b64, headers=("Proc-Type: 4,ENCRYPTED", valid_dek)),
    ]
    for bad_hdr_pem in bad_header_cases:
        with pytest.raises(ValueError, match=r"unreadable PEM private key|non-base64"):
            project_approval_params(_ctx({"k": bad_hdr_pem}))


@pytest.mark.slow_runner_tolerant
def test_pem_parser_is_linear_time_on_repeated_unclosed_markers() -> None:
    """No O(N^2) ReDoS backtracking on repeated unclosed BEGIN markers or huge bodies."""
    from tests._time_limits import check_time_limit

    open_cert = f"{_DASH5}BEGIN CERTIFICATE{_DASH5}\n"
    adversarial = open_cert * 1500
    t0 = time.monotonic()
    with pytest.raises(ValueError):
        project_approval_params(_ctx({"p": adversarial}))
    elapsed = time.monotonic() - t0
    check_time_limit(elapsed, 5.0, f"PEM rejection took {elapsed:.3f}s (expected linear time)")

    # Single open BEGIN followed by 20k short lines within MAX_PEM_BYTES also stays O(N).
    long_unclosed = open_cert + ("AA\n" * 20_000)
    t1 = time.monotonic()
    with pytest.raises(ValueError, match="unclosed PEM block"):
        project_approval_params(_ctx({"p": long_unclosed}))
    elapsed2 = time.monotonic() - t1
    check_time_limit(
        elapsed2, 5.0, f"Unclosed PEM rejection took {elapsed2:.3f}s (expected linear time)"
    )


def test_bad_inputs_non_mapping_params_and_bare_string_secret_fields() -> None:
    with pytest.raises(TypeError, match=r"ctx\.params must be a mapping"):
        project_approval_params(_ctx(["not", "a", "dict"]))

    with pytest.raises(TypeError, match="secret_fields"):
        project_approval_params(_ctx({"pin": 1234}), secret_fields="pin")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="secret_fields"):
        project_approval_params(_ctx({"pin": 1234}), secret_fields=b"pin")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="non-empty string"):
        project_approval_params(_ctx({"pin": 1234}), secret_fields=("",))

    with pytest.raises(ValueError):
        project_approval_params(_ctx({"bad_float": float("nan")}))

    # Non-finite floats fail closed even when hidden by secret_fields or a secret key name.
    with pytest.raises(ValueError, match="non-finite float"):
        project_approval_params(_ctx({"pin": float("nan")}), secret_fields=("pin",))
    with pytest.raises(ValueError, match="non-finite float"):
        project_approval_params(_ctx({"password": float("inf")}))

    # Non-string keys (prevents 1/"1" collision), bytes, sets, and custom objects fail closed.
    with pytest.raises(TypeError, match="mapping keys must be strings"):
        project_approval_params(_ctx({1: "a", "1": "b"}))
    with pytest.raises(TypeError, match="unsupported param value type"):
        project_approval_params(_ctx({"raw": b"secret-bytes"}))
    with pytest.raises(TypeError, match="unsupported param value type"):
        project_approval_params(_ctx({"tags": {"a", "b"}}))

    # PEM markers in mapping keys fail closed before redaction/hashing.
    _k, _c, _cert_pem, key_pem = _make_key_and_cert(cn="key-in-map-key.example.test")
    with pytest.raises(ValueError, match="PEM markers are not permitted in parameter keys"):
        project_approval_params(_ctx({key_pem: "value"}))

    # Deeply nested structures fail closed cleanly without RecursionError.
    deep: Any = "leaf"
    for _ in range(70):
        deep = {"n": deep}
    with pytest.raises(ValueError, match="nesting depth"):
        project_approval_params(_ctx(deep))


def test_digest_stability_and_secret_invariance() -> None:
    a = project_approval_params(_ctx({"b": 2, "a": 1, "password": "secret-one"}))
    b = project_approval_params(_ctx({"a": 1, "b": 2, "password": "secret-two"}))
    c = project_approval_params(_ctx({"a": 1, "b": 3, "password": "secret-one"}))
    assert a["params_digest"] == b["params_digest"]
    assert a["params"] == b["params"]
    assert a["params_digest"] != c["params_digest"]


def test_tenant_redaction_policy_is_tenant_isolated() -> None:
    """A custom redaction rule registered for tenant A must not apply to tenant B."""
    policy = RedactionPolicy(
        id="tenant-a-custom",
        version=1,
        rules=(
            RedactionRule(
                name="tenant_a_hide_ipv4",
                pattern="ipv4",
                action="mask",
                reason="tenant A masks IPv4 addresses on approval cards",
            ),
        ),
    )
    register_policy(policy, tenant=str(_TENANT_A))
    try:
        res_a = project_approval_params(_ctx({"note": "host 10.20.30.40"}, tenant_id=_TENANT_A))
        res_b = project_approval_params(_ctx({"note": "host 10.20.30.40"}, tenant_id=_TENANT_B))
        assert "10.20.30.40" not in res_a["params"]["note"]
        assert "10.20.30.40" in res_b["params"]["note"]
    finally:
        clear_overrides()


@pytest.mark.asyncio
async def test_build_proposed_effect_fails_closed_on_unreadable_pem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op_id = "demo.pem.preview.test"

    async def _builder(ctx: PreviewContext) -> dict[str, Any]:
        return project_approval_params(ctx)

    monkeypatch.setitem(_PREVIEW_BUILDERS, op_id, _builder)
    bad_cert = _pem("CERTIFICATE", f"not-valid-{_CANARY}!!!")
    effect = await build_proposed_effect(_ctx({"cert": bad_cert}, op_id=op_id))
    assert effect is not None
    assert effect.get("preview_unavailable") is True
    assert _CANARY not in json.dumps(effect)

    # TypeError (e.g. bare-string secret_fields) also fails closed via build_proposed_effect.
    async def _bad_builder(ctx: PreviewContext) -> dict[str, Any]:
        return project_approval_params(ctx, secret_fields="pin")  # type: ignore[arg-type]

    monkeypatch.setitem(_PREVIEW_BUILDERS, "demo.bad.type.test", _bad_builder)
    effect2 = await build_proposed_effect(_ctx({"pin": 1234}, op_id="demo.bad.type.test"))
    assert effect2 is not None
    assert effect2.get("preview_unavailable") is True
