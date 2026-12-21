# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Named file sources: one check for "may MEHO fetch a file from this address".

A tenant admin names the places a file may come from. Each place is a
*file source*: a name and a base address (scheme, host, port and an
optional path prefix). An operation that moves a file takes an address and
calls :func:`resolve_file_source`. The address is accepted only when it
lies under one of the sources. Every connector package uses this one
check, so the rules are the same everywhere.

:func:`resolve_file_source` refuses, before any connection:

* a scheme other than ``http`` or ``https``;
* a user name, a password or a fragment in the address;
* an address whose scheme, host and port do not match a source, or whose
  path is not under the source's path prefix on a ``/`` boundary. The
  path and the prefix are compared the way the HTTP client sends them.
  Each is split at each literal ``/``, and each part is decoded once, and
  only the characters that need no encoding;
* a path with a ``.`` or ``..`` part after it is fully decoded (a part may
  carry ``;`` parameters, and may be encoded more than once), and a path
  that cannot be decoded to the end.

The error says which rule failed. It never holds the address: an address
can carry a token.

The address guard still runs for every source, at connect time.
:func:`file_source_transport` gives an httpx transport for one source. It
checks every request, also a redirect and a request on a reused
connection: the scheme, host and port must be the source's, and the path
must be under the source's path prefix. It connects only to the host and
port of that source, looks up the host name exactly as the source spells
it, checks every address the name resolves to, and dials only those
checked addresses. A source
that says ``private_network_allowed`` accepts private addresses (RFC 1918
and unique-local IPv6). Loopback, link-local and cloud metadata addresses
are always refused. The install-wide address allowlist does not count for
a file source.

Two readers turn the target settings that exist today into sources:

* :func:`file_sources_from_map`: a map of name to base address;
* :func:`file_sources_from_hosts`: a list of ``host`` or ``host:port``
  entries, read as ``https://host:port/``.

See ``docs/codebase/file-sources.md``.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
import ssl
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import httpx

from meho_backplane.connectors._shared.pinned_transport import pin_async_transport_ports
from meho_backplane.targets import ssrf_guard as _guard

__all__ = [
    "FileSource",
    "FileSourceBase",
    "FileSourceError",
    "file_source_resolver",
    "file_source_transport",
    "file_sources_from_hosts",
    "file_sources_from_map",
    "resolve_file_source",
]

_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}

#: Decoding rounds before a path counts as "cannot be decoded to the end".
_MAX_DECODE_ROUNDS: Final[int] = 8

_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")

_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")

#: The characters that need no encoding in a path (RFC 3986, section 2.3).
_UNRESERVED: Final[frozenset[str]] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)

#: What each refusal rule says. The texts never hold the address.
_RULES: Final[dict[str, str]] = {
    "unparseable": "the file address cannot be read as a web address",
    "scheme": "the file address must use http or https",
    "userinfo": "the file address must not hold a user name or password",
    "fragment": "the file address must not hold a fragment",
    "path_dots": "the file address path must not hold a '.' or '..' part",
    "path_undecodable": "the file address path cannot be decoded to the end",
    "no_source": "the file address is not under any named file source "
    "(scheme, host or port differ)",
    "path_outside_source": "the file address path is not under the path of the named file source",
    "bad_source": "a named file source setting is not a valid base address",
    "other_host": "the request goes to a scheme, host or port that is not the named file source's",
    "address_blocked": "the named file source host does not resolve, or is not at an address "
    "MEHO may connect to (a private address needs private_network_allowed; loopback, "
    "link-local and cloud metadata addresses are always refused)",
}


class FileSourceError(ValueError):
    """A file address was refused, or a source setting is not valid.

    :attr:`rule` names the rule that failed. The message never holds the
    address, so it is safe to show and to log.
    """

    def __init__(self, rule: str) -> None:
        self.rule = rule
        super().__init__(_RULES[rule])


@dataclass(frozen=True)
class FileSourceBase:
    """The base address of a file source.

    ``host`` is in lower case and keeps a trailing ``.`` when the admin
    wrote one: MEHO looks up the name exactly as written. Matching ignores
    the trailing ``.``. ``path_prefix`` has no trailing ``/``. It is empty
    when the source covers the whole host.
    """

    scheme: str
    host: str
    port: int
    path_prefix: str = ""


@dataclass(frozen=True)
class FileSource:
    """A named place a file may come from.

    ``private_network_allowed`` lets the address guard accept private
    addresses for this source only. It is false unless the tenant admin
    sets it.
    """

    name: str
    base: FileSourceBase
    private_network_allowed: bool = False


# ---------------------------------------------------------------------------
# Reading the source settings
# ---------------------------------------------------------------------------


