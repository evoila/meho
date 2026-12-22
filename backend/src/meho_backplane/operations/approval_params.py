# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Complete non-secret approval-card parameter projection with canonical digest.

A preview builder that hand-picks a few params can leave out another param the
call still sends, so an approver approves an incomplete picture of the call.
:func:`project_approval_params` inverts that model: it keeps **every** param of
the call and transforms only what an approver must not see verbatim:

* Upfront strict JSON validation rejects non-mapping ``ctx.params``, non-string
  mapping keys (preventing key collisions), non-finite floats (even under
  secret keys), non-JSON types (``bytes``, ``set``, custom objects), excessive
  nesting depth, and PEM markers in mapping keys.
* Any key named in *secret_fields* (at any depth, any non-``None`` value type)
  becomes ``"***REDACTED***"``.
* Secret-named keys, name/value pairs, JSON/YAML secret text, tenant redaction
  rules, and URL/address credentials (including protocol-relative, schemeless,
  JSON-escaped, and dict-key URLs, preserving colliding keys via
  ``distinct_keys``) are redacted via the same core passes as the generic
  approval card echo.
* PEM strings are parsed strictly in linear ``O(N)`` time against an explicit
  allowlist of PEM labels, and every block's DER/PEM payload is parsed to match
  its declared label (defeating both marker-nesting and DER-level smuggling).
  Valid private keys project to ``"***REDACTED***"``; certificates project to
  fingerprint/subject/issuer/serial/validity/SANs/is_ca; ``X509 CRL`` blocks
  project to fingerprint/issuer/update dates/revoked count; public keys and
  CSRs project to ``pem_type`` and ``sha256``. Malformed, mismatched, unknown-
  label, nested, empty, or oversized PEM strings raise :class:`ValueError`
  without echoing input bytes so :func:`build_proposed_effect` fails closed as
  ``"preview unavailable"``.
* Returns ``{"params": ..., "params_digest": "sha256:..."}`` where
  ``params_digest`` is the SHA-256 hex digest of the canonical JSON of the
  final redacted projection (never covering raw secret values; approval-to-
  execution binding remains ``compute_audit_digest_hash``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import string
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from meho_backplane.operations._preview import (
    _PARAM_REDACTED,
    PreviewContext,
    _redact_echoed_params,
)
from meho_backplane.operations.pem_card import MAX_PEM_BYTES, _san_text
from meho_backplane.redaction.address_secret import hide_address_secrets
from meho_backplane.redaction.secret_text import hide_secret_text_leaves

__all__ = [
    "MAX_NESTING_DEPTH",
    "MAX_PEM_BLOCKS",
    "project_approval_params",
]

#: Maximum number of PEM blocks accepted in a single string leaf.
MAX_PEM_BLOCKS: Final[int] = 32
#: Maximum nesting depth accepted in a params tree.
MAX_NESTING_DEPTH: Final[int] = 64

_PEM_MARKERS: Final[tuple[str, str]] = ("-----BEGIN ", "-----END ")
_PEM_BEGIN_PREFIX: Final[str] = "-----BEGIN "
_PEM_END_PREFIX: Final[str] = "-----END "
_PEM_SUFFIX: Final[str] = "-----"
_PEM_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9][A-Z0-9 -]{0,62}[A-Z0-9]$|^[A-Z0-9]$")
_RFC1421_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}:[ \t]*.*$")
_BASE64_CHARS: Final[frozenset[str]] = frozenset(string.ascii_letters + string.digits + "+/=")
_HEX_CHARS: Final[frozenset[str]] = frozenset(string.hexdigits)

