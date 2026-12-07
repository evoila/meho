# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored form of the address of an imported API file.

An address can hold a secret: a name and a password in front of the host,
or a token in the query string (a signed download link). MEHO uses the
address as typed for the one download of the file. Everywhere else it uses
the stored form from :func:`stored_spec_address`: in the tags of each
operation, the stored file record, the job status, every error text and
every log line.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

import httpx

__all__ = [
    "MAX_STORED_ADDRESS",
    "MarkedSpecAddressError",
    "UnreadableSpecAddressError",
    "ends_with_mark",
    "stored_spec_address",
]

_MARK_TEXT = ";mark="
_MARK_LENGTH = 16
#: The longest stored form: the longest typed address (``SpecSource.uri``)
#: and a mark. ``SpecSource.replaces`` takes this length, so every stored
#: form MEHO shows can be typed back as the earlier source.
MAX_STORED_ADDRESS = 2048 + len(_MARK_TEXT) + _MARK_LENGTH
_MARK_AT_END = re.compile(re.escape(_MARK_TEXT) + f"[0-9a-f]{{{_MARK_LENGTH}}}$")


class UnreadableSpecAddressError(ValueError):
    """The address cannot be read as a web address, or its parts are in doubt."""

    def __init__(self) -> None:
        super().__init__("spec URI is not a valid web address")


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


def stored_spec_address(address: str) -> str:
    """Return the stored form of *address*.

    An address with ``://`` is read by the web library of the download
    (httpx): the stored form is built from its scheme, host, port and path,
    so it names what MEHO connects to. The user part (a name and a password
    in front of the host), the query string and the fragment are left out.
    Another address (a file name, a ``spec:`` label) loses only its query
    string and fragment. When something was left out, a mark follows the
    rest: ``;mark=`` and a keyed one-way digest of the left-out parts
    (:func:`~meho_backplane.operations._validate.compute_address_mark`).
    An address with nothing to leave out comes back as it is. Safe to run
    twice.

    Raises :class:`UnreadableSpecAddressError` for an address the library
    cannot read, a web address without a host, a host the standard library
    reads in another way, and a stored form longer than
    :data:`MAX_STORED_ADDRESS`.
    """
    try:
        if "://" in address:
            url = httpx.URL(address)
            # The standard library must read the same host, or the parts are in doubt.
            if (urlsplit(address).hostname or "") != url.host or (
                url.scheme in ("http", "https") and not url.host
            ):
                raise UnreadableSpecAddressError
            left_out = url.userinfo.decode("ascii") + "?" + url.query.decode("ascii")
            left_out += "#" + url.fragment
            rest = url.copy_with(userinfo=b"", query=None, fragment=None)
            if rest.path == "/":
                rest = rest.copy_with(path="/")
            kept = str(rest)
        else:
            parts = urlsplit(address)
            left_out = "?" + parts.query + "#" + parts.fragment
            kept = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except (httpx.InvalidURL, ValueError) as exc:
        raise UnreadableSpecAddressError from exc
    if left_out == "?#" and "?" not in address and "#" not in address:
        return address
    # Imported here: the key is read at call time.
    from meho_backplane.operations._validate import compute_address_mark

    stored = f"{kept}{_MARK_TEXT}{compute_address_mark(left_out)}"
    if len(stored) > MAX_STORED_ADDRESS:
        raise UnreadableSpecAddressError
    return stored
