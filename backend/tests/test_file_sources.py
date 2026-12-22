# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Named file sources: the address check and the connect-time screen."""

from __future__ import annotations

import ast
import ipaddress
import traceback
from pathlib import Path

import httpx
import pytest

from meho_backplane.connectors._shared import dial_guard
from meho_backplane.connectors._shared.dial_guard import screen_dial_addresses
from meho_backplane.connectors._shared.file_sources import (
    FileSource,
    FileSourceError,
    file_source_resolver,
    file_source_transport,
    file_sources_from_hosts,
    file_sources_from_map,
    resolve_file_source,
)
from meho_backplane.targets import ssrf_guard
from meho_backplane.targets.ssrf_guard import (
    TargetDestinationBlockedError,
    assert_public_destination,
    screen_and_resolve,
)

BASE = "https://files.example.com/isos"
SOURCES = file_sources_from_map({"isos": BASE})


def _rule(url: str, sources: list[FileSource] = SOURCES) -> str:
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(url, sources)
    return caught.value.rule


# --- accepted -------------------------------------------------------------


def test_address_under_map_source_is_accepted() -> None:
    source = resolve_file_source(f"{BASE}/a/b.iso?token=abc", SOURCES)
    assert source.name == "isos"
    assert source.base.port == 443
    assert source.private_network_allowed is False


def test_address_under_host_list_source_is_accepted() -> None:
    sources = file_sources_from_hosts(["files.example.com", "mirror.example.com:8443"])
    assert resolve_file_source("https://files.example.com/x/y.bin", sources).name == (
        "files.example.com"
    )
    assert resolve_file_source("https://MIRROR.example.com:8443/y.bin", sources).base.port == 8443


def test_longest_path_prefix_wins() -> None:
    sources = file_sources_from_map({"all": "https://files.example.com", "isos": BASE + "/"})
    assert resolve_file_source(f"{BASE}/x.iso", sources).name == "isos"
    assert resolve_file_source("https://files.example.com/other", sources).name == "all"


def test_the_source_with_most_path_parts_wins() -> None:
    sources = file_sources_from_map(
        {
            "files": "https://files.example.com/fil%65%73",
            "files-a": "https://files.example.com/files/a",
        }
    )
    assert resolve_file_source("https://files.example.com/files/a/report", sources).name == (
        "files-a"
    )
    assert resolve_file_source("https://files.example.com/files/b", sources).name == "files"


# --- refused --------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "rule"),
    [
        (f"{BASE}/../secret", "path_dots"),
        (f"{BASE}/./x", "path_dots"),
        (f"{BASE}/%2e%2e/secret", "path_dots"),
        (f"{BASE}/%252e%252e/secret", "path_dots"),
        (f"{BASE}/%25252e%25252e/secret", "path_dots"),
        (f"{BASE}/..;x/secret", "path_dots"),
        (f"{BASE}/a/%2e%2e%2fsecret", "path_dots"),
        (f"{BASE}/a/..%5csecret", "path_dots"),
        (f"{BASE}/a%zz", "path_undecodable"),
        (f"{BASE}/a%", "path_undecodable"),
        (f"{BASE}/%ff", "path_undecodable"),
        (
            f"{BASE}/%" + "25" * 8 + "61",
            "path_undecodable",
        ),
        ("https://user@files.example.com/isos/a", "userinfo"),
        ("https://user:pw@files.example.com/isos/a", "userinfo"),
        (f"{BASE}/a#part", "fragment"),
        (f"{BASE}/a#", "fragment"),
        ("https://files.example.com:8443/isos/a", "no_source"),
        ("http://files.example.com/isos/a", "no_source"),
        ("https://other.example.com/isos/a", "no_source"),
        ("https://files.example.com/isos-evil/a", "path_outside_source"),
        ("https://files.example.com/isosx", "path_outside_source"),
        ("https://files.example.com/", "path_outside_source"),
        ("https://files.example.com/isos%2Fa.iso", "path_outside_source"),
        ("https://files.example.com/isos%252Fa.iso", "path_outside_source"),
        ("ftp://files.example.com/isos/a", "scheme"),
        ("file:///etc/passwd", "scheme"),
        ("//files.example.com/isos/a", "scheme"),
        ("https:///isos/a", "unparseable"),
        ("https://files.example.com:99999/isos/a", "unparseable"),
        (f"{BASE}/a b", "unparseable"),
        ("", "unparseable"),
    ],
)
def test_refused_before_any_connection(url: str, rule: str) -> None:
    assert _rule(url) == rule


