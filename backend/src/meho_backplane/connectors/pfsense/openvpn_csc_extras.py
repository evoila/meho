# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Name servers, push reset and extra options of an OpenVPN client override.

``pfsense.openvpn.csc.sync`` can set three more fields of a client-specific
override, with the names the pfSense web page stores in ``config.xml``:

* ``dns_server1`` .. ``dns_server4`` -- the name servers pushed to the client
  (``push "dhcp-option DNS <address>"`` in the client's file).
* ``push_reset`` -- the client gets only what the override gives, not the
  server's options. pfSense checks PHP truthiness (non-empty text other than
  ``"0"``).
* ``custom_options`` -- extra lines of the client's file. pfSense splits the
  text at ``;``. The sync writes only lines from a short allowlist.

For an existing override the sync only adds: it sets name servers when the
override has none, sets push reset when it is off, and appends option lines
that are missing. A different value that is already there is refused
(``dns_conflict``, ``option_conflict``) and nothing is written. The sync never
sends the override's current option text back to the firewall; the fragment
appends the new lines to it, and the stale check compares a SHA-256 of it
(the same for the name servers).
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from meho_backplane.connectors.pfsense.openvpn_config import CscEntry

__all__ = [
    "option_lines",
    "ordered_option_lines",
    "php_trim_sha256",
    "plan_extras",
    "validate_custom_options",
    "validate_dns_servers",
    "validate_push_reset",
]

_MAX_DNS: Final = 4
_MAX_OPTIONS: Final = 10

#: The allowed option lines. Group 1 is the option; an address is checked
#: with :mod:`ipaddress` and written back in its plain form.
_OPTION_RE: Final = re.compile(
    r'push\s+"(flush-dns|register-dns|topology\s+subnet'
    r"|route-gateway\s+(\S+)|dhcp-option\s+DNS\s+(\S+))\"",
)

#: Options that have one value: a second, different line is a conflict.
_ONE_VALUE: Final = ("route-gateway", "topology")

# PHP's ``trim()`` takes off these characters; the stale check of the
# fragment hashes the text after ``trim()``, so the hash here must match.
_PHP_TRIM: Final = " \t\n\r\0\x0b"


def validate_dns_servers(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > _MAX_DNS:
        raise ValueError(f"dns_servers must be a list of at most {_MAX_DNS} IPv4 addresses")
    servers: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"dns_servers must be IPv4 addresses; got {item!r}")
        try:
            address = str(ipaddress.IPv4Address(item))
        except ValueError as exc:
            raise ValueError(f"dns_servers must be IPv4 addresses; got {item!r}") from exc
        if address in servers:
            raise ValueError(f"dns_servers holds {address} twice")
        servers.append(address)
    return servers


def validate_push_reset(value: Any) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError(f"push_reset must be true or false; got {value!r}")
    return value


def _canonical_option(line: str) -> str | None:
    """Return the plain form of an allowed option line, or ``None``."""
    match = _OPTION_RE.fullmatch(line.strip())
    if match is None:
        return None
    option, gateway, dns = match.groups()
    try:
        if gateway is not None:
            return f'push "route-gateway {ipaddress.IPv4Address(gateway)}"'
        if dns is not None:
            return f'push "dhcp-option DNS {ipaddress.IPv4Address(dns)}"'
    except ValueError:
        return None
    return f'push "{" ".join(option.split())}"'


