# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Format rules for a target's name, aliases, secret_ref, host and fqdn.

The target write models (:class:`~meho_backplane.targets.schemas.TargetCreate`
and :class:`~meho_backplane.targets.schemas.TargetUpdate`) call these checks,
so the REST API, ``meho targets add``, ``meho targets import``, the web
console form, and the ``targets.register`` / ``targets.update`` operations
all refuse the same invalid values with a 422.

* **Name and alias** -- must not be blank, must not start with ``-``, and
  may use only ASCII letters (``a-z``, ``A-Z``), digits (``0-9``), ``-``,
  ``_`` and ``.`` (no ``/``, spaces, quotes, shell characters, or control
  characters).
* **``secret_ref``** -- when set, must not be blank, must not start with
  ``-``, and may use only ASCII letters, digits, ``-``, ``_``, ``.`` and
  ``/``. A scheme-prefixed ref (``<scheme>:<path>`` or
  ``<scheme>:<path>#<field>``, such as ``gsm:proj/sec#password`` or
  ``vault:tenants/t/db#password``) keeps its scheme prefix and optional
  ``#<field>`` suffix (letters, digits, ``-``, ``_``, ``.``) while enforcing
  the same safe character set on the path.
* **Host and fqdn** -- the check looks at the host part MEHO will connect
  to (the same part the SSRF guard screens, see
  :func:`~meho_backplane.targets.ssrf_guard._dialed_host`), so a port after
  the host (``db-01:27017``) and a path after the host (``owner/repo``) keep
  working. That host part must be a valid IPv4 address, a valid IPv6
  address, or a valid DNS host name of at most 253 characters (a trailing
  dot not counted). A host whose parts are all numbers is an IPv4 address
  and must be complete (``10.0.0.`` and ``10.0.0`` are refused).

Rows saved before these rules existed are not touched: the rules run only
when a create or update body is built. Existing rows with unsafe values can
be found with :func:`target_has_unsafe_names` (``--unsafe-names``).
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Iterable
from typing import Final

from meho_backplane.connectors._shared.credential_backend import (
    LOCAL_CREDENTIAL_SCHEME,
    is_local_secret_name,
    parse_credential_scheme,
)
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.targets.ssrf_guard import _dialed_host

__all__ = [
    "SAFE_SECRET_REF_FIELD_RE",
    "SAFE_SECRET_REF_PATH_RE",
    "SAFE_TARGET_NAME_RE",
    "UNSAFE_CARD_VALUE_WARNING",
    "check_target_host",
    "check_target_name",
    "check_target_secret_ref",
    "format_card_value_quoted",
    "is_safe_secret_ref",
    "is_safe_target_name",
    "target_has_unsafe_names",
]

#: Safe character set for target names and aliases (no ``/``, no leading ``-``).
SAFE_TARGET_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]+$", re.ASCII)

#: Safe character set for a ``secret_ref`` path segment (no leading ``-``).
SAFE_SECRET_REF_PATH_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_./-]+$", re.ASCII)

#: Safe character set for an optional ``#<field>`` suffix on a scheme-prefixed ref.
SAFE_SECRET_REF_FIELD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]+$", re.ASCII)

#: Approval-card warning line for a target field outside the safe character set.
UNSAFE_CARD_VALUE_WARNING: Final[str] = "This value holds characters outside the usual set."

#: One DNS label: letters, digits and ``-``, 1 to 63 characters, not
#: starting or ending with ``-``.
_DNS_LABEL: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.I)

#: Longest DNS host name in its encoded (ASCII) form, without a trailing
#: dot. RFC 1035 caps the wire form at 255 octets, which leaves 253
#: characters of text.
_DNS_NAME_MAX_LEN: Final[int] = 253

_CONTROL_ESCAPES: Final[dict[str, str]] = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def is_safe_target_name(value: object) -> bool:
    """Return whether *value* is a string in the safe target-name character set."""
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and not value.startswith("-")
        and SAFE_TARGET_NAME_RE.fullmatch(value) is not None
    )


def _is_safe_secret_ref_path(path_part: str) -> bool:
    if (
        not path_part
        or path_part.startswith("-")
        or path_part.endswith("/")
        or "//" in path_part
        or SAFE_SECRET_REF_PATH_RE.fullmatch(path_part) is None
    ):
        return False
    segments = path_part.lstrip("/").split("/")
    return all(seg and seg not in (".", "..") for seg in segments)


def _is_safe_secret_ref_field(field_part: str) -> bool:
    return (
        bool(field_part)
        and field_part not in (".", "..")
        and not field_part.startswith("-")
        and SAFE_SECRET_REF_FIELD_RE.fullmatch(field_part) is not None
    )