def test_no_sources_refuses_everything() -> None:
    assert _rule(f"{BASE}/a", []) == "no_source"


@pytest.mark.parametrize(
    "entries",
    [["https://files.example.com"], ["files.example.com/x"], ["u@files.example.com"], [""]],
)
def test_host_list_reader_refuses_non_hosts(entries: list[str]) -> None:
    with pytest.raises(FileSourceError) as caught:
        file_sources_from_hosts(entries)
    assert caught.value.rule == "bad_source"


@pytest.mark.parametrize(
    "address",
    [
        "ftp://files.example.com/x",
        "https://u:p@files.example.com/",
        "https://files.example.com/a/../b",
        "https://files.example.com/?q=1",
        "not a url",
    ],
)
def test_map_reader_refuses_bad_base(address: str) -> None:
    with pytest.raises(FileSourceError) as caught:
        file_sources_from_map({"x": address})
    assert caught.value.rule == "bad_source"


def test_error_text_never_holds_the_address_or_query() -> None:
    needle = "needle-value"
    urls = [
        f"https://user:{needle}@files.example.com/isos/a",
        f"https://files.example.com:8443/isos/a?token={needle}",
        f"https://other.example.com/isos/%252e%252e/a?token={needle}",
        f"https://files.example.com/isos/a?token={needle}#frag",
        f"ftp://files.example.com/isos/a?token={needle}",
        f"https://files.example.com/other/a?token={needle}",
        f"https://files.example.com/isos/a%zz?token={needle}",
    ]
    for url in urls:
        with pytest.raises(FileSourceError) as caught:
            resolve_file_source(url, SOURCES)
        text = f"{caught.value} {caught.value!r} {caught.value.args}"
        assert needle not in text
        assert "files.example.com" not in text
        assert "token" not in text


# --- address guard --------------------------------------------------------


def _resolving_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    monkeypatch.setattr(
        ssrf_guard, "_resolve_addrs", lambda host: [ipaddress.ip_address(a) for a in addresses]
    )


@pytest.fixture(autouse=True)
def _no_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ssrf_guard.TARGET_SSRF_ALLOWLIST_ENV, raising=False)


def test_private_address_is_refused_unless_the_source_allows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = file_sources_from_map({"a": BASE})[0]
    open_ = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    for private in ("192.168.1.5", "10.0.0.7", "172.16.4.4", "fd00::5"):
        _resolving_to(monkeypatch, private)
        with pytest.raises(FileSourceError, match="private_network_allowed"):
            file_source_resolver(closed)("files.example.com", 443)
        assert file_source_resolver(open_)("files.example.com", 443) == [private]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "169.254.1.1",
        "fe80::1",
        "100.64.0.1",
        "0.0.0.0",
        "fd00:ec2::254",
        "fd00:ec2::23",
    ],
)
def test_loopback_link_local_and_metadata_are_refused_even_when_private_is_allowed(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    open_ = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    _resolving_to(monkeypatch, address)
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(open_)("files.example.com", 443)
    assert caught.value.rule == "address_blocked"


def test_one_private_answer_among_public_ones_needs_the_source_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolving_to(monkeypatch, "93.184.216.34", "192.168.1.5")
    closed = file_sources_from_map({"a": BASE})[0]
    open_ = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    with pytest.raises(FileSourceError):
        file_source_resolver(closed)("files.example.com", 443)
    assert file_source_resolver(open_)("files.example.com", 443) == [
        "93.184.216.34",
        "192.168.1.5",
    ]


@pytest.mark.parametrize(
    "listed",
    ["169.254.0.0/16", "169.254.169.254", "127.0.0.0/8", "fd00:ec2::/32", "10.0.0.0/8"],
)
@pytest.mark.parametrize("private_allowed", [False, True])
def test_a_listed_network_never_opens_a_blocked_address_for_a_file_source(
    monkeypatch: pytest.MonkeyPatch, listed: str, private_allowed: bool
) -> None:
    monkeypatch.setenv(ssrf_guard.TARGET_SSRF_ALLOWLIST_ENV, listed)
    source = file_sources_from_map({"a": BASE}, private_network_allowed=private_allowed)[0]
    network = ipaddress.ip_network(listed, strict=False)
    blocked = str(network.network_address + 1) if network.num_addresses > 1 else str(network[0])
    if private_allowed and blocked.startswith("10."):
        blocked = "169.254.169.254"
    _resolving_to(monkeypatch, blocked)
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(source)("files.example.com", 443)
    assert caught.value.rule == "address_blocked"


def test_a_listed_host_name_is_still_resolved_and_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ssrf_guard.TARGET_SSRF_ALLOWLIST_ENV, "files.example.com")
    source = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    _resolving_to(monkeypatch, "169.254.169.254")
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(source)("files.example.com", 443)
    assert caught.value.rule == "address_blocked"
    # A public answer is dialed by its checked address, never by the name.
    _resolving_to(monkeypatch, "93.184.216.34")
    assert file_source_resolver(source)("files.example.com", 443) == ["93.184.216.34"]


