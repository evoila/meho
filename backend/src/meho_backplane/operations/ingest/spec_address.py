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

__all__ = ["stored_spec_address"]

# The text before the first "//" holds no "/", so only a "//" right after
# the scheme starts an authority. The user part is everything up to the
# last "@" before the next "/". A "?" or "#" counts as part of the user
# part here, so a password with such a character never stays in the text.
_USER_PART = re.compile(r"^(?P<head>[^/]*//)[^/]*@")


def stored_spec_address(address: str) -> str:
    """Return the stored form of *address*.

    The user part (a name and a password in front of the host), the query
    string and the fragment are left out. When something was left out, a
    mark follows the rest: ``;mark=`` and a keyed one-way digest of the
    left-out text (:func:`~meho_backplane.operations._validate.compute_address_mark`).
    So two addresses that differ only in a left-out part get two stored
    forms, and neither holds the left-out text. An address with nothing to
    leave out comes back as it is. Safe to run twice.
    """
    user = ""
    rest = address
    match = _USER_PART.match(address)
    if match is not None:
        user = address[len(match.group("head")) : match.end()]
        rest = match.group("head") + address[match.end() :]
    cut = min((i for i in (rest.find("?"), rest.find("#")) if i >= 0), default=len(rest))
    left_out = user + rest[cut:]
    if not left_out:
        return address
    # Imported here: the key comes from the settings at call time.
    from meho_backplane.operations._validate import compute_address_mark

    return f"{rest[:cut]};mark={compute_address_mark(left_out)}"
