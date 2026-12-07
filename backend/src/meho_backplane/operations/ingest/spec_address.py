# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored form of the source of an imported API file.

A typed source is either a WEB ADDRESS or a LABEL, decided by one function,
:func:`stored_spec_address`. MEHO stores a typed source only when it
understands all of it:

* A web address has exactly this shape: ``http`` or ``https`` (any letter
  case), ``://``, an optional name and password in front of the host, a
  host (an ASCII name, IPv4, bracketed IPv6, or an internationalized name,
  which is turned into its ASCII form first), an optional port, an
  optional path, an optional query and an optional fragment. Its stored
  form is built from the scheme, host, port and path. When a name and
  password, a query or a fragment was typed, a mark follows: ``;mark=`` and
  a keyed one-way digest of the left-out parts and of which of ``@``, ``?``
  and ``#`` were present.
* A label (the name of an uploaded file, a pack's ``spec:<resource>`` label,
  a ``file://`` path the command line sends with the file) is stored as
  typed. A label that starts with ``//``, or holds ``@``, ``?`` or ``#``, is
  refused.

Every other text that looks like a web address (``https:`` with one slash or
none, no host, control characters, a host that two parsers read
differently) is refused with :class:`UnreadableSpecAddressError`. MEHO
downloads from the address as typed; everywhere else it uses the stored
form. :func:`existing_stored_form` gives the stored form of a text that is
already in the database and never refuses one.
"""

from __future__ import annotations

import re

import httpx
import idna

__all__ = [
    "MAX_STORED_ADDRESS",
    "MarkedSpecAddressError",
    "UnreadableSpecAddressError",
    "ends_with_mark",
    "existing_stored_form",
    "stored_spec_address",
]

_MARK_TEXT = ";mark="
_MARK_LENGTH = 16
#: The longest stored form: the longest typed address (``SpecSource.uri``)
#: and a mark. ``SpecSource.replaces`` and the console form take this length.
MAX_STORED_ADDRESS = 2048 + len(_MARK_TEXT) + _MARK_LENGTH
_MARK_AT_END = re.compile(re.escape(_MARK_TEXT) + f"[0-9a-f]{{{_MARK_LENGTH}}}$")
# RFC 3986, Appendix B: scheme, authority, path, query, fragment.
_WEB = re.compile(r"(?i:(https?))://([^/?#]*)([^?#]*)(\?[^#]*)?(#.*)?", re.DOTALL)
_LOOKS_WEB = re.compile(r"(?i:https?):")
# Any scheme and ``//``, or only ``//``: the head, the authority and the path.
_AUTHORITY = re.compile(r"((?:[A-Za-z][A-Za-z0-9+.-]*:)?//)([^/?#]*)([^?#]*)", re.DOTALL)
_HOST_PORT = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?")
_LABEL_REFUSED = ("@", "?", "#")
_DEFAULT_PORT = {"http": 80, "https": 443}
_UNREADABLE = "unreadable-address"


class UnreadableSpecAddressError(ValueError):
    """The source is not a web address MEHO reads fully, nor a plain label."""

    def __init__(self, message: str = "spec URI is not a valid web address") -> None:
        super().__init__(message)


class MarkedSpecAddressError(ValueError):
    """A typed spec address ends with the mark of a stored form."""

    def __init__(self) -> None:
        super().__init__(
            "a spec URI cannot end with ';mark=': it names an earlier source; "
            "give it in 'replaces' and the new file's own address in 'uri'"
        )


def ends_with_mark(address: str) -> bool:
    """True when *address* ends with the mark of a stored form."""
    return _MARK_AT_END.search(address) is not None


def _mark(left_out: str) -> str:
    # Imported here: the key is read at call time.
    from meho_backplane.operations._validate import compute_address_mark

    return f"{_MARK_TEXT}{compute_address_mark(left_out)}"


def _web_stored_form(text: str) -> str:
    """The stored form of a web address; refuse any part MEHO does not read fully.

    The visible parts stay as typed (scheme, host, port, path), except an
    internationalized host, which is shown in its ASCII form. The mark covers
    the left-out parts, which of ``@``, ``?`` and ``#`` were present, and the
    typed host when it was turned into ASCII, so two different texts never
    share a stored form.
    """
    match = _WEB.fullmatch(text)
    if match is None:
        raise UnreadableSpecAddressError
    scheme, authority, path, query, fragment = match.groups()
    userinfo, at, typed_host = authority.rpartition("@")
    host_port = _ascii_host(typed_host)
    host_match = _HOST_PORT.fullmatch(host_port)
    if host_match is None:
        raise UnreadableSpecAddressError
    host, port = host_match.groups()
    # The library of the download must read the same host and port, both in ASCII.
    url = httpx.URL(f"{scheme.lower()}://{host}{':' + port if port else ''}/")
    default = _DEFAULT_PORT[scheme.lower()]
    if url.raw_host.decode("ascii") != host.strip("[]").lower() or (url.port or default) != (
        int(port) if port else default
    ):
        raise UnreadableSpecAddressError
    kept = f"{scheme}://{host_port}{path}"
    converted = host_port != typed_host
    if not (at or query is not None or fragment is not None or converted):
        return kept
    flags = ("@" if at else "-") + ("?" if query is not None else "-")
    flags += "#" if fragment is not None else "-"
    left_out = "\n".join((flags, userinfo, query or "", fragment or "", typed_host))
    return f"{kept}{'' if path else '/'}{_mark(left_out)}"


def _ascii_host(host_port: str) -> str:
    """*host_port* with an internationalized host name in its ASCII form."""
    if host_port.isascii():
        return host_port
    host, colon, port = (
        host_port.rpartition(":")
        if host_port.count(":") == 1
        else (
            host_port,
            "",
            "",
        )
    )
    try:
        ascii_host = idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError as exc:
        raise UnreadableSpecAddressError from exc
    return f"{ascii_host}{colon}{port}"


def _readable_host(host_port: str) -> bool:
    """True when *host_port* is a host and port MEHO reads (in ASCII form)."""
    try:
        return _HOST_PORT.fullmatch(_ascii_host(host_port)) is not None
    except UnreadableSpecAddressError:
        return False


def stored_spec_address(text: str) -> str:
    """Return the stored form of the typed source *text*, or refuse it.

    Raises :class:`UnreadableSpecAddressError` for a text with a control
    character or a space, a text that looks like a web address but has not
    exactly the web address shape, a label that starts with ``//`` or holds
    ``@``, ``?`` or ``#``, and a stored form longer than
    :data:`MAX_STORED_ADDRESS` (the refusal names both lengths). A stored
    form comes back unchanged (safe to run twice).
    """
    if not text or any(ord(char) < 0x20 or ord(char) == 0x7F or char.isspace() for char in text):
        raise UnreadableSpecAddressError
    if _LOOKS_WEB.match(text):
        stored = _web_stored_form(text)
    elif text.startswith("//") or any(mark in text for mark in _LABEL_REFUSED):
        raise UnreadableSpecAddressError
    else:
        stored = text
    if len(stored) > MAX_STORED_ADDRESS:
        raise UnreadableSpecAddressError(
            f"spec URI is too long: its stored form has {len(stored)} characters, "
            f"the limit is {MAX_STORED_ADDRESS}"
        )
    return stored


def existing_stored_form(text: str) -> str:
    """Return the stored form of a source that is already stored; never refuse.

    A stored form (it ends with a mark) and a text the import accepts come
    back as at the import. A text the import would refuse (written by an
    earlier release) keeps what it shows: the scheme, the host and the path
    as stored, without a name and password, a query or a fragment; or, for a
    label, the part in front of the first ``?`` or ``#`` and after the last
    ``@`` there (nothing when an ``@`` follows the ``?`` or ``#``). A mark of
    the whole text follows. A text with an authority but no host MEHO reads,
    or with nothing to keep, becomes ``unreadable-address`` and a mark. The database step and the
    comparisons of stored sources use it.
    """
    if ends_with_mark(text):
        return text
    try:
        return stored_spec_address(text)
    except UnreadableSpecAddressError:
        pass
    authority = _AUTHORITY.match(text)
    kept = ""
    if authority is not None:
        head, userinfo_host, path = authority.groups()
        host = userinfo_host.rpartition("@")[2]
        if _readable_host(host):
            kept = f"{head}{host}{path}"
    elif not _LOOKS_WEB.match(text):
        # The query and fragment start at the first "?" or "#"; a name and
        # password end at an "@" in front of them. An "@" after them leaves it
        # open where a password ends, so nothing is kept.
        head = re.split(r"[?#]", text, maxsplit=1)[0]
        kept = "" if "@" in text[len(head) :] else head.rpartition("@")[2]
    return f"{kept[:2048] or _UNREADABLE}{_mark('x' + chr(10) + text)}"