def test_a_host_name_that_does_not_resolve_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolving_to(monkeypatch)
    source = file_sources_from_map({"a": BASE})[0]
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(source)("files.example.com", 443)
    assert caught.value.rule == "address_blocked"


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("other.example.com", 443),
        ("files.example.com", 8443),
        ("10.0.0.7", 443),
        ("files.example.com.evil.example", 443),
    ],
)
def test_a_connection_to_another_host_or_port_is_refused(
    monkeypatch: pytest.MonkeyPatch, host: str, port: int
) -> None:
    _resolving_to(monkeypatch, "93.184.216.34")
    source = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(source)(host, port)
    assert caught.value.rule == "other_host"


def test_the_source_host_matches_in_any_case_and_with_a_trailing_dot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolving_to(monkeypatch, "93.184.216.34")
    source = file_sources_from_map({"a": "https://Files.Example.com:8443/x"})[0]
    assert file_source_resolver(source)("files.example.com.", 8443) == ["93.184.216.34"]
    v6 = file_sources_from_map({"a": "https://[2001:db8::1]/"})[0]
    with pytest.raises(FileSourceError) as caught:
        file_source_resolver(v6)("2001:db8::1", 443)
    assert caught.value.rule == "address_blocked"


@pytest.mark.parametrize(
    ("configured", "requested", "expected"),
    [
        ("files.example.com.", "files.example.com", "93.184.216.34"),
        ("files.example.com", "files.example.com.", "10.0.0.7"),
    ],
)
def test_the_lookup_uses_the_source_spelling_of_the_host(
    monkeypatch: pytest.MonkeyPatch, configured: str, requested: str, expected: str
) -> None:
    answers = {"files.example.com.": "93.184.216.34", "files.example.com": "10.0.0.7"}
    looked_up: list[str] = []

    def _resolve(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        looked_up.append(host)
        return [ipaddress.ip_address(answers[host])]

    monkeypatch.setattr(ssrf_guard, "_resolve_addrs", _resolve)
    source = file_sources_from_map({"a": f"https://{configured}/x"}, private_network_allowed=True)[
        0
    ]
    assert resolve_file_source(f"https://{requested}/x/a.iso", [source]) is source
    assert file_source_resolver(source)(requested, 443) == [expected]
    assert looked_up == [configured]


def test_public_address_passes_for_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolving_to(monkeypatch, "93.184.216.34")
    closed = file_sources_from_map({"a": BASE})[0]
    assert file_source_resolver(closed)("files.example.com", 443) == ["93.184.216.34"]


# --- other callers of the guard are unchanged -----------------------------


@pytest.mark.parametrize("address", ["10.0.0.7", "192.168.1.5", "172.16.4.4", "fd00::5"])
def test_existing_callers_still_refuse_private_addresses(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    _resolving_to(monkeypatch, address)
    with pytest.raises(TargetDestinationBlockedError):
        assert_public_destination("files.example.com")
    with pytest.raises(TargetDestinationBlockedError):
        screen_and_resolve("files.example.com", 443)
    with pytest.raises(TargetDestinationBlockedError):
        screen_dial_addresses("files.example.com", 443)
    assert dial_guard.screen_dial_addresses is screen_dial_addresses


def test_source_flag_does_not_change_the_install_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolving_to(monkeypatch, "192.168.1.5")
    open_ = file_sources_from_map({"a": BASE}, private_network_allowed=True)[0]
    assert file_source_resolver(open_)("files.example.com", 443) == ["192.168.1.5"]
    with pytest.raises(TargetDestinationBlockedError):
        assert_public_destination("files.example.com")


# --- the kit --------------------------------------------------------------


def test_formatted_traceback_never_holds_the_address() -> None:
    secret = "dummy-secret-77"
    urls = [
        f"https://files.example.com:{secret}/isos/a",
        f"https://[{secret}/isos/a",
        f"https://files.example.com/isos/%ff{secret}",
    ]
    for url in urls:
        with pytest.raises(FileSourceError) as caught:
            resolve_file_source(url, SOURCES)
        assert secret not in "".join(traceback.format_exception(caught.value))
    for bad_base in (f"https://files.example.com:{secret}/", f"https://[{secret}/"):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map({"a": bad_base})
        assert secret not in "".join(traceback.format_exception(caught.value))


def test_host_list_reader_refuses_a_bare_string() -> None:
    with pytest.raises(FileSourceError) as caught:
        file_sources_from_hosts("files.example.com")
    assert caught.value.rule == "bad_source"


def test_map_reader_refuses_a_value_that_is_not_a_map() -> None:
    for value in ("https://files.example.com/", ["https://files.example.com/"]):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map(value)  # type: ignore[arg-type]
        assert caught.value.rule == "bad_source"


async def test_kit_transport_connects_only_to_checked_addresses_of_the_source() -> None:
    """No connection is opened: each case is refused first."""
    closed = file_sources_from_map({"a": "http://10.0.0.7/files"})[0]
    open_ = file_sources_from_map({"a": "http://127.0.0.1/files"}, private_network_allowed=True)[0]
    public = file_sources_from_map({"a": "http://192.0.2.10/files"})[0]
    cases = [
        (closed, "http://10.0.0.7/files/a.iso", "address_blocked"),
        (open_, "http://127.0.0.1/files/a.iso", "address_blocked"),
        (public, "http://192.0.2.10:8080/files/a.iso", "other_host"),
        (public, "http://10.0.0.8/files/a.iso", "other_host"),
    ]
    for source, url, rule in cases:
        async with httpx.AsyncClient(transport=file_source_transport(source)) as client:
            with pytest.raises(FileSourceError) as caught:
                await client.get(url)
        assert caught.value.rule == rule


def _fake_server_redirecting_to(monkeypatch: pytest.MonkeyPatch, location: str) -> list[str]:
    """Put a fake server under the public transport: it answers every request with a redirect.

    The fake replaces the step that sends a request on a new or a reused
    connection, so it sees only the requests that passed the check.
    """
    seen: list[str] = []

    async def _send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": location})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _send)
    return seen


@pytest.mark.parametrize(
    ("location", "rule"),
    [
        ("https://files.example.com/other/a.iso", "path_outside_source"),
        ("https://files.example.com/isosx/a.iso", "path_outside_source"),
        ("https://files.example.com/isos/%252e%252e/etc/a", "path_dots"),
        ("https://files.example.com/isos%2Fa.iso", "path_outside_source"),
        ("https://files.example.com/isos%2fsub/a.iso", "path_outside_source"),
        ("https://files.example.com/isos%252Fa.iso", "path_outside_source"),
        ("https://files.example.com/is%256Fs/a.iso", "path_outside_source"),
        ("http://files.example.com:443/isos/a.iso", "other_host"),
        ("http://files.example.com/isos/a.iso", "other_host"),
        ("https://other.example.com/isos/a.iso", "other_host"),
    ],
)
async def test_a_redirect_is_checked_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch, location: str, rule: str
) -> None:
    source = file_sources_from_map({"isos": BASE})[0]
    seen = _fake_server_redirecting_to(monkeypatch, location)
    transport = file_source_transport(source)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(FileSourceError) as caught:
            await client.get(f"{BASE}/a.iso")
    assert caught.value.rule == rule
    assert seen == [f"{BASE}/a.iso"]


def test_the_path_check_decodes_each_part_once() -> None:
    assert _rule("https://files.example.com/is%256Fs/a.iso") == "path_outside_source"


def test_an_encoded_letter_under_the_source_is_accepted() -> None:
    assert resolve_file_source(f"{BASE}/%61.iso", SOURCES) is SOURCES[0]
    assert resolve_file_source("https://files.example.com/is%6Fs/a.iso", SOURCES) is SOURCES[0]
    # Genuine 8-round nested encoding stabilizes on round 8 and is accepted; 9 rounds fails.
    assert resolve_file_source(f"{BASE}/%" + "25" * 7 + "61", SOURCES) is SOURCES[0]
    assert _rule(f"{BASE}/%" + "25" * 8 + "61") == "path_undecodable"


async def test_a_redirect_under_the_source_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    source = file_sources_from_map({"isos": BASE})[0]
    seen = _fake_server_redirecting_to(monkeypatch, f"{BASE}/b.iso")
    transport = file_source_transport(source)
    async with httpx.AsyncClient(
        transport=transport, follow_redirects=True, max_redirects=1
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            await client.get(f"{BASE}/a.iso")
    assert seen == [f"{BASE}/a.iso", f"{BASE}/b.iso"]


@pytest.mark.parametrize(
    ("base", "address"),
    [
        ("https://files.example.com/café", "https://files.example.com/café/report"),
        ("https://files.example.com/caf%C3%A9", "https://files.example.com/café/report"),
        ("https://files.example.com/café", "https://files.example.com/caf%C3%A9/report"),
    ],
)
async def test_a_file_under_a_folder_the_client_encodes_is_fetched(
    monkeypatch: pytest.MonkeyPatch, base: str, address: str
) -> None:
    source = file_sources_from_map({"files": base})[0]
    assert resolve_file_source(address, [source]) is source
    seen: list[str] = []

    async def _send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"file")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _send)
    async with httpx.AsyncClient(transport=file_source_transport(source)) as client:
        response = await client.get(address)
    assert response.content == b"file"
    assert seen == ["https://files.example.com/caf%C3%A9/report"]


