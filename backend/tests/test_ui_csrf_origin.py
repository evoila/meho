# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The origin check of the console CSRF middleware, on the headers alone."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from meho_backplane.ui import csrf


def _scope(**headers: str) -> dict[str, object]:
    return {
        "headers": [(k.lower().encode("ascii"), v.encode("latin-1")) for k, v in headers.items()]
    }


@pytest.fixture
def no_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csrf, "get_settings", lambda: SimpleNamespace(backplane_url=""))


@pytest.fixture
def own_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        csrf, "get_settings", lambda: SimpleNamespace(backplane_url="https://meho.example.test")
    )


@pytest.mark.parametrize(
    ("headers", "refused"),
    [
        ({"Origin": "https://meho.example.test"}, False),
        ({"Origin": "https://MEHO.example.test"}, False),
        ({"Origin": "https://sibling.example.test"}, True),
        ({"Origin": "https://meho.example.test.evil.test"}, True),
        ({"Origin": "http://meho.example.test", "Host": "meho.example.test"}, True),
        ({"Origin": "https://meho.example.test:443"}, False),
        ({"Origin": "https://meho.example.test:0"}, True),
        ({"Origin": "https://meho.example.test:8443"}, True),
        ({"Origin": "https://internal.example.test", "Host": "internal.example.test"}, True),
        ({"Origin": "https://sibling.example.test", "Sec-Fetch-Site": "same-origin"}, False),
        ({"Origin": "https://meho.example.test", "Sec-Fetch-Site": "cross-site"}, True),
        ({"Sec-Fetch-Site": "none"}, False),
        ({}, False),
    ],
)
def test_origin_is_compared_with_the_backplane_url(
    own_url: None, headers: dict[str, str], refused: bool
) -> None:
    assert csrf._from_another_origin(_scope(**headers)) is refused


def test_origin_of_the_request_host_is_own_origin(no_url: None) -> None:
    scope = _scope(Origin="https://internal.example.test:8443", Host="internal.example.test:8443")
    assert csrf._from_another_origin(scope) is False


@pytest.mark.parametrize(
    ("origin", "refused"),
    [
        ("http://internal.example.test:8443", False),
        ("https://internal.example.test", True),
        ("https://other.test", True),
    ],
)
def test_without_a_backplane_url_only_the_host_and_port_are_compared(
    no_url: None, origin: str, refused: bool
) -> None:
    scope = _scope(Origin=origin, Host="internal.example.test:8443")
    assert csrf._from_another_origin(scope) is refused


@pytest.mark.parametrize(
    ("origin", "host", "refused"),
    [
        ("https://meho.example.test", "meho.example.test:443", False),
        ("http://meho.example.test", "meho.example.test:80", False),
        ("https://meho.example.test", "meho.example.test:8443", True),
    ],
)
def test_without_a_backplane_url_a_port_not_written_is_the_default_port(
    no_url: None, origin: str, host: str, refused: bool
) -> None:
    assert csrf._from_another_origin(_scope(Origin=origin, Host=host)) is refused


@pytest.mark.parametrize(
    ("origin", "host", "refused"),
    [
        ("https://meho.example.test", "meho.example.test/ui", True),
        ("https://meho.example.test", "meho.example.test?a", True),
        ("https://meho.example.test", "meho.example.test#a", True),
        ("https://meho.example.test", "x@meho.example.test", True),
        ("https://meho.example.test", "meho.example.test:443/ui", True),
        ("https://meho.example.test", "meho.example.test", False),
        ("https://meho.example.test", "meho.example.test:443", False),
        ("https://meho.example.test", "MEHO.example.test", False),
        ("https://[::1]:8443", "[::1]:8443", False),
        ("null", "meho.example.test", True),
    ],
)
def test_without_a_backplane_url_host_must_be_a_plain_host_and_optional_port(
    no_url: None, origin: str, host: str, refused: bool
) -> None:
    assert csrf._from_another_origin(_scope(Origin=origin, Host=host)) is refused


def test_without_a_backplane_url_repeated_host_headers_are_refused(no_url: None) -> None:
    scope = {
        "headers": [
            (b"origin", b"https://meho.example.test"),
            (b"host", b"meho.example.test"),
            (b"host", b"meho.example.test"),
        ]
    }
    assert csrf._from_another_origin(scope) is True