def is_safe_secret_ref(value: object) -> bool:
    """Return whether *value* is a string in the safe ``secret_ref`` character set.

    Accepts plain Vault/GSM paths (``[A-Za-z0-9_./-]+``, no leading ``-``,
    no trailing or double ``/``, and no ``.`` or ``..`` path segments),
    optional scheme prefixes (``<scheme>:<path>``) parsed by
    :func:`parse_credential_scheme`, and an optional ``#<field>`` suffix
    (``[A-Za-z0-9_.-]+``, not ``.``, ``..``, or starting with ``-``).
    After ``local:`` stands only a plain file name.
    The check is pure and does not depend on deploy-time backend settings.
    """
    if not isinstance(value, str) or not value or value.startswith("-"):
        return False
    scheme = parse_credential_scheme(value)
    body = value.partition(":")[2] if scheme is not None else value
    if not body or body.startswith("-"):
        return False
    if scheme == LOCAL_CREDENTIAL_SCHEME:
        return is_local_secret_name(body)
    path_part, sep, field_part = body.partition("#")
    if sep and not _is_safe_secret_ref_field(field_part):
        return False
    return _is_safe_secret_ref_path(path_part)


def target_has_unsafe_names(
    name: str,
    aliases: Iterable[str] | None,
    secret_ref: str | None,
) -> bool:
    """Return ``True`` when *name*, any alias, or *secret_ref* is outside the safe set."""
    if not is_safe_target_name(name):
        return True
    if aliases is not None and any(not is_safe_target_name(alias) for alias in aliases):
        return True
    return secret_ref is not None and not is_safe_secret_ref(secret_ref)


def format_card_value_quoted(value: object) -> str:
    """Render *value* in a quoted form with control characters written visibly."""
    text = value if isinstance(value, str) else repr(value)
    out: list[str] = ["'"]
    for ch in text:
        if ch == "'":
            out.append("\\'")
        elif ch == "\\":
            out.append("\\\\")
        elif ch in _CONTROL_ESCAPES:
            out.append(_CONTROL_ESCAPES[ch])
        elif ch.isprintable() and unicodedata.category(ch) not in ("Cc", "Cf"):
            out.append(ch)
        elif ord(ch) < 0x100:
            out.append(f"\\x{ord(ch):02x}")
        elif ord(ch) < 0x10000:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(f"\\U{ord(ch):08x}")
    out.append("'")
    return "".join(out)


def check_target_name(value: str, field: str) -> str:
    """Return *value* when it is a valid target name or alias, else raise.

    *field* is the field name used in the error message (``name`` or
    ``aliases``).
    """
    if not value.strip():
        raise FixedMessageError(f"{field} must not be blank")
    if any(ch == "/" or ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value):
        raise FixedMessageError(
            f'{field} must not contain spaces, tabs, line breaks, control characters or "/"; '
            'allowed characters are letters (a-z, A-Z), digits (0-9), "-", "_" and ".", '
            'and it must not start with "-"'
        )
    if not is_safe_target_name(value):
        raise FixedMessageError(
            f'{field} may use only letters (a-z, A-Z), digits (0-9), "-", "_" and ".", '
            'and must not start with "-"'
        )
    return value


def check_target_secret_ref(value: str, field: str = "secret_ref") -> str:
    """Return *value* when it is a valid ``secret_ref``, else raise."""
    if not value.strip():
        raise FixedMessageError(f"{field} must not be blank")
    if not is_safe_secret_ref(value):
        if parse_credential_scheme(value) == LOCAL_CREDENTIAL_SCHEME:
            raise FixedMessageError(
                f'{field} must have a plain file name after "local:": letters (a-z, A-Z), '
                'digits (0-9), "-", "_" and ".", with no "/" and no "..", '
                'and it must not start with "." or "-"'
            )
        raise FixedMessageError(
            f'{field} may use only letters (a-z, A-Z), digits (0-9), "-", "_", "." and "/", '
            'and must not start with "-"'
        )
    return value


def _is_dns_host_name(host: str) -> bool:
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    ascii_host = ascii_host.removesuffix(".")
    if len(ascii_host) > _DNS_NAME_MAX_LEN:
        return False
    return all(_DNS_LABEL.match(label) for label in ascii_host.split("."))


def check_target_host(value: str, field: str) -> str:
    """Return *value* when its host part is a valid address or host name, else raise.

    *field* is the field name used in the error message (``host`` or
    ``fqdn``). The message never shows a resolved address: this check does
    no DNS lookup at all.
    """
    error = (
        f"{field} must be a valid IPv4 address, IPv6 address or DNS host name "
        "(letters, digits and '-' only, at most 253 characters, "
        "for example node-01.example.com)"
    )
    literal = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        ipaddress.ip_address(literal)
    except ValueError:
        pass
    else:
        return value
    # Raises its own plain message for a value it cannot parse or that
    # carries credentials, a query or a fragment.
    host = _dialed_host(value)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return value
    if all(label.isascii() and label.isdigit() for label in host.removesuffix(".").split(".")):
        raise FixedMessageError(
            f"{field} looks like an IPv4 address but is not a complete, valid one"
        )
    if not _is_dns_host_name(host):
        raise FixedMessageError(error)
    return value