def test_a_setting_the_client_cannot_write_is_a_bad_source() -> None:
    with pytest.raises(FileSourceError) as caught:
        file_sources_from_map({"files": BASE, "other": "https://files.example.com/a\ud800"})
    assert caught.value.rule == "bad_source"
    assert caught.value.__cause__ is None


def test_an_address_the_client_cannot_write_is_refused_by_name() -> None:
    needle = "needle-value"
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(f"{BASE}/{needle}\ud800.iso", SOURCES)
    assert caught.value.rule == "path_undecodable"
    text = "".join(traceback.format_exception(caught.value))
    assert needle not in text
    assert "UnicodeEncodeError" not in text


async def test_kit_transport_checks_each_request_before_it_connects() -> None:
    """The transport refuses a request outside the source before any connection."""
    public = file_sources_from_map({"a": "https://192.0.2.10/files"})[0]
    cases = [
        ("https://192.0.2.10/other/a.iso", "path_outside_source"),
        ("http://192.0.2.10:443/files/a.iso", "other_host"),
    ]
    for url, rule in cases:
        async with httpx.AsyncClient(transport=file_source_transport(public)) as client:
            with pytest.raises(FileSourceError) as caught:
                await client.get(url)
        assert caught.value.rule == rule


# --- Single client-spelling tests (Rows A-G + AST guard) ------------------

