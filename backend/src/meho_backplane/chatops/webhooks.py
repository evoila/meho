# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check and use the incoming webhook address of a chat channel.

The address is a secret: who has it can post to the channel. MEHO also
sends to it from inside the network, so a wrong address could reach a
system it must not reach. The rules are strict and every doubt is a
refusal:

* Only Slack, Teams Workflows and Mattermost, each with its own address
  shape. There is no generic webhook.
* ``https`` only, with the normal certificate check.
* The exact host name and port must be on the approved list of the caller
  (:class:`WebhookRules`). The caller passes the rules of one tenant on
  each call; nothing is kept between calls.
* The name must resolve, and MEHO connects only to the addresses it
  checked. An answer that mixes public and private addresses is refused.
* A private address needs Mattermost, a listed private range, and the
  cluster's own ranges in ``MEHO_TARGET_SSRF_PROTECTED_RANGES``: without
  them MEHO cannot tell its own cluster from the customer's network.
* Loopback, link-local, cloud metadata and cluster addresses are never
  allowed. Redirects are never followed.

:func:`check_webhook` is for save and edit, :func:`send_webhook` for test
and send. Both run :func:`parse_webhook_url` and
:func:`resolve_webhook_addresses`; in a send the second one runs when the
connection opens. This is not the target address check
(``targets/ssrf_guard.py``): that one lets a name that does not resolve
pass, and the transport then dials the name.

No error text, ``repr`` or log line of this module holds the address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final
from urllib.parse import parse_qsl

import httpx

from meho_backplane.connectors._shared.pinned_transport import build_port_pinned_async_transport
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.targets.ssrf_guard import (
    _FIXED_PROTECTED_RANGES,
    TARGET_SSRF_PROTECTED_RANGES_ENV,
    _is_blocked,
    _parse_protected_ranges,
    _protected_range_of,
)

__all__ = [
    "CheckedWebhook",
    "WebhookProvider",
    "WebhookRefusedError",
    "WebhookRules",
    "WebhookSendError",
    "check_webhook",
    "parse_webhook_url",
    "resolve_webhook_addresses",
    "send_webhook",
]

type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address
type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network

#: A Teams Workflows address is often longer than 255 characters.
_MAX_URL_LENGTH: Final = 2048
#: Limit for one check, and for one whole send with its name lookup.
_TIMEOUT_SECONDS: Final = 15.0

_LABEL: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
#: A full host name. The last part starts with a letter, so no spelling of
#: an IP address passes.
_HOST: Final = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
_URL: Final = re.compile(
    r"https://(?P<host>[A-Za-z0-9.-]{1,253})(?::(?P<port>[0-9]{1,5}))?"
    r"(?P<path>/[A-Za-z0-9._~/-]*)(?:\?(?P<query>[A-Za-z0-9._~%=&+/-]+))?"
)
_CLUSTER_NAME: Final = re.compile(r".*\.(?:svc|localhost|cluster\.local)")

#: Microsoft stopped the Office 365 connector addresses of Teams in May 2026
#: and the ``logic.azure.com`` addresses of flows on 30 November 2025.
_RETIRED_TEAMS_HOST: Final = re.compile(
    r"(?:.*\.)?webhook\.office\.com|outlook\.office(?:365)?\.com|.*\.logic\.azure\.com"
)

_SLACK_PATH: Final = re.compile(r"/services/T[A-Z0-9]{2,20}/B[A-Z0-9]{2,20}/[A-Za-z0-9]{16,64}")
_TEAMS_HOST: Final = re.compile(rf"(?:{_LABEL}\.){{1,3}}environment\.api\.powerplatform\.com")
#: ``/cu/<number>`` is in the addresses Microsoft makes since June 2026.
_TEAMS_PATH: Final = re.compile(
    r"/powerautomate/automations/direct(?:/cu/[0-9]{1,4})?/workflows/[0-9a-f]{32}"
    r"/triggers/manual/paths/invoke"
)
_TEAMS_QUERY_NAMES: Final = ["api-version", "sig", "sp", "sv"]
_TEAMS_SIGNATURE: Final = re.compile(r"[A-Za-z0-9_-]{20,128}")
#: Mattermost can run below a path (``https://host/chat/hooks/<key>``).
_MATTERMOST_PATH: Final = re.compile(
    r"(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,63}){0,4}/hooks/[a-z0-9]{26}"
)

