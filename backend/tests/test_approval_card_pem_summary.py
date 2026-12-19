# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approval card shows a PEM certificate as a summary, not as raw text.

* A text that holds only PEM certificates shows ``count`` and, for each of
  them, subject, issuer, not-before and not-after dates, names, CA flag and
  SHA-256 fingerprint.
* A text with a PEM marker that is not only readable certificates shows
  only a reason and its length: a private key, a block with no end line,
  bad base64, other text around a certificate, too many certificates, or a
  text over the size cap.
* A text with no PEM marker, and every value that is not text, stays as it
  is. A private key in its own param stays hidden.
* The call keeps the full text; only the card changes.
* The agent's read of a stored request with its builder switch off shows the
  same summary.
* Two tenants: each card shows the fingerprint of its own call only.
* A secret in a certificate field (a name, the subject or the issuer) is
  hidden on both the card a person reads and the agent's read.
"""

from __future__ import annotations

import datetime
import ipaddress
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.operations import _preview
from meho_backplane.operations._preview import (
    PreviewContext,
    build_proposed_effect,
    proposed_effect_for_agent,
)
from meho_backplane.operations.pem_card import (
    MAX_CERTS,
    MAX_PEM_BYTES,
    summarize_pem_certificates,
    with_pem_certificates_summarized,
)

_OP = "acme.trust.set"
_TENANT_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
_MADE_UP_SECRET = "pem-card-made-up-secret-7Qx"
# Built from parts so the secret scanners do not read a test line as a key.
_KEY_WORDS = "PRIVATE" + " KEY"


@dataclass
class _FakeDescriptor:
    op_id: str


class _FakeTarget:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.name = "trust-target"


def _operator(tenant: uuid.UUID = _TENANT_A) -> Operator:
    return Operator(
        sub="op-pem-card",
        name="PEM Card Test",
        email=None,
        raw_jwt="op.pem.jwt",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
    )


def _cert(
    name: str,
    *,
    issuer: str | None = None,
    sans: list[x509.GeneralName] | None = None,
    is_ca: bool | None = None,
) -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    start = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer or name)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=365))
    )
    if sans is not None:
        builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    if is_ca is not None:
        builder = builder.add_extension(
            x509.BasicConstraints(ca=is_ca, path_length=None), critical=True
        )
    return builder.sign(key, hashes.SHA256())


def _pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _sha256(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex(":").upper()


def _base64_body(pem: str) -> str:
    return "".join(pem.splitlines()[1:-1])


def _ctx(params: dict[str, Any], *, tenant: uuid.UUID = _TENANT_A) -> PreviewContext:
    return PreviewContext(
        descriptor=_FakeDescriptor(op_id=_OP),  # type: ignore[arg-type]
        connector_instance=None,
        operator=_operator(tenant),
        target=_FakeTarget(),
        connector_id="acme-1.x",
        params=params,
    )


def _unreadable(text: str, reason: str) -> dict[str, Any]:
    return {"readable": False, "reason": reason, "text_length": len(text)}


def _block(body: str) -> str:
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


def test_one_certificate_shows_every_field_a_person_checks() -> None:
    cert = _cert("Example Root CA")
    assert summarize_pem_certificates(_pem(cert)) == {
        "count": 1,
        "certificates": [
            {
                "subject": "CN=Example Root CA",
                "issuer": "CN=Example Root CA",
                "not_before": "2026-01-01T00:00:00+00:00",
                "not_after": "2027-01-01T00:00:00+00:00",
                "sans": [],
                "is_ca": False,
                "sha256": _sha256(cert),
            }
        ],
    }


def test_names_and_the_ca_flag_show_on_the_card() -> None:
    sans: list[x509.GeneralName] = [
        x509.DNSName("vc.example.test"),
        x509.IPAddress(ipaddress.ip_address("192.0.2.10")),
        x509.RFC822Name("ops@example.test"),
        x509.UniformResourceIdentifier("https://vc.example.test/"),
    ]
    ca = _cert("Example Root CA", is_ca=True)
    leaf = _cert("vc.example.test", issuer="Example Root CA", sans=sans, is_ca=False)
    summary = summarize_pem_certificates(_pem(leaf) + _pem(ca))
    assert summary is not None
    first, second = summary["certificates"]
    assert first["sans"] == [
        "DNS:vc.example.test",
        "IP:192.0.2.10",
        "email:ops@example.test",
        "URI:https://vc.example.test/",
    ]
    assert first["is_ca"] is False
    assert second["is_ca"] is True
    assert second["sans"] == []


def test_a_chain_up_to_the_cap_shows_every_certificate() -> None:
    certs = [_cert(f"Example CA {n}", issuer="Example Root CA") for n in range(MAX_CERTS)]
    summary = summarize_pem_certificates("\n".join(_pem(cert) for cert in certs))
    assert summary is not None
    assert summary["count"] == MAX_CERTS
    assert [item["sha256"] for item in summary["certificates"]] == [_sha256(cert) for cert in certs]


def test_a_chain_past_the_cap_shows_only_a_reason_and_its_length() -> None:
    text = "".join(_pem(_cert(f"Example CA {n}")) for n in range(MAX_CERTS + 1))
    summary = summarize_pem_certificates(text)
    assert summary == _unreadable(text, "too_many_certificates")
    assert "certificates" not in summary


def test_a_bad_block_after_the_eighth_hides_the_whole_chain() -> None:
    good = [_pem(_cert(f"Example CA {n}")) for n in range(9)]
    text = "".join(good) + _block("bm90IGEgY2VydA==")
    assert summarize_pem_certificates(text) == _unreadable(text, "unreadable")


def test_a_text_over_the_size_cap_shows_only_a_reason_and_its_length() -> None:
    text = _pem(_cert("Example Root CA")) + " " * MAX_PEM_BYTES
    assert summarize_pem_certificates(text) == _unreadable(text, "too_large")


def test_a_text_at_the_size_cap_is_still_read() -> None:
    pem = _pem(_cert("Example Root CA"))
    text = pem + " " * (MAX_PEM_BYTES - len(pem))
    summary = summarize_pem_certificates(text)
    assert summary is not None
    assert summary["count"] == 1


def test_the_size_cap_counts_bytes_not_characters() -> None:
    # U+2003 (a wide space) is one character but three UTF-8 bytes.
    pem = _pem(_cert("Example Root CA"))
    wide = "\u2003" * ((MAX_PEM_BYTES - len(pem)) // 3 + 1)
    text = pem + wide
    assert len(text) <= MAX_PEM_BYTES < len(text.encode("utf-8"))
    assert summarize_pem_certificates(text) == _unreadable(text, "too_large")


def test_wide_spaces_up_to_the_byte_cap_are_still_read() -> None:
    pem = _pem(_cert("Example Root CA"))
    text = pem + "\u2003" * ((MAX_PEM_BYTES - len(pem)) // 3)
    assert len(text.encode("utf-8")) <= MAX_PEM_BYTES
    summary = summarize_pem_certificates(text)
    assert summary is not None
    assert summary["count"] == 1


def test_a_lone_surrogate_in_a_marked_text_shows_only_a_reason_and_its_length() -> None:
    text = _pem(_cert("Example Root CA")) + "\ud800"
    assert summarize_pem_certificates(text) == _unreadable(text, "not_only_certificates")


@pytest.mark.parametrize(
    "body",
    ["bm90IGEgY2VydGlmaWNhdGU=", "", "AAAA" * 40, "AAA", "AA!A", "QUFBé"],
    ids=["not-der", "empty-block", "zero-bytes", "bad-padding", "bad-char", "not-ascii"],
)
def test_an_unreadable_certificate_shows_only_a_reason_and_its_length(body: str) -> None:
    text = _block(body)
    assert summarize_pem_certificates(text) == _unreadable(text, "unreadable")


def test_one_unreadable_block_in_a_chain_shows_no_part_of_the_text() -> None:
    good = _pem(_cert("Example Root CA"))
    text = good + _block("bm90IGEgY2VydA==")
    assert summarize_pem_certificates(text) == _unreadable(text, "unreadable")


def test_a_key_block_inside_a_certificate_block_shows_no_part_of_the_text() -> None:
    pem = _pem(_cert("Example Root CA"))
    inner = f"-----BEGIN {_KEY_WORDS}-----\n{_MADE_UP_SECRET}\n-----END {_KEY_WORDS}-----"
    lines = pem.splitlines()
    text = "\n".join([lines[0], inner, *lines[1:]]) + "\n"
    summary = summarize_pem_certificates(text)
    assert summary == _unreadable(text, "unreadable")
    assert _MADE_UP_SECRET not in str(summary)


@pytest.mark.parametrize(
    "text",
    [
        "-----BEGIN CERTIFICATE-----\nAAAA",
        "-----BEGIN CERTIFICATE-----\n" * 500,
        "-----END CERTIFICATE-----",
        f"-----BEGIN {_KEY_WORDS}-----\n{_MADE_UP_SECRET}\n-----END {_KEY_WORDS}-----",
        "-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n-----END CERTIFICATE REQUEST-----",
    ],
    ids=["no-end", "begin-spam", "only-end", "private-key", "other-block"],
)
def test_a_marked_text_that_is_not_only_certificates_shows_only_its_length(text: str) -> None:
    summary = summarize_pem_certificates(text)
    assert summary == _unreadable(text, "not_only_certificates")
    assert _MADE_UP_SECRET not in str(summary)


@pytest.mark.parametrize(
    "extra",
    [
        lambda pem: f"server.name = example.test\nca = {pem}",
        lambda pem: f"{pem}password = {_MADE_UP_SECRET}\n",
        lambda pem: f"{pem}-----BEGIN {_KEY_WORDS}-----\n{_MADE_UP_SECRET}\n",
    ],
    ids=["text-before", "text-after", "key-after"],
)
def test_other_text_around_a_certificate_shows_only_its_length(
    extra: Callable[[str], str],
) -> None:
    text = extra(_pem(_cert("Example Root CA")))
    shown = with_pem_certificates_summarized({"config": text})
    assert shown == {"config": _unreadable(text, "not_only_certificates")}
    assert _MADE_UP_SECRET not in str(shown)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "plain text", "a line ----- with dashes", "BEGIN CERTIFICATE"],
    ids=["empty", "blank", "plain", "dashes", "no-marker"],
)
def test_a_text_with_no_pem_marker_is_not_summarized(text: str) -> None:
    assert summarize_pem_certificates(text) is None
    assert with_pem_certificates_summarized({"value": text}) == {"value": text}


def test_values_that_are_not_text_stay_and_nested_texts_are_summarized() -> None:
    cert = _cert("Example Root CA")
    value = {
        "count": 3,
        "enabled": True,
        "nothing": None,
        "ratio": 0.5,
        "chain": [_pem(cert), "plain"],
        "nested": {"ca": (_pem(cert),)},
    }
    shown = with_pem_certificates_summarized(value)
    assert shown["count"] == 3
    assert shown["enabled"] is True
    assert shown["nothing"] is None
    assert shown["ratio"] == 0.5
    assert shown["chain"][0]["certificates"][0]["sha256"] == _sha256(cert)
    assert shown["chain"][1] == "plain"
    assert shown["nested"]["ca"][0]["count"] == 1
    assert isinstance(value["chain"][0], str)


@pytest.mark.asyncio
async def test_the_card_shows_the_summary_and_the_call_keeps_the_full_text() -> None:
    cert = _cert("Example Root CA")
    pem = _pem(cert)
    params = {"name": "lab-trust", "root_ca_certificate": pem}
    effect = await build_proposed_effect(_ctx(params))
    assert effect is not None
    echo = effect["params_echo"]
    assert echo["name"] == "lab-trust"
    assert echo["root_ca_certificate"]["certificates"][0]["sha256"] == _sha256(cert)
    assert _base64_body(pem)[:40] not in str(effect)
    assert params["root_ca_certificate"] == pem


@pytest.mark.asyncio
async def test_a_private_key_next_to_a_certificate_stays_hidden() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    params = {
        "certificate": _pem(_cert("Example Server")),
        "private_key": key_pem,
        "password": _MADE_UP_SECRET,
    }
    effect = await build_proposed_effect(_ctx(params))
    assert effect is not None
    shown = str(effect)
    assert _base64_body(key_pem)[:40] not in shown
    assert _MADE_UP_SECRET not in shown
    assert effect["params_echo"]["certificate"]["count"] == 1


@pytest.mark.asyncio
async def test_each_tenant_card_shows_only_its_own_certificate() -> None:
    cert_a = _cert("Example Root CA")
    cert_b = _cert("Example Root CA")
    effect_a = await build_proposed_effect(_ctx({"ca": _pem(cert_a)}, tenant=_TENANT_A))
    effect_b = await build_proposed_effect(_ctx({"ca": _pem(cert_b)}, tenant=_TENANT_B))
    assert effect_a is not None and effect_b is not None
    assert effect_a["params_echo"]["ca"]["certificates"][0]["sha256"] == _sha256(cert_a)
    assert effect_b["params_echo"]["ca"]["certificates"][0]["sha256"] == _sha256(cert_b)
    assert _sha256(cert_b) not in str(effect_a)


def test_the_agent_read_with_the_builder_switch_off_shows_the_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert = _cert("Example Root CA")
    monkeypatch.setitem(_preview._PREVIEW_BUILDER_SWITCHES, _OP, lambda: False)
    shown = proposed_effect_for_agent(
        _OP,
        {"op_class": "write", "preview": {"diff": "x"}},
        params={"ca": _pem(cert)},
        connector_id="acme-1.x",
        tenant=str(_TENANT_A),
    )
    assert shown is not None
    assert shown["params_echo"]["ca"]["certificates"][0]["sha256"] == _sha256(cert)
    assert "preview" not in shown


def _cert_with_secrets() -> x509.Certificate:
    return _cert(
        f"password={_MADE_UP_SECRET}",
        issuer=f"token={_MADE_UP_SECRET}",
        sans=[x509.UniformResourceIdentifier(f"https://user:{_MADE_UP_SECRET}@example.test/")],
    )


@pytest.mark.asyncio
async def test_a_secret_in_a_certificate_field_stays_hidden_on_the_card() -> None:
    cert = _cert_with_secrets()
    effect = await build_proposed_effect(_ctx({"ca": _pem(cert)}))
    assert effect is not None
    assert _MADE_UP_SECRET not in str(effect)
    shown = effect["params_echo"]["ca"]["certificates"][0]
    assert shown["sha256"] == _sha256(cert)
    assert shown["sans"][0].endswith("@example.test/")


def test_a_secret_in_a_certificate_field_stays_hidden_on_the_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert = _cert_with_secrets()
    monkeypatch.setitem(_preview._PREVIEW_BUILDER_SWITCHES, _OP, lambda: False)
    shown = proposed_effect_for_agent(
        _OP,
        {"op_class": "write", "preview": {"diff": "x"}},
        params={"ca": _pem(cert)},
        connector_id="acme-1.x",
        tenant=str(_TENANT_A),
    )
    assert shown is not None
    assert _MADE_UP_SECRET not in str(shown)
    assert shown["params_echo"]["ca"]["certificates"][0]["sha256"] == _sha256(cert)
