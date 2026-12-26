# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Which addresses the company login may use.

Keycloak runs inside the cluster and calls the discovery address of the company
login, and then the addresses that the discovery document names. It sends the
client secret to one of them. So each address is HTTPS, and one that Keycloak
calls is public or on the install's list of trusted private networks: the same
list and the same check as for targets
(:mod:`meho_backplane.targets.ssrf_guard`). A company login in your own network
works when that network is on the list.

A name that does not resolve is refused, because nobody can say where it points.
Keycloak (its Java runtime) looks the name up again itself, later. A DNS record
that changes in between is not caught here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Final
from urllib.parse import urlsplit

from meho_backplane.targets.ssrf_guard import screen_and_resolve

__all__ = ["AddressRefusedError", "check_discovered", "check_https"]

# What the discovery document names, by Keycloak's own key. Keycloak calls the
# first ones itself. The person's browser opens the others.
_KEYCLOAK_CALLS: Final = ("tokenUrl", "userInfoUrl", "jwksUrl", "tokenIntrospectionUrl")
_BROWSER_OPENS: Final = ("authorizationUrl", "logoutUrl")


class AddressRefusedError(Exception):
    """An address the company login may not use, as one plain sentence."""


async def check_https(address: str, what: str, *, keycloak_calls: bool = True) -> None:
    """Refuse *address* unless it is HTTPS and, when Keycloak calls it, not private."""
    # First, because urlsplit drops some of these without a word, and a browser
    # reads a backslash as a slash.
    if "\\" in address or any(char == " " or not char.isprintable() for char in address):
        raise AddressRefusedError(f"{what} holds a space, a control character or a backslash")
    try:
        parts = urlsplit(address)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise AddressRefusedError(f"{what} is not a web address") from None
    if parts.scheme != "https" or not host:
        raise AddressRefusedError(f"{what} does not start with https:// and a host name")
    if "@" in parts.netloc:
        raise AddressRefusedError(f"{what} holds a user name or a password")
    if port == 0:
        raise AddressRefusedError(f"{what} has port 0")
    if not keycloak_calls:
        return
    try:
        # In a thread: the DNS lookup blocks.
        found = await asyncio.to_thread(
            screen_and_resolve,
            f"[{host}]" if ":" in host else host,
            port if port is not None else 443,
        )
    except ValueError as exc:
        # The guard's own text: it names the setting, never the address found.
        raise AddressRefusedError(f"{what} is refused: {exc}") from None
    if not found:
        raise AddressRefusedError(f"{what} has a host name that MEHO cannot look up in DNS")


async def check_discovered(found: Mapping[str, str]) -> None:
    """Check every address that the discovery document names."""
    for key in (*_KEYCLOAK_CALLS, *_BROWSER_OPENS):
        if key in found:
            await check_https(
                found[key],
                f"the {key} of the company login's discovery document",
                keycloak_calls=key in _KEYCLOAK_CALLS,
            )