#: The only ranges a private range of the rules may lie in.
_PRIVATE_SPACE: Final[tuple[_Network, ...]] = tuple(
    ipaddress.ip_network(text)
    for text in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
#: Cloud metadata and platform services outside the link-local ranges.
_METADATA: Final[frozenset[_Address]] = frozenset(
    ipaddress.ip_address(text)
    for text in ("168.63.129.16", "100.100.100.200", "fd00:ec2::254", "fd20:ce::254")
)
_NAT64: Final = ipaddress.IPv6Network("64:ff9b::/96")


class WebhookProvider(StrEnum):
    """The chat products MEHO can send to."""

    SLACK = "slack"
    TEAMS_WORKFLOWS = "teams_workflows"
    MATTERMOST = "mattermost"


class WebhookRefusedError(FixedMessageError):
    """MEHO does not use this address. The text is fixed and never holds it."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class WebhookSendError(Exception):
    """The chat service was not reached or did not accept the message."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class WebhookRules:
    """What one tenant may send to.

    ``approved_hosts`` holds ``(host name in lower case, port)`` pairs, for
    Slack and Teams too. ``private_ranges`` opens private ranges, only for
    Mattermost.
    """

    approved_hosts: frozenset[tuple[str, int]]
    private_ranges: tuple[_Network, ...] = ()

    def __post_init__(self) -> None:
        for network in self.private_ranges:
            if not any(_inside(network, space) for space in _PRIVATE_SPACE):
                raise WebhookRefusedError(
                    "private_range_invalid",
                    "A private range for Mattermost must lie in 10.0.0.0/8, 172.16.0.0/12, "
                    "192.168.0.0/16 or fc00::/7.",
                )


@dataclass(frozen=True)
class CheckedWebhook:
    """An address with the right shape. ``url`` is a secret and not in ``repr``."""

    provider: WebhookProvider
    host: str
    port: int
    url: str = field(repr=False)


def _inside(network: _Network, space: _Network) -> bool:
    return network.version == space.version and (
        network.network_address in space and network.broadcast_address in space
    )


def _shape_refusal() -> WebhookRefusedError:
    return WebhookRefusedError(
        "shape",
        "The address does not have the form of an incoming webhook of this chat product.",
    )


def _teams_query_ok(query: str) -> bool:
    pairs = parse_qsl(query, keep_blank_values=True)
    return sorted(name for name, _ in pairs) == _TEAMS_QUERY_NAMES and bool(
        _TEAMS_SIGNATURE.fullmatch(dict(pairs)["sig"])
    )


def parse_webhook_url(provider: str, url: str) -> CheckedWebhook:
    """Check the shape of *url* for *provider*, with no name lookup."""
    if provider not in tuple(WebhookProvider):
        raise WebhookRefusedError(
            "provider", "The chat product must be slack, teams_workflows or mattermost."
        )
    provider = WebhookProvider(provider)
    match = _URL.fullmatch(url) if isinstance(url, str) and len(url) <= _MAX_URL_LENGTH else None
    if match is None:
        raise _shape_refusal()
    host, path, query = match["host"].lower(), match["path"], match["query"]
    port = 443 if match["port"] is None else int(match["port"])
    if _RETIRED_TEAMS_HOST.fullmatch(host):
        raise WebhookRefusedError(
            "retired_teams_address",
            "Microsoft has retired this kind of Teams address. Make a new one with the "
            "Workflows app in Teams.",
        )
    if not _HOST.fullmatch(host) or _CLUSTER_NAME.fullmatch(host) or not 1 <= port <= 65535:
        raise _shape_refusal()
    good: object
    if provider is WebhookProvider.SLACK:
        good = (host, port, query) == ("hooks.slack.com", 443, None) and _SLACK_PATH.fullmatch(path)
    elif provider is WebhookProvider.TEAMS_WORKFLOWS:
        good = (
            port == 443
            and _TEAMS_HOST.fullmatch(host)
            and _TEAMS_PATH.fullmatch(path)
            and _teams_query_ok(query or "")
        )
    else:
        good = query is None and _MATTERMOST_PATH.fullmatch(path)
    if not good:
        raise _shape_refusal()
    return CheckedWebhook(provider=provider, host=host, port=port, url=url)


def _lookup(host: str, port: int) -> list[_Address]:
    """Every address of *host*. No answer, or one that is no address, is a refusal."""
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        found = [ipaddress.ip_address(answer[4][0]) for answer in answers]
    except (OSError, ValueError):
        found = []
    if not found:
        raise WebhookRefusedError(
            "unresolved", "The host name of the address does not resolve, so MEHO cannot check it."
        )
    return list(dict.fromkeys(found))


def _is_never_allowed(addr: _Address) -> bool:
    """True for loopback, link-local, metadata, cluster and wrapped addresses."""
    if isinstance(addr, ipaddress.IPv6Address) and (
        addr.ipv4_mapped or addr.sixtofour or addr.teredo
    ):
        return True
    api_server = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip("[] ")
    return (
        addr in _METADATA
        or str(addr) == api_server
        or _protected_range_of(addr, _parse_protected_ranges()) is not None
    )


def _reached(addr: _Address) -> _Address:
    """The IPv4 address behind a NAT64 address, else *addr* itself."""
    if isinstance(addr, ipaddress.IPv6Address) and addr in _NAT64:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr


def resolve_webhook_addresses(
    provider: WebhookProvider, host: str, port: int, rules: WebhookRules
) -> list[str]:
    """Return the checked addresses a connection to *host* may use, never none.

    The one address check of save, edit, test and send.
    """
    if (host, port) not in rules.approved_hosts:
        raise WebhookRefusedError(
            "host_not_approved", "The host name and port of the address are not approved."
        )
    addresses = _lookup(host, port)
    reached = [_reached(addr) for addr in addresses]
    if any(_is_never_allowed(addr) for addr in (*addresses, *reached)):
        raise WebhookRefusedError(
            "protected_address",
            "The host name points to an address MEHO never sends to (its own server or "
            "cluster, or a cloud metadata service).",
        )
    private = [addr for addr in reached if _is_blocked(addr)]
    if private and len(private) != len(reached):
        raise WebhookRefusedError(
            "mixed_addresses", "The host name points to public and private addresses at once."
        )
    if private and not (
        provider is WebhookProvider.MATTERMOST
        and all(any(addr in network for network in rules.private_ranges) for addr in private)
    ):
        raise WebhookRefusedError(
            "private_address", "The host name points to a private address that is not allowed."
        )
    if private and len(_parse_protected_ranges()) == len(_FIXED_PROTECTED_RANGES):
        raise WebhookRefusedError(
            "cluster_ranges_unknown",
            "MEHO sends to a private address only when the address ranges of its own cluster "
            f"are set in {TARGET_SSRF_PROTECTED_RANGES_ENV}.",
        )
    return [str(addr) for addr in addresses]


async def check_webhook(provider: str, url: str, rules: WebhookRules) -> CheckedWebhook:
    """Check *url* before it is saved or edited. Raises :class:`WebhookRefusedError`."""
    webhook = parse_webhook_url(provider, url)
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            await asyncio.to_thread(
                resolve_webhook_addresses, webhook.provider, webhook.host, webhook.port, rules
            )
    except TimeoutError:
        raise WebhookRefusedError(
            "unresolved", "The host name of the address did not resolve in time."
        ) from None
    return webhook


async def send_webhook(
    provider: str, url: str, rules: WebhookRules, payload: Mapping[str, Any]
) -> None:
    """Check *url* again and post *payload* to it as JSON, for a test and a real send.

    Raises :class:`WebhookRefusedError` when the address is refused or
    answers with a redirect, and :class:`WebhookSendError` for every other
    answer than 2xx. The answer's text is not read.
    """
    webhook = parse_webhook_url(provider, url)

    def _resolver(host: str, port: int) -> Sequence[str]:
        return resolve_webhook_addresses(webhook.provider, host, port, rules)

    status: int | None = None
    try:
        async with (
            asyncio.timeout(_TIMEOUT_SECONDS),
            httpx.AsyncClient(
                transport=build_port_pinned_async_transport(_resolver),
                follow_redirects=False,
                trust_env=False,
                timeout=_TIMEOUT_SECONDS,
            ) as client,
            client.stream("POST", webhook.url, json=dict(payload)) as response,
        ):
            status = response.status_code
    except (httpx.HTTPError, TimeoutError):
        # Raised below, outside this block: an httpx error holds the request
        # with the address, and must not hang on MEHO's error.
        pass
    if status is None:
        raise WebhookSendError("The chat service could not be reached over a trusted connection.")
    if 300 <= status < 400:
        raise WebhookRefusedError(
            "redirect", "The chat service answered with a redirect, which MEHO does not follow."
        )
    if not 200 <= status < 300:
        raise WebhookSendError(
            f"The chat service answered with status {status}.", status_code=status
        )