_NEEDLE = "zqneedle"

_TEXT_CLASSES: list[tuple[str, str, str | None, str | None]] = [
    ("high-surrogate", "\ud800", "bad_source", "path_undecodable"),
    ("low-surrogate", "\udc00", "bad_source", "path_undecodable"),
    ("nonchar-fffe", "\ufffe", None, None),
    ("nonchar-ffff", "\uffff", None, None),
    ("nonchar-10ffff", "\U0010ffff", None, None),
    ("ctrl-nul", "\x00", "bad_source", "unparseable"),
    ("ctrl-01", "\x01", "bad_source", "unparseable"),
    ("ctrl-tab", "\t", "bad_source", "unparseable"),
    ("ctrl-del", "\x7f", "bad_source", "unparseable"),
    ("line-sep-2028", "\u2028", None, None),
    ("non-nfc", "e\u0301", None, None),
    ("bare-percent", "%", "bad_source", "path_undecodable"),
    ("short-percent", "%2", "bad_source", "path_undecodable"),
    ("bad-hex-percent", "%zz", "bad_source", "path_undecodable"),
    ("encoded-surrogate", "%ED%A0%80", "bad_source", "path_undecodable"),
    ("encoded-bad-utf8", "%FF", "bad_source", "path_undecodable"),
    ("long-70k", "a" * 70_000, "bad_source", "path_undecodable"),
]


def _assert_no_needle_in_exc(caught: pytest.ExceptionInfo[FileSourceError]) -> None:
    tb = "".join(traceback.format_exception(caught.value))
    assert _NEEDLE not in str(caught.value)
    assert _NEEDLE not in tb
    assert "files.example.com" not in str(caught.value)


def test_row_a1_host_list_refuses_surrogate_path() -> None:
    host_sources = file_sources_from_hosts(["files.example.com"])
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(f"https://files.example.com/{_NEEDLE}\ud800.iso", host_sources)
    assert caught.value.rule == "path_undecodable"
    _assert_no_needle_in_exc(caught)


@pytest.mark.parametrize(
    "base_url",
    ["https://files.example.com", "https://files.example.com/"],
)
def test_row_a2_empty_prefix_map_source_refuses_surrogate_path(base_url: str) -> None:
    map_sources = file_sources_from_map({"s": base_url})
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(f"https://files.example.com/{_NEEDLE}\ud800.iso", map_sources)
    assert caught.value.rule == "path_undecodable"
    _assert_no_needle_in_exc(caught)