def _has_control_char(text: str) -> bool:
    return any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in text)


def _raw_text_path(text: str) -> str:
    """Return the raw path portion of *text* before client dot-segment normalization."""
    try:
        return urllib.parse.urlsplit(text).path
    except ValueError:
        raise FileSourceError("unparseable") from None


def _client_url(text: str, *, default_rule: str = "unparseable") -> httpx.URL:
    """Write *text* once in the HTTP client's spelling.

    This is the only function in this module that constructs :class:`httpx.URL`
    from text. Every later test reads only the returned :class:`httpx.URL`.
    When the client cannot write *text*, a setting fails with ``bad_source``;
    for a file address, the path alone is tried so an unwritable path fails
    with ``path_undecodable`` and any other unwritable part fails with
    ``unparseable``.
    """
    if not isinstance(text, str) or not text or _has_control_char(text):
        raise FileSourceError(default_rule)
    try:
        return httpx.URL(text)
    except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
        if default_rule == "bad_source":
            raise FileSourceError("bad_source") from None
        raw_path = _raw_text_path(text)
        if raw_path:
            try:
                httpx.URL(f"https://host{raw_path}")
            except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
                raise FileSourceError("path_undecodable") from None
        raise FileSourceError("unparseable") from None


def _raw_path_only(url: httpx.URL) -> str:
    """Return the ASCII client-spelled path of *url*, without its query."""
    return url.raw_path.decode("ascii").split("?", 1)[0]