_LEGACY_ENCRYPTED_KEY_LABELS: Final[frozenset[str]] = frozenset(
    {
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "DSA PRIVATE KEY",
    }
)
#: RFC 1421 / Traditional OpenSSL ciphers mapped to ``(iv_bytes, block_size)``.
_LEGACY_PEM_CIPHERS: Final[dict[str, tuple[int, int]]] = {
    "AES-128-CBC": (16, 16),
    "AES-192-CBC": (16, 16),
    "AES-256-CBC": (16, 16),
    "DES-EDE3-CBC": (8, 8),
    "DES-CBC": (8, 8),
}
_PRIVATE_KEY_LABELS: Final[frozenset[str]] = _LEGACY_ENCRYPTED_KEY_LABELS | frozenset(
    {
        "PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
    }
)
_CERT_LABELS: Final[frozenset[str]] = frozenset({"CERTIFICATE", "X509 CERTIFICATE"})
_CRL_LABELS: Final[frozenset[str]] = frozenset({"X509 CRL"})
_PUBLIC_KEY_LABELS: Final[frozenset[str]] = frozenset({"PUBLIC KEY", "RSA PUBLIC KEY"})
_CSR_LABELS: Final[frozenset[str]] = frozenset({"CERTIFICATE REQUEST", "NEW CERTIFICATE REQUEST"})
_ALLOWED_PEM_LABELS: Final[frozenset[str]] = (
    _PRIVATE_KEY_LABELS | _CERT_LABELS | _CRL_LABELS | _PUBLIC_KEY_LABELS | _CSR_LABELS
)


def _has_pem_marker(text: str) -> bool:
    return any(marker in text for marker in _PEM_MARKERS)


def _decode_pem_body(lines: list[str], *, allow_headers: bool) -> tuple[bytes, list[str], str]:
    """Decode one PEM block's body lines into ``(der_bytes, headers, clean_b64)``.

    Rejects any nested ``-----BEGIN `` or ``-----END `` marker, empty bodies,
    and invalid base64. Never echoes input bytes in error messages.
    """
    for line in lines:
        if _has_pem_marker(line):
            raise ValueError("nested or mismatched PEM marker inside block")

    headers: list[str] = []
    body_lines = lines
    if allow_headers and lines and ":" in lines[0]:
        blank_idx = -1
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                blank_idx = idx
                break
            if not _RFC1421_HEADER_RE.match(stripped):
                raise ValueError("malformed PEM header line")
            headers.append(stripped)
        if blank_idx == -1:
            raise ValueError("PEM headers missing separating blank line")
        body_lines = lines[blank_idx + 1 :]

    joined = "".join("".join(line.split()) for line in body_lines)
    if not joined or not (set(joined) <= _BASE64_CHARS):
        raise ValueError("empty or non-base64 PEM body")
    try:
        der = base64.b64decode(joined, validate=True)
    except binascii.Error as exc:
        raise ValueError("invalid base64 in PEM block") from exc
    if not der:
        raise ValueError("empty PEM block body")
    return der, headers, joined


def _parse_pem_blocks(text: str) -> list[tuple[str, bytes, list[str], str]]:
    """Parse *text* into ``(label, der, headers, clean_b64)`` tuples in linear ``O(N)`` time.

    Requires strict ``-----BEGIN <LABEL>-----`` / ``-----END <LABEL>-----``
    boundaries on their own lines, an allowlisted label, only whitespace outside
    blocks, no nested markers, and valid non-empty base64 bodies. Raises
    :class:`ValueError` without echoing body bytes on any violation.
    """
    if len(text.encode("utf-8", "surrogatepass")) > MAX_PEM_BYTES:
        raise ValueError("PEM text exceeds maximum byte size")
    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized:
        raise ValueError("invalid carriage return in PEM text")

    lines = normalized.split("\n")
    blocks: list[tuple[str, bytes, list[str], str]] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue
        if not (line.startswith(_PEM_BEGIN_PREFIX) and line.endswith(_PEM_SUFFIX)):
            raise ValueError("unexpected non-PEM text around PEM block")
        label = line[len(_PEM_BEGIN_PREFIX) : -len(_PEM_SUFFIX)]
        if not _PEM_LABEL_RE.fullmatch(label) or "--" in label or "  " in label:
            raise ValueError("invalid PEM block label")
        if label not in _ALLOWED_PEM_LABELS:
            raise ValueError("unsupported PEM block label")
        if len(blocks) >= MAX_PEM_BLOCKS:
            raise ValueError("too many PEM blocks")

        expected_end = f"{_PEM_END_PREFIX}{label}{_PEM_SUFFIX}"
        idx += 1
        body_lines: list[str] = []
        closed = False
        while idx < total:
            current = lines[idx]
            if current == expected_end:
                closed = True
                idx += 1
                break
            if _has_pem_marker(current):
                raise ValueError("nested or mismatched PEM marker")
            body_lines.append(current)
            idx += 1

        if not closed:
            raise ValueError("unclosed PEM block")

        der, headers, clean_b64 = _decode_pem_body(
            body_lines,
            allow_headers=(label in _LEGACY_ENCRYPTED_KEY_LABELS),
        )
        blocks.append((label, der, headers, clean_b64))

    if not blocks:
        raise ValueError("no PEM blocks found")
    return blocks