def validate_custom_options(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > _MAX_OPTIONS:
        raise ValueError(f"custom_options must be a list of at most {_MAX_OPTIONS} lines")
    lines: list[str] = []
    for item in value:
        line = _canonical_option(item) if isinstance(item, str) else None
        if line is None:
            raise ValueError(
                f'custom_options line {item!r} is not allowed. Allowed: push "flush-dns", '
                'push "register-dns", push "topology subnet", '
                'push "route-gateway <IPv4>", push "dhcp-option DNS <IPv4>"'
            )
        if line not in lines:
            lines.append(line)
    keys = [_key(line) for line in lines if _key(line) is not None]
    if len(keys) != len(set(keys)):
        raise ValueError("custom_options holds two lines for the same one-value option")
    return lines


def _key(line: str) -> str | None:
    """Return the option name of a one-value option line, else ``None``."""
    for quote in ('"', "'"):
        if quote in line:
            inner = line.partition(quote)[2]
            name = inner.split(maxsplit=1)[0].rstrip(quote) if inner.split() else ""
            if name in _ONE_VALUE:
                return name
    parts = line.split(maxsplit=1)
    if len(parts) == 2 and parts[0].lower() == "push":
        rest = parts[1].lstrip()
        # Unquoted OpenVPN push directive with backslash-escaped space, e.g.
        # ``push route-gateway\ 192.0.2.1`` or ``push topology\ subnet``.
        name = re.split(r"(?:\\?\s)+", rest, maxsplit=1)[0]
        if name in _ONE_VALUE:
            return name
    return None


def _current_lines(raw: str) -> list[str]:
    return [part.strip() for part in re.split(r"[;\n]", raw) if part.strip()]


def ordered_option_lines(raw: str) -> list[str]:
    """Return the normalized lines of an override's option text, preserving order."""
    return [_canonical_option(line) or line for line in _current_lines(raw)]


def option_lines(raw: str) -> set[str]:
    """Return the lines of an override's option text, allowed lines in their plain form."""
    return set(ordered_option_lines(raw))


def php_trim_sha256(raw: str) -> str:
    """SHA-256 of *raw* after PHP ``trim()``, for the stale check of the fragment."""
    return hashlib.sha256(raw.strip(_PHP_TRIM).encode("utf-8")).hexdigest()


def _safe_dns_display(values: list[str]) -> list[str]:
    """Return *values* with any non-IPv4 firewall string replaced by ``"<redacted>"``."""
    out: list[str] = []
    for raw in values:
        try:
            out.append(str(ipaddress.IPv4Address(raw)))
        except ValueError:
            out.append("<redacted>")
    return out


def plan_extras(
    entry: dict[str, Any], current: CscEntry | None
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """Return ``(fields, refusal)`` for the three fields of one entry.

    *fields* holds ``dns_servers``, ``push_reset`` and ``custom_options_added``
    (what the override has after the sync), ``changed`` and ``_set`` (what the
    fragment writes: ``dns`` as a comma list or ``''``, ``push_reset``, and
    ``custom_add`` as ``;``-joined lines or ``''``). *refusal* is
    ``(code, detail)`` when a different value is already there.
    """
    want_dns: list[str] = entry["dns_servers"]
    want_reset: bool = entry["push_reset"]
    want_lines: list[str] = entry["custom_options"]
    have_dns = list(current.dns_servers) if current is not None else []
    have_reset = current.push_reset if current is not None else False
    have_lines = _current_lines(current.custom_options) if current is not None else []

    set_dns: list[str] = []
    if want_dns and have_dns != want_dns:
        if have_dns:
            return {}, (
                "dns_conflict",
                "the override already pushes different name servers; the sync does not change them",
            )
        set_dns = want_dns
    have_plain = option_lines(current.custom_options) if current is not None else set()
    added: list[str] = []
    for line in want_lines:
        key = _key(line)
        clash = [
            h
            for h in have_lines
            if key is not None
            and _key(_canonical_option(h) or h) == key
            and (_canonical_option(h) or h) != line
        ]
        if clash:
            return {}, (
                "option_conflict",
                f"the override already sets a different {key!r} option; "
                "the sync does not change it",
            )
        if line in have_plain:
            continue
        added.append(line)
    set_reset = want_reset and not have_reset
    fields = {
        "dns_servers": set_dns or _safe_dns_display(have_dns),
        "push_reset": have_reset or want_reset,
        "custom_options_added": added,
        "changed": bool(set_dns or set_reset or added),
        "_set": {"dns": ",".join(set_dns), "push_reset": set_reset, "custom_add": ";".join(added)},
    }
    return fields, None