def test_row_a3_host_list_refuses_70000_char_path() -> None:
    host_sources = file_sources_from_hosts(["files.example.com"])
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(
            f"https://files.example.com/{_NEEDLE}" + "a" * 70_000,
            host_sources,
        )
    assert caught.value.rule == "path_undecodable"
    _assert_no_needle_in_exc(caught)


@pytest.mark.parametrize(
    ("class_name", "sample", "setting_rule", "addr_rule"),
    _TEXT_CLASSES,
    ids=[row[0] for row in _TEXT_CLASSES],
)
def test_rows_a_text_classes_across_setting_prefix_and_host_list(
    class_name: str, sample: str, setting_rule: str | None, addr_rule: str | None
) -> None:
    del class_name
    prefix_sources = file_sources_from_map({"isos": BASE})
    host_sources = file_sources_from_hosts(["files.example.com"])

    if setting_rule is not None:
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map({"s": f"https://files.example.com/{_NEEDLE}{sample}"})
        assert caught.value.rule == setting_rule
        _assert_no_needle_in_exc(caught)
    else:
        built = file_sources_from_map({"s": f"https://files.example.com/{_NEEDLE}{sample}"})
        assert len(built) == 1

    for src_list, prefix in ((prefix_sources, "/isos/"), (host_sources, "/")):
        url = f"https://files.example.com{prefix}{_NEEDLE}{sample}.iso"
        if addr_rule is not None:
            with pytest.raises(FileSourceError) as caught:
                resolve_file_source(url, src_list)
            assert caught.value.rule == addr_rule
            _assert_no_needle_in_exc(caught)
        else:
            assert resolve_file_source(url, src_list) is src_list[0]


@pytest.mark.parametrize(
    ("class_name", "sample", "setting_rule", "addr_rule"),
    _TEXT_CLASSES,
    ids=[row[0] for row in _TEXT_CLASSES],
)
def test_rows_b_query_text_classes(
    class_name: str, sample: str, setting_rule: str | None, addr_rule: str | None
) -> None:
    del class_name, setting_rule, addr_rule
    prefix_sources = file_sources_from_map({"isos": BASE})
    host_sources = file_sources_from_hosts(["files.example.com"])
    url = f"https://files.example.com/isos/a.iso?{_NEEDLE}={sample}"

    can_write = True
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in sample):
        can_write = False
    else:
        try:
            httpx.URL(url)
        except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
            can_write = False

    for src_list in (prefix_sources, host_sources):
        if not can_write:
            with pytest.raises(FileSourceError) as caught:
                resolve_file_source(url, src_list)
            assert caught.value.rule == "unparseable"
            _assert_no_needle_in_exc(caught)
        else:
            assert resolve_file_source(url, src_list) is src_list[0]


@pytest.mark.parametrize(
    ("host", "must_be_bad_source"),
    [
        (f"fi{_NEEDLE}\ud800les.example.com", True),
        (f"{_NEEDLE}%20.example.com", False),
        (f"{_NEEDLE}\u2028.example.com", False),
        (f"{_NEEDLE}\ufffe.example.com", False),
        (f"{_NEEDLE}e\u0301.example.com", False),
        ("a" * 64 + ".example.com", False),
        ("xn--zz-.example.com", False),
        ("a..example.com", False),
        ("a" * 70_000, True),
    ],
)
def test_rows_c_host_edge_cases(host: str, must_be_bad_source: bool) -> None:
    for fn in (
        lambda: file_sources_from_map({"s": f"https://{host}/isos"}),
        lambda: file_sources_from_hosts([host]),
    ):
        if must_be_bad_source:
            with pytest.raises(FileSourceError) as caught:
                fn()
            assert caught.value.rule == "bad_source"
            _assert_no_needle_in_exc(caught)
        else:
            try:
                built = fn()
            except FileSourceError as exc:
                assert exc.rule == "bad_source"
            else:
                assert len(built) == 1