def _reconstruct_pem(label: str, headers: list[str], clean_b64: str) -> bytes:
    wrapped = "\n".join(clean_b64[i : i + 64] for i in range(0, len(clean_b64), 64))
    header_part = ("\n".join(headers) + "\n\n") if headers else ""
    return f"-----BEGIN {label}-----\n{header_part}{wrapped}\n-----END {label}-----\n".encode(
        "ascii"
    )


def _is_x509_object(der: bytes) -> bool:
    for loader in (x509.load_der_x509_certificate, x509.load_der_x509_crl, x509.load_der_x509_csr):
        try:
            loader(der)
            return True
        except Exception:
            continue
    return False


def _verify_legacy_encrypted_headers(label: str, der: bytes, headers: list[str]) -> None:
    """Strictly check RFC 1421 ``Proc-Type`` and ``DEK-Info`` headers on legacy keys."""
    if label not in _LEGACY_ENCRYPTED_KEY_LABELS:
        raise ValueError("unreadable PEM private key")
    parsed: dict[str, str] = {}
    for hdr in headers:
        raw_name, raw_val = hdr.split(":", 1)
        key = raw_name.strip().lower()
        if key in parsed:
            raise ValueError("unreadable PEM private key")
        parsed[key] = raw_val.strip()
    if set(parsed) != {"proc-type", "dek-info"}:
        raise ValueError("unreadable PEM private key")
    if parsed["proc-type"] != "4,ENCRYPTED":
        raise ValueError("unreadable PEM private key")
    dek_parts = parsed["dek-info"].split(",")
    if len(dek_parts) != 2:
        raise ValueError("unreadable PEM private key")
    cipher, iv_hex = dek_parts
    cipher_spec = _LEGACY_PEM_CIPHERS.get(cipher)
    if cipher_spec is None:
        raise ValueError("unreadable PEM private key")
    iv_bytes, block_size = cipher_spec
    if len(iv_hex) != iv_bytes * 2 or not (set(iv_hex) <= _HEX_CHARS):
        raise ValueError("unreadable PEM private key")
    if len(der) < block_size or len(der) % block_size != 0:
        raise ValueError("unreadable PEM private key")


def _read_ssh_string(buf: memoryview) -> tuple[memoryview, memoryview]:
    if len(buf) < 4:
        raise ValueError("unreadable PEM private key")
    length = int.from_bytes(buf[:4], "big")
    rest = buf[4:]
    if len(rest) < length:
        raise ValueError("unreadable PEM private key")
    return rest[:length], rest[length:]


def _verify_openssh_kdf_params(der: bytes) -> None:
    """Reject encrypted OpenSSH keys with empty bcrypt salt or zero rounds."""
    magic = b"openssh-key-v1\x00"
    if not der.startswith(magic):
        raise ValueError("unreadable PEM private key")
    buf = memoryview(der)[len(magic) :]
    ciphername, buf = _read_ssh_string(buf)
    kdfname, buf = _read_ssh_string(buf)
    kdfoptions, _buf = _read_ssh_string(buf)
    if bytes(ciphername) == b"none" and bytes(kdfname) == b"none":
        return
    if bytes(kdfname) != b"bcrypt":
        raise ValueError("unreadable PEM private key")
    salt, kbuf = _read_ssh_string(kdfoptions)
    if len(salt) == 0 or len(kbuf) != 4:
        raise ValueError("unreadable PEM private key")
    rounds = int.from_bytes(kbuf, "big")
    if rounds < 1:
        raise ValueError("unreadable PEM private key")


