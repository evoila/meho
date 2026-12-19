# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approval card shows a PEM certificate as a short summary, not as raw text.

A person cannot check a raw PEM block by eye: two different certificates
look the same. So the params echo of a card
(:func:`~meho_backplane.operations._preview._generic_params_echo`) shows a
text that holds only PEM certificates as:

* ``count``: how many certificates the text holds;
* ``certificates``: for each of them the subject, the issuer, the
  not-before and not-after dates, the names it is valid for (``sans``),
  whether it may sign other certificates (``is_ca``) and the SHA-256
  fingerprint, which a person can compare with the one the vendor shows.

A text with a PEM marker (``-----BEGIN `` or ``-----END ``) that is not
only readable certificates shows only ``readable: false``, a ``reason`` and
``text_length``, never the text. That covers a private key block, a block
with no end line, bad base64, any other text around the certificates, more
than :data:`MAX_CERTS` certificates and a text longer than
:data:`MAX_PEM_BYTES`. A text with no PEM marker stays as it is. The call
itself still sends the full text.
"""

from __future__ import annotations

import base64
import binascii
import string
from collections.abc import Mapping, Sequence
from typing import Any, Final

from cryptography import x509
from cryptography.hazmat.primitives import hashes

__all__ = [
    "MAX_CERTS",
    "MAX_PEM_BYTES",
    "summarize_pem_certificates",
    "with_pem_certificates_summarized",
]

MAX_CERTS: Final = 16
MAX_PEM_BYTES: Final = 64 * 1024

_MARKERS: Final = ("-----BEGIN ", "-----END ")
_BEGIN: Final = "-----BEGIN CERTIFICATE-----"
_END: Final = "-----END CERTIFICATE-----"
_BASE64: Final = frozenset(string.ascii_letters + string.digits + "+/=")


class _UnreadableError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _blocks(text: str) -> list[bytes]:
    """The DER bytes of each certificate block, in one pass over *text*.

    Raises :class:`_UnreadableError` on anything but whitespace and certificate
    blocks, on a block with no end line or with bad base64, and on more
    than :data:`MAX_CERTS` blocks.
    """
    found: list[bytes] = []
    pos, size = 0, len(text)
    while True:
        while pos < size and text[pos].isspace():
            pos += 1
        if pos == size:
            return found
        if not text.startswith(_BEGIN, pos):
            raise _UnreadableError("not_only_certificates")
        start = pos + len(_BEGIN)
        end = text.find(_END, start)
        if end == -1:
            raise _UnreadableError("not_only_certificates")
        if len(found) == MAX_CERTS:
            raise _UnreadableError("too_many_certificates")
        body = "".join(text[start:end].split())
        if not body or not set(body) <= _BASE64:
            raise _UnreadableError("unreadable")
        try:
            found.append(base64.b64decode(body, validate=True))
        except binascii.Error as exc:
            raise _UnreadableError("unreadable") from exc
        pos = end + len(_END)


def _san_text(name: x509.GeneralName) -> str:
    if isinstance(name, x509.DNSName):
        return f"DNS:{name.value}"
    if isinstance(name, x509.IPAddress):
        return f"IP:{name.value}"
    if isinstance(name, x509.RFC822Name):
        return f"email:{name.value}"
    if isinstance(name, x509.UniformResourceIdentifier):
        return f"URI:{name.value}"
    if isinstance(name, x509.DirectoryName):
        return f"DirName:{name.value.rfc4514_string()}"
    if isinstance(name, x509.RegisteredID):
        return f"RID:{name.value.dotted_string}"
    if isinstance(name, x509.OtherName):
        return f"othername:{name.type_id.dotted_string}"
    return type(name).__name__


def _one(der: bytes) -> dict[str, Any]:
    cert = x509.load_der_x509_certificate(der)
    try:
        sans = list(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
    except x509.ExtensionNotFound:
        sans = []
    try:
        is_ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        is_ca = False
    return {
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "not_before": cert.not_valid_before_utc.isoformat(),
        "not_after": cert.not_valid_after_utc.isoformat(),
        "sans": [_san_text(name) for name in sans],
        "is_ca": is_ca,
        "sha256": cert.fingerprint(hashes.SHA256()).hex(":").upper(),
    }


def _unreadable(text: str, reason: str) -> dict[str, Any]:
    return {"readable": False, "reason": reason, "text_length": len(text)}


def summarize_pem_certificates(text: str) -> dict[str, Any] | None:
    """The card summary of *text*, or ``None`` when *text* has no PEM marker."""
    if not any(marker in text for marker in _MARKERS):
        return None
    # Valid PEM is ASCII, so a text with more characters than the cap has
    # more bytes too; a shorter text with other characters fails the scan.
    if len(text) > MAX_PEM_BYTES:
        return _unreadable(text, "too_large")
    try:
        blocks = _blocks(text)
        return {"count": len(blocks), "certificates": [_one(der) for der in blocks]}
    except _UnreadableError as exc:
        return _unreadable(text, exc.reason)
    except Exception:  # fail closed: a certificate MEHO cannot parse shows only the length
        return _unreadable(text, "unreadable")


def with_pem_certificates_summarized(value: Any) -> Any:
    """Return *value* with each text that has a PEM marker summarized.

    Walks mappings and sequences other than text. Keys stay as they are.
    The input is never changed; a new structure is returned.
    """
    if isinstance(value, str):
        summary = summarize_pem_certificates(value)
        return value if summary is None else summary
    if isinstance(value, Mapping):
        return {key: with_pem_certificates_summarized(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [with_pem_certificates_summarized(item) for item in value]
    return value
