# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The clean form of the address of an imported API file.

An address can hold a secret: a user and password in front of the host
(``https://user:password@host/...``), or a token in the query string (a
signed download link). MEHO uses the address as typed for the one download
of the file. Everywhere else, MEHO uses the clean form from
:func:`clean_spec_address`: in the tags of each operation, the stored file
record, the job status, every error text and every log line.
"""

from __future__ import annotations

import re

__all__ = ["clean_spec_address"]

# The text before the first "//" holds no "/", so only a "//" right after
# the scheme starts an authority. The user part is everything up to the
# last "@" before the next "/". A "?" or "#" counts as part of the user
# part here, so a password with such a character never stays in the text.
_USER_PART = re.compile(r"^(?P<head>[^/]*//)[^/]*@")


def clean_spec_address(address: str) -> str:
    """Return *address* without its user part, query string and fragment.

    ``https://user:password@host/a.yaml?token=x#part`` becomes
    ``https://host/a.yaml``. A ``spec:`` prefix stays in front. An address
    without these parts comes back as it is, for example ``vcenter.yaml``,
    ``file:///specs/a.yaml`` or ``docs:vmware/a.yaml``. Safe to run twice.
    """
    without_user = _USER_PART.sub(r"\g<head>", address, count=1)
    for mark in ("?", "#"):
        without_user = without_user.split(mark, 1)[0]
    return without_user