def _verify_private_key_block(label: str, der: bytes, headers: list[str], clean_b64: str) -> None:
    """Verify that a ``PRIVATE KEY`` block actually encodes a private key, never a cert/CRL."""
    if _is_x509_object(der):
        raise ValueError("unreadable PEM private key")

    pem_bytes = _reconstruct_pem(label, headers, clean_b64)
    if label == "OPENSSH PRIVATE KEY":
        if headers:
            raise ValueError("unreadable PEM private key")
        try:
            serialization.load_ssh_private_key(
                pem_bytes,
                password=None,
                unsafe_skip_rsa_key_validation=True,
            )
        except TypeError:
            # Valid encrypted OpenSSH envelope; also verify non-empty salt and rounds >= 1.
            _verify_openssh_kdf_params(der)
            return
        except Exception as exc:
            raise ValueError("unreadable PEM private key") from exc
        return

    if headers:
        _verify_legacy_encrypted_headers(label, der, headers)
        try:
            serialization.load_pem_private_key(
                pem_bytes,
                password=None,
                unsafe_skip_rsa_key_validation=True,
            )
        except TypeError:
            return  # Valid RFC 1421 encrypted legacy key requiring a passphrase.
        except Exception as exc:
            raise ValueError("unreadable PEM private key") from exc
        raise ValueError("unreadable PEM private key")

    if label == "ENCRYPTED PRIVATE KEY":
        try:
            serialization.load_pem_private_key(
                pem_bytes,
                password=None,
                unsafe_skip_rsa_key_validation=True,
            )
        except TypeError:
            return  # Valid encrypted PKCS#8 key requiring a password.
        except Exception as exc:
            raise ValueError("unreadable PEM private key") from exc
        raise ValueError("unreadable PEM private key")

    try:
        serialization.load_pem_private_key(
            pem_bytes,
            password=None,
            unsafe_skip_rsa_key_validation=True,
        )
    except Exception as exc:
        raise ValueError("unreadable PEM private key") from exc


def _sha256_colon_hex(data: bytes) -> str:
    return hashlib.sha256(data).digest().hex(":").upper()