def _origin(url: httpx.URL) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` of *url*, with the default port filled in."""
    scheme = url.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise FileSourceError("scheme")
    if url.username or url.password or b"@" in url.netloc:
        raise FileSourceError("userinfo")
    host = url.raw_host.decode("ascii").lower()
    if not host:
        raise FileSourceError("unparseable")
    port = url.port if url.port is not None else _DEFAULT_PORTS[scheme]
    if not (1 <= port <= 65535):
        raise FileSourceError("unparseable")
    return scheme, host, port


def _parse_base(name: str, address: str, *, private_network_allowed: bool) -> FileSource:
    """Parse one base address of a source setting."""
    if not isinstance(name, str) or not name:
        raise FileSourceError("bad_source")
    try:
        if not isinstance(address, str) or not address or _has_control_char(address):
            raise FileSourceError("bad_source")
        if "#" in address or "?" in address:
            raise FileSourceError("bad_source")
        _check_path(_raw_text_path(address).rstrip("/"))
        url = _client_url(address, default_rule="bad_source")
        scheme, host, port = _origin(url)
        if url.query or url.fragment:
            raise FileSourceError("bad_source")
        prefix = _raw_path_only(url).rstrip("/")
        _check_path(prefix)
    except FileSourceError:
        raise FileSourceError("bad_source") from None
    return FileSource(
        name=name,
        base=FileSourceBase(scheme=scheme, host=host, port=port, path_prefix=prefix),
        private_network_allowed=private_network_allowed,
    )


def file_sources_from_map(
    mapping: Mapping[str, str], *, private_network_allowed: bool = False
) -> list[FileSource]:
    """Read a map of source name to base address, for example ``{"isos": "https://files.example.com/isos/"}``.

    This is the shape of the target settings that name upload or check
    sources. A value that is not a valid base address raises
    :class:`FileSourceError` with the rule ``bad_source``, and so does a
    *mapping* that is not a map.
    """
    if not isinstance(mapping, Mapping):
        raise FileSourceError("bad_source")
    return [
        _parse_base(name, address, private_network_allowed=private_network_allowed)
        for name, address in mapping.items()
    ]


def file_sources_from_hosts(
    entries: Sequence[str], *, private_network_allowed: bool = False
) -> list[FileSource]:
    """Read a list of ``host`` or ``host:port`` entries, each as ``https://host:port/``.

    The name of each source is its entry. An entry that is not a plain host
    (it holds a scheme, a path, a user name, a query or a fragment) raises
    :class:`FileSourceError` with the rule ``bad_source``. So does a single
    string in place of a list: it would read as one source per character.
    """
    if isinstance(entries, (str, bytes)) or not isinstance(entries, Sequence):
        raise FileSourceError("bad_source")
    sources: list[FileSource] = []
    for entry in entries:
        text = entry.strip() if isinstance(entry, str) else ""
        if not text or "/" in text or "://" in text:
            raise FileSourceError("bad_source")
        source = _parse_base(
            text, f"https://{text}/", private_network_allowed=private_network_allowed
        )
        sources.append(source)
    return sources


# ---------------------------------------------------------------------------
# Checking an address
# ---------------------------------------------------------------------------


def _fully_decoded(path: str) -> str:
    """Decode *path* until another round changes nothing.

    Raises ``path_undecodable`` for a ``%`` that is not followed by two hex
    digits, for bytes that are not UTF-8, and for a path that is still
    changing after :data:`_MAX_DECODE_ROUNDS` rounds.
    """
    current = path
    for _ in range(_MAX_DECODE_ROUNDS):
        if _BAD_PERCENT.search(current):
            raise FileSourceError("path_undecodable")
        try:
            decoded = urllib.parse.unquote(current, errors="strict")
        except UnicodeDecodeError:
            raise FileSourceError("path_undecodable") from None
        if decoded == current:
            return current
        current = decoded
    if _BAD_PERCENT.search(current):
        raise FileSourceError("path_undecodable")
    try:
        if urllib.parse.unquote(current, errors="strict") == current:
            return current
    except UnicodeDecodeError:
        raise FileSourceError("path_undecodable") from None
    raise FileSourceError("path_undecodable")


def _check_path(path: str) -> None:
    """Refuse a path with a dot part after full decoding."""
    decoded = _fully_decoded(path)
    if _has_control_char(decoded.replace(" ", "")):
        raise FileSourceError("path_undecodable")
    for segment in decoded.replace("\\", "/").split("/"):
        # A part may carry parameters: "..;x" is a "..".
        if segment.split(";", 1)[0] in {".", ".."}:
            raise FileSourceError("path_dots")


def _unreserved_decoded(part: str) -> str:
    """Decode *part* once, and only the characters that need no encoding.

    Letters, digits, ``-``, ``.``, ``_`` and ``~`` are decoded. Every other
    encoded character stays as written. A ``%`` that the decoded text holds
    stays a ``%``: it is not decoded a second time.
    """
    return _ESCAPE.sub(
        lambda m: chr(int(m[1], 16)) if chr(int(m[1], 16)) in _UNRESERVED else m[0], part
    )


def _under(path: str, prefix: str) -> bool:
    """Whether client-spelled *path* lies under client-spelled *prefix*, part by part.

    Both arguments are already in the HTTP client's spelling from
    :func:`_client_url`. Each is split at literal ``/`` and unreserved
    characters are decoded once (see :func:`_unreserved_decoded`). With an
    empty prefix, ``prefix_parts`` is empty so the slice check compares an
    empty list.
    """
    parts = [_unreserved_decoded(part) for part in path.split("/")]
    prefix_parts = [_unreserved_decoded(part) for part in prefix.split("/")] if prefix else []
    return parts[: len(prefix_parts)] == prefix_parts


def _part_count(source: FileSource) -> int:
    """The number of path parts in the path prefix of *source*."""
    return len(source.base.path_prefix.split("/"))


def resolve_file_source(url: str, sources: Sequence[FileSource]) -> FileSource:
    """Return the source that *url* lies under, or raise :class:`FileSourceError`.

    Runs before any connection. Writes *url* once via :func:`_client_url`, then
    checks scheme, userinfo, fragment, path safety, origin, and prefix. When
    more than one source fits, the one with the most path parts in its path
    prefix wins. The error holds a rule, never the address.
    """
    if not isinstance(url, str) or not url or _has_control_char(url):
        raise FileSourceError("unparseable")
    parsed = _client_url(url)
    scheme, host, port = _origin(parsed)
    if parsed.fragment or "#" in url:
        raise FileSourceError("fragment")
    _check_path(_raw_text_path(url))
    client_path = _raw_path_only(parsed)
    _check_path(client_path)
    origin = (scheme, host.rstrip("."), port)
    origin_matches = [
        s for s in sources if (s.base.scheme, s.base.host.rstrip("."), s.base.port) == origin
    ]
    if not origin_matches:
        raise FileSourceError("no_source")
    fits = [s for s in origin_matches if _under(client_path, s.base.path_prefix)]
    if not fits:
        raise FileSourceError("path_outside_source")
    return max(fits, key=_part_count)


#: The only ranges a source with ``private_network_allowed`` may open:
#: RFC 1918 IPv4 space and unique-local IPv6. Loopback, link-local (which
#: holds the cloud metadata address) and every other range stay refused.
_PRIVATE_SOURCE_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)

#: Instance-service addresses that sit inside the ranges above. A file
#: source never reaches them, even with ``private_network_allowed``.
_INSTANCE_SERVICE_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("fd00:ec2::/32"),
)


def _may_dial(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> bool:
    if not _guard._is_blocked(addr):
        return True
    return (
        allow_private
        and not any(addr in network for network in _INSTANCE_SERVICE_NETWORKS)
        and any(addr in network for network in _PRIVATE_SOURCE_NETWORKS)
    )


def _screen_host(host: str, *, allow_private: bool) -> list[str]:
    """Check the host of a file source with the address guard's rules; return the addresses to dial.

    Stricter than the screen for targets, on purpose:

    * the install-wide address allowlist does not count;
    * a host name is always resolved, every answer is checked, and the
      caller dials only the returned addresses, never the name;
    * a host name that does not resolve is refused.

    A public address passes. With *allow_private*, an address in
    :data:`_PRIVATE_SOURCE_NETWORKS` passes too. Every other address is
    refused with ``address_blocked``.
    """
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not candidate:
        raise FileSourceError("address_blocked")
    try:
        addrs = [ipaddress.ip_address(candidate)]
    except ValueError:
        try:
            addrs = _guard._resolve_addrs(candidate)
        except (OSError, UnicodeError):
            raise FileSourceError("address_blocked") from None
    if not addrs or not all(_may_dial(a, allow_private=allow_private) for a in addrs):
        raise FileSourceError("address_blocked")
    return [str(addr) for addr in addrs]


def _dns_name(host: str) -> str:
    """The host in ASCII and lower case, without brackets. A trailing dot stays."""
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    authority = f"[{text}]" if ":" in text else text
    with contextlib.suppress(FileSourceError):
        text = _client_url(f"https://{authority}/").raw_host.decode("ascii")
    return text.lower()


def _host_key(host: str) -> str:
    """The host for matching: :func:`_dns_name` without a trailing dot."""
    return _dns_name(host).rstrip(".")


def file_source_resolver(source: FileSource) -> Callable[[str, int], list[str]]:
    """Return the connect-time screen for *source*.

    The result fits
    :func:`~meho_backplane.connectors._shared.pinned_transport.pin_async_transport_ports`.
    It refuses, with :class:`FileSourceError`:

    * a host or port that is not the host and port of *source* (rule
      ``other_host``), for example the target of a redirect;
    * a host that is, or resolves to, an address a file source may not
      reach (rule ``address_blocked``).

    The name looked up is the host as *source* spells it, never the
    spelling of the request: with or without a trailing ``.``, DNS can
    answer differently. Every address of the host is checked, and only
    those addresses are dialed. A private address passes only when the source says
    ``private_network_allowed``. The install-wide address allowlist does not
    count.
    """
    allowed = (_host_key(source.base.host), source.base.port)
    lookup = _dns_name(source.base.host)
    allow_private = source.private_network_allowed

    def _screen(host: str, port: int) -> list[str]:
        if (_host_key(host), port) != allowed:
            raise FileSourceError("other_host")
        return _screen_host(lookup, allow_private=allow_private)

    return _screen


def _check_request(url: httpx.URL, source: FileSource) -> None:
    """Refuse a request that does not lie under *source*.

    Inspects *url* directly as the :class:`httpx.URL` the HTTP client is
    about to send (avoiding a second text parse that could fail after
    percent-encoding expands a valid Unicode path). The scheme, host and
    port must be the source's (rule ``other_host``), with no userinfo or
    control characters. The path must pass the same checks as in
    :func:`resolve_file_source` and lie under the source's path prefix
    (rule ``path_outside_source``).
    """
    if _has_control_char(str(url)):
        raise FileSourceError("unparseable")
    scheme, host, port = _origin(url)
    base = source.base
    if (scheme, _host_key(host), port) != (
        base.scheme,
        _host_key(base.host),
        base.port,
    ):
        raise FileSourceError("other_host")
    path = _raw_path_only(url)
    _check_path(path)
    if not _under(path, base.path_prefix):
        raise FileSourceError("path_outside_source")


class _FileSourceTransport(httpx.AsyncHTTPTransport):
    """An httpx transport that checks every request against one source before it sends it."""

    def __init__(self, source: FileSource, *, verify: ssl.SSLContext | str | bool) -> None:
        super().__init__(verify=verify)
        self._source = source
        pin_async_transport_ports(self, file_source_resolver(source))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _check_request(request.url, self._source)
        return await super().handle_async_request(request)


def file_source_transport(
    source: FileSource, *, verify: ssl.SSLContext | str | bool = True
) -> httpx.AsyncHTTPTransport:
    """Return an httpx transport that sends requests only to *source*, through the address guard.

    Hand it to ``httpx.AsyncClient(transport=...)`` for the download of an
    address that :func:`resolve_file_source` accepted. Every request is
    checked before it is sent, also a redirect and a request on a reused
    connection: the scheme, host and port must be the source's, and the
    path must lie under the source's path prefix. Every new connection runs
    :func:`file_source_resolver`: it goes only to the host and port of
    *source*, and only to checked addresses. A refused request raises
    :class:`FileSourceError`. *verify* is passed to httpx unchanged.
    """
    return _FileSourceTransport(source, verify=verify)