@pytest.mark.parametrize(
    ("class_name", "sample", "setting_rule", "addr_rule"),
    _TEXT_CLASSES,
    ids=[row[0] for row in _TEXT_CLASSES],
)
def test_rows_d_userinfo_fragment_and_other_host(
    class_name: str, sample: str, setting_rule: str | None, addr_rule: str | None
) -> None:
    del class_name, setting_rule, addr_rule
    prefix_sources = file_sources_from_map({"isos": BASE})
    host_sources = file_sources_from_hosts(["files.example.com"])
    for src_list in (prefix_sources, host_sources):
        for url, allowed_rules in (
            (
                f"https://{_NEEDLE}{sample}@files.example.com/isos/a.iso",
                {"userinfo", "unparseable"},
            ),
            (
                f"https://files.example.com/isos/a.iso#{_NEEDLE}{sample}",
                {"fragment", "unparseable"},
            ),
            (
                f"https://other-{_NEEDLE}{sample}.example.com/isos/a.iso",
                {"no_source", "unparseable"},
            ),
        ):
            with pytest.raises(FileSourceError) as caught:
                resolve_file_source(url, src_list)
            assert caught.value.rule in allowed_rules
            _assert_no_needle_in_exc(caught)


def test_rows_e_invalid_inputs_raise_rule_names() -> None:
    assert file_sources_from_map({}) == []
    assert file_sources_from_hosts([]) == []
    for bad_map in ([], "https://files.example.com", None):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map(bad_map)  # type: ignore[arg-type]
        assert caught.value.rule == "bad_source"
    for bad_key in (1, None, b"s", ""):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map({bad_key: BASE})  # type: ignore[dict-item]
        assert caught.value.rule == "bad_source"
    for bad_val in (
        None,
        1,
        [],
        b"https://files.example.com",
        {},
        "https://files.example.com:abc/a",
        "https://files.example.com:99999/a",
        "https://files.example.com:-1/a",
        "https://[abc]/a",
        "https://[192.0.2.1]/a",
        "https://[::1/a",
    ):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_map({"s": bad_val})  # type: ignore[dict-item]
        assert caught.value.rule == "bad_source"
    for bad_host_entry in (
        None,
        1,
        b"files.example.com",
        "files.example.com\x00",
        "files.example.com:abc",
        "files.example.com:99999",
        "[abc]",
    ):
        with pytest.raises(FileSourceError) as caught:
            file_sources_from_hosts([bad_host_entry])  # type: ignore[list-item]
        assert caught.value.rule == "bad_source"
    with pytest.raises(FileSourceError) as caught:
        file_sources_from_hosts(b"files.example.com")  # type: ignore[arg-type]
    assert caught.value.rule == "bad_source"
    for bad_addr in (
        None,
        1,
        b"https://files.example.com/a",
        "",
        "https://files.example.com:abc/a",
        "https://files.example.com:99999/a",
        "https://[abc]/a",
    ):
        with pytest.raises(FileSourceError) as caught:
            resolve_file_source(bad_addr, SOURCES)  # type: ignore[arg-type]
        assert caught.value.rule == "unparseable"
    with pytest.raises(FileSourceError) as caught:
        resolve_file_source(f"{BASE}/a.iso", [])
    assert caught.value.rule == "no_source"


async def test_rows_f_transport_redirects_and_dot_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix_source = file_sources_from_map({"isos": BASE})[0]
    host_source = file_sources_from_hosts(["files.example.com"])[0]

    # Redirects with Latin-1 / UTF-8 / 0xFF raw header bytes are sent under the source
    for loc_bytes in (b"/isos/caf\xe9.iso", b"/isos/caf\xc3\xa9.iso", b"/isos/\xff.iso"):
        seen: list[str] = []

        async def _send_once(
            self: httpx.AsyncHTTPTransport,
            request: httpx.Request,
            _loc: bytes = loc_bytes,
            _seen: list[str] = seen,
        ) -> httpx.Response:
            _seen.append(str(request.url))
            if len(_seen) == 1:
                return httpx.Response(302, headers=[(b"location", _loc)])
            return httpx.Response(200, content=b"ok")

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _send_once)
        async with httpx.AsyncClient(
            transport=file_source_transport(prefix_source), follow_redirects=True
        ) as client:
            resp = await client.get(f"{BASE}/start.iso")
        assert resp.status_code == 200
        assert len(seen) == 2

    # Redirect with invalid percent encodings -> path_undecodable
    for bad_loc in ("/isos/%ED%A0%80", "/isos/%", "/isos/%zz", "/isos/%FF"):
        _fake_server_redirecting_to(monkeypatch, bad_loc)
        async with httpx.AsyncClient(
            transport=file_source_transport(prefix_source), follow_redirects=True
        ) as client:
            with pytest.raises(FileSourceError) as caught:
                await client.get(f"{BASE}/start.iso")
        assert caught.value.rule == "path_undecodable"

    # Redirect with dot parts: prefix source refuses path_outside_source; host-list sends
    _fake_server_redirecting_to(monkeypatch, "/isos/../etc/a")
    async with httpx.AsyncClient(
        transport=file_source_transport(prefix_source), follow_redirects=True
    ) as client:
        with pytest.raises(FileSourceError) as caught:
            await client.get(f"{BASE}/start.iso")
    assert caught.value.rule == "path_outside_source"

    seen_host: list[str] = []

    async def _send_host(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen_host.append(str(request.url))
        if len(seen_host) == 1:
            return httpx.Response(302, headers={"Location": "/isos/../etc/a"})
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _send_host)
    async with httpx.AsyncClient(
        transport=file_source_transport(host_source), follow_redirects=True
    ) as client:
        resp = await client.get("https://files.example.com/isos/start.iso")
    assert resp.status_code == 200
    assert seen_host[-1] == "https://files.example.com/etc/a"