def _summarize_pem_block(label: str, der: bytes, headers: list[str], clean_b64: str) -> Any:
    if label in _PRIVATE_KEY_LABELS:
        _verify_private_key_block(label, der, headers, clean_b64)
        return _PARAM_REDACTED
    if label in _CERT_LABELS:
        try:
            cert = x509.load_der_x509_certificate(der)
        except Exception as exc:
            raise ValueError("unreadable PEM certificate") from exc
        try:
            sans = list(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
        except x509.ExtensionNotFound:
            sans = []
        try:
            is_ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        except x509.ExtensionNotFound:
            is_ca = False
        return {
            "pem_type": label,
            "sha256": cert.fingerprint(hashes.SHA256()).hex(":").upper(),
            "subject": cert.subject.rfc4514_string(),
            "issuer": cert.issuer.rfc4514_string(),
            "serial_number": format(cert.serial_number, "x"),
            "not_before": cert.not_valid_before_utc.isoformat(),
            "not_after": cert.not_valid_after_utc.isoformat(),
            "sans": [_san_text(name) for name in sans],
            "is_ca": is_ca,
        }
    if label in _CRL_LABELS:
        try:
            crl = x509.load_der_x509_crl(der)
        except Exception as exc:
            raise ValueError("unreadable PEM X509 CRL") from exc
        next_update = crl.next_update_utc
        return {
            "pem_type": label,
            "sha256": _sha256_colon_hex(der),
            "issuer": crl.issuer.rfc4514_string(),
            "last_update": crl.last_update_utc.isoformat(),
            "next_update": next_update.isoformat() if next_update is not None else None,
            "revoked_count": len(crl),
        }
    if label in _PUBLIC_KEY_LABELS:
        try:
            serialization.load_pem_public_key(_reconstruct_pem(label, [], clean_b64))
        except Exception as exc:
            raise ValueError("unreadable PEM public key") from exc
        return {
            "pem_type": label,
            "sha256": _sha256_colon_hex(der),
        }
    if label in _CSR_LABELS:
        try:
            x509.load_der_x509_csr(der)
        except Exception as exc:
            raise ValueError("unreadable PEM certificate request") from exc
        return {
            "pem_type": label,
            "sha256": _sha256_colon_hex(der),
        }
    raise ValueError("unsupported PEM block label")


def _validate_json_tree(node: Any, *, depth: int = 0) -> None:
    """Validate that *node* is strictly JSON-shaped before any masking or normalization."""
    if depth > MAX_NESTING_DEPTH:
        raise ValueError("params nesting depth exceeds maximum")
    if node is None or isinstance(node, (bool, int, str)):
        return
    if isinstance(node, float):
        if not math.isfinite(node):
            raise ValueError("non-finite float in params")
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            if not isinstance(key, str):
                raise TypeError("params mapping keys must be strings")
            if _has_pem_marker(key):
                raise ValueError("PEM markers are not permitted in parameter keys")
            _validate_json_tree(value, depth=depth + 1)
        return
    if isinstance(node, (list, tuple)):
        for item in node:
            _validate_json_tree(item, depth=depth + 1)
        return
    raise TypeError(f"unsupported param value type: {type(node).__name__}")


def _transform_pem_and_secret_fields(node: Any, *, secret_fields: frozenset[str]) -> Any:
    """Validate/summarize PEM leaves and mask explicit *secret_fields* without mutating input.

    PEM validation runs on every string leaf (even inside a masked key) so a
    smuggled certificate inside a malformed or mislabelled ``PRIVATE KEY`` block
    always raises :class:`ValueError` instead of being silently hidden.
    """
    if isinstance(node, str):
        if not _has_pem_marker(node):
            return node
        blocks = _parse_pem_blocks(node)
        summaries = [
            _summarize_pem_block(label, der, headers, clean_b64)
            for label, der, headers, clean_b64 in blocks
        ]
        return summaries[0] if len(summaries) == 1 else {"pem_blocks": summaries}
    if isinstance(node, Mapping):
        out: dict[Any, Any] = {}
        for key, value in node.items():
            projected = _transform_pem_and_secret_fields(value, secret_fields=secret_fields)
            if isinstance(key, str) and key in secret_fields and value is not None:
                out[key] = _PARAM_REDACTED
            else:
                out[key] = projected
        return out
    if isinstance(node, Sequence) and not isinstance(node, (bytes, bytearray)):
        return [
            _transform_pem_and_secret_fields(item, secret_fields=secret_fields) for item in node
        ]
    return node


def _normalize_secret_fields(secret_fields: Iterable[str]) -> frozenset[str]:
    if isinstance(secret_fields, (str, bytes, bytearray)):
        raise TypeError("secret_fields must be an iterable of field names, not a string or bytes")
    names: set[str] = set()
    for item in secret_fields:
        if not isinstance(item, str) or not item:
            raise TypeError("each entry in secret_fields must be a non-empty string")
        names.add(item)
    return frozenset(names)


def project_approval_params(
    ctx: PreviewContext,
    *,
    secret_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """Project all non-secret params of *ctx* and bind them with a canonical SHA-256 digest.

    Parameters
    ----------
    ctx:
        The :class:`PreviewContext` handed to a preview builder.
    secret_fields:
        Additional parameter key names (at any depth) whose values must always
        be replaced with ``"***REDACTED***"``, regardless of value type. Must
        be an iterable of non-empty strings (never a bare string or bytes).

    Returns
    -------
    dict[str, Any]
        ``{"params": <projected dict>, "params_digest": "sha256:<hex>"}``.
    """
    if not isinstance(ctx.params, Mapping):
        raise TypeError("ctx.params must be a mapping")
    explicit_secrets = _normalize_secret_fields(secret_fields)
    _validate_json_tree(ctx.params)

    # Step 1: validate/summarize all PEM blocks strictly and mask explicit secret_fields.
    transformed = _transform_pem_and_secret_fields(ctx.params, secret_fields=explicit_secrets)

    # Step 2: scrub URL/address credentials first (so a password inside a URL
    # dict key cannot perturb secret-key-name matching or params_digest), then
    # run the core approval-echo redaction passes (secret-named keys,
    # connector-boundary + tenant redaction policy, JSON/YAML text leaves) and
    # re-run address-secret scrubbing over the result.
    addr_scrubbed, _ = hide_address_secrets(transformed)
    tenant = str(ctx.operator.tenant_id) if ctx.operator.tenant_id is not None else None
    op_id = ctx.descriptor.op_id
    redacted = _redact_echoed_params(
        addr_scrubbed,
        connector_id=ctx.connector_id,
        tenant=tenant,
        op_id=op_id,
    )
    text_scrubbed = hide_secret_text_leaves(redacted)
    projected, _ = hide_address_secrets(text_scrubbed)

    # Step 3: canonical JSON digest over the final redacted projection only.
    canonical = json.dumps(
        projected,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return {
        "params": projected,
        "params_digest": f"sha256:{digest}",
    }