def test_rows_g_good_settings_and_addresses_accepted() -> None:
    good_bases = [
        "https://files.example.com/isos",
        "https://files.example.com/isos/",
        "https://files.example.com",
        "https://files.example.com/a/b/c/d",
        "https://files.example.com:8443/isos",
        "http://files.example.com/isos",
        "https://192.0.2.10/isos",
        "https://[2001:db8::1]/isos",
        "https://files.example.com/is%6Fs",
        "https://files.example.com/my%20isos",
        "https://files.example.com/café",
        "https://files.example.com/caf%C3%A9",
        "https://files.example.com/a{b}",
        'https://files.example.com/a"b',
        "https://files.example.com/a<b>",
        "https://files.example.com/a`b",
        "https://files.example.com/!$&'()*+,;=",
        "https://files.example.com/a:b@c",
        "https://files.example.com/a|b^c",
        "https://files.example.com/a[b]",
        "https://files.example.com/a\\b",
        "https://files.example.com/~-_.",
        "https://files.example.com/文件",
        "https://files.example.com/📦",
        "https://files.example.com/a%2Fb",
        "https://files.example.com./isos",
        "https://FILES.EXAMPLE.COM/isos",
        "https://files.example.com/",
    ]
    suffixes = [
        "/file.iso",
        "/sub/dir/file.iso",
        "/file.iso?v=1&k=2",
        "/café.iso",
        "/my%20file.iso",
        "/a{b}.iso",
        "/📦.iso",
    ]
    for base in good_bases:
        src = file_sources_from_map({"s": base})
        trimmed = base.rstrip("/")
        for suffix in suffixes:
            assert resolve_file_source(f"{trimmed}{suffix}", src) is src[0]

    hosts = file_sources_from_hosts(
        [
            "files.example.com",
            "files.example.com:8443",
            "192.0.2.10",
            "[2001:db8::1]:8443",
            "FILES.EXAMPLE.COM.",
        ]
    )
    assert len(hosts) == 5


def test_check_request_accepts_unicode_path_that_expands_past_client_text_limit() -> None:
    """A valid Unicode path must not fail transport re-check after percent-encoding expands it."""
    from meho_backplane.connectors._shared.file_sources import _check_request

    sources = file_sources_from_map({"isos": "https://files.example.com/isos/"})
    raw_url = "https://files.example.com/isos/" + ("📦" * 6000) + ".iso"
    source = resolve_file_source(raw_url, sources)
    req = httpx.Request("GET", raw_url)
    assert len(str(req.url)) > 65536
    _check_request(req.url, source)


@pytest.mark.parametrize("bad_host", ["a..example.com", ("a" * 64) + ".example.com"])
def test_file_source_resolver_fails_closed_on_idna_invalid_host(bad_host: str) -> None:
    """Hosts whose DNS encoding fails in getaddrinfo raise FileSourceError without leaking host."""
    source = file_sources_from_hosts([bad_host])[0]
    resolver = file_source_resolver(source)
    with pytest.raises(FileSourceError) as exc_info:
        resolver(bad_host, 443)
    assert exc_info.value.rule == "address_blocked"
    assert bad_host not in str(exc_info.value)


def test_only_client_url_constructs_httpx_url_in_file_sources() -> None:
    module_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "meho_backplane"
        / "connectors"
        / "_shared"
        / "file_sources.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))

    def _is_httpx_url_call(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "httpx"
            and node.func.attr == "URL"
        )

    all_calls = [node for node in ast.walk(tree) if _is_httpx_url_call(node)]
    client_url_calls = [
        child
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_client_url"
        for child in ast.walk(node)
        if _is_httpx_url_call(child)
    ]
    assert len(all_calls) >= 1
    assert len(all_calls) == len(client_url_calls)
