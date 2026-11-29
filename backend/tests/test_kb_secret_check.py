# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The generic secret check for imported knowledge pages (#5728)."""

from __future__ import annotations

import pytest

from meho_backplane.kb.secret_check import SECRET_PATTERNS, find_secret
from meho_backplane.redaction.patterns import PATTERN_NAMES

MADE_UP = "planted-secret-Qw3rTy8Zx1"
# Built from parts, so a secret scanner on the repo does not flag the test.
_KEY_LABEL = "RSA PRIVATE" + " KEY"
PEM = f"-----BEGIN {_KEY_LABEL}-----\nbWFkZS11cC1rZXktYm9keQ==\n-----END {_KEY_LABEL}-----"
JWT = ".".join(["ey" + "JhbGciOiJub25lIn0", "ey" + "JzdWIiOiJtYWRlLXVwIn0", "bWFkZS11cA"])


@pytest.mark.parametrize(
    ("text", "pattern"),
    [
        (f"password={MADE_UP}", "api_key"),
        (f"DB_PASSWORD: {MADE_UP}", "api_key"),
        (PEM, "pem_private_key"),
        (f"Authorization: Bearer {MADE_UP}", "authorization_header"),
        (f"curl -H 'X: Bearer {MADE_UP}'", "bearer_token"),
        (JWT, "jwt"),
        (f"https://store.example.com/file?sig={MADE_UP}", "url_secret"),
        ("root:$6$saltsalt$" + "a" * 40 + ":19000:0", "password_hash"),
    ],
)
def test_a_secret_shape_is_found_and_not_echoed(text: str, pattern: str) -> None:
    found = find_secret(f"intro line\n{text}\n")
    assert found is not None
    assert found.startswith(f"{pattern} on line 2")
    assert MADE_UP not in found


@pytest.mark.parametrize(
    "text",
    [
        "password: ********",
        "password=\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022",
        "Enter SYS user password:\n\u25cf\u25cf\u25cf\u25cf\u25cf\u25cf\u25cf\u25cf",
    ],
)
def test_a_mask_only_value_passes(text: str) -> None:
    assert find_secret(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "password: madeUpValue99",
        "password: ********madeUpValue99",
        "password=\u2022\u2022\u2022\u2022madeUpValue99",
        "bindpw madeUpValue99",
        "  rootpw {SSHA}madeUpValue99",
        "bindpw madeUpValue99  ",
        "rootpw madeUpValue99\r\nbase dc=example,dc=test",
        "bindpw madeUpValue99  # the service login",
        "rootpw madeUpValue99\t# the admin login",
        "bindpw madeUp#Value99",
        "rootpw <password>#madeUpValue99",
        "bindpw ******** madeUpValue99",
        "rootpw ********\tmadeUpValue99",
    ],
)
def test_a_real_value_after_the_label_is_still_a_secret(text: str) -> None:
    assert find_secret(text) == "api_key on line 1"


@pytest.mark.parametrize(
    "text",
    [
        "A plain page about snapshot limits in version 9.0.",
        "Set password: <password> in the form.",
        'password: "<password>"',
        "password: '<password>',",
        "password=<password>.",
        "Authorization: Bearer <token>)",
        "Authorization : Basic '<token>'",
        "DB_PASSWORD = ${DB_PASSWORD}",
        "Send Bearer ${TOKEN}.",
        "api_key=${API_KEY}",
        "bindpw <password>",
        "  rootpw ${ROOTPW}",
        "bindpw ********",
        "bindpw <password>  ",
        "rootpw ${ROOTPW}\t",
        "bindpw ********\r\nbase dc=example,dc=test",
        "https://store.example.com/file?sig=${SIG}",
        'key "x" {\n  algorithm hmac-sha256;\n  secret "${SECRET}";\n};',
        "The host is host.example.com.",
        "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
    ],
)
def test_text_without_a_secret_passes(text: str) -> None:
    assert find_secret(text) is None


@pytest.mark.parametrize("label", ["bindpw", "rootpw", "  rootpw"])
@pytest.mark.parametrize("comment", ["  # the service login", "\t# the service login"])
@pytest.mark.parametrize(
    "value",
    [
        "<password>",
        "${ROOTPW}",
        "<password>  ",
        "${ROOTPW}\t",
        "********",
        "\u2022\u2022\u2022\u2022",
    ],
)
def test_a_placeholder_or_mask_before_a_comment_passes(
    label: str, comment: str, value: str
) -> None:
    assert find_secret(f"{label} {value}{comment}") is None


@pytest.mark.parametrize(
    ("text", "pattern"),
    [
        (f"password={MADE_UP}<x>", "api_key"),
        (f"password={MADE_UP}:${{TOKEN}}", "api_key"),
        (f"password=${{PREFIX}}{MADE_UP}", "api_key"),
        # The value has a space before it. Only the label comes off, so
        # the part of the value before its ``:`` or ``=`` stays checked.
        (f"password: {MADE_UP}:${{TOKEN}}", "api_key"),
        (f"DB_PASSWORD = {MADE_UP}=<x>", "api_key"),
        ("password: a=<k9Tz2LmN>", "api_key"),
        (f"Bearer {MADE_UP}:${{TOKEN}}", "bearer_token"),
        (f"Authorization: Basic {MADE_UP}:${{TOKEN}}", "authorization_header"),
        (f"Authorization : Bearer {MADE_UP}=<token>", "authorization_header"),
        (f"Authorization: Bearer {MADE_UP}<suffix>", "authorization_header"),
        (f"Bearer ${{A}}{MADE_UP}${{B}}", "bearer_token"),
        (f"https://store.example.com/file?sig={MADE_UP}${{X}}", "url_secret"),
        # The text next to the placeholder is shorter than the eight
        # characters a value needs, so it must not be checked on its own.
        ("password=Q7<k9Tz2LmN>p4", "api_key"),
        ("password=<k9Tz2LmN>p4", "api_key"),
        ("password=Q7${K9TZ2LMN}", "api_key"),
        ("password='<k9Tz2LmN>p4'", "api_key"),
        ("password=<k9Tz2LmN><p4LmN2>", "api_key"),
        ("Authorization: Bearer <k9Tz2LmN>p4", "authorization_header"),
        ("Bearer Q7<k9Tz2LmN>p4", "bearer_token"),
        ("https://store.example.com/file?sig=Q7${K9TZ2LMN}p4", "url_secret"),
    ],
)
def test_a_value_with_a_placeholder_in_it_is_still_a_secret(text: str, pattern: str) -> None:
    found = find_secret(text)
    assert found == f"{pattern} on line 1"
    assert MADE_UP not in found


@pytest.mark.parametrize(
    "text",
    [
        PEM + " <placeholder>",
        PEM.split("-----END")[0] + "<placeholder>",
        PEM.split("-----END")[0] + "${KEY}",
        f"-----BEGIN {_KEY_LABEL}-----\n<key body>",
    ],
)
def test_a_private_key_block_is_never_a_placeholder(text: str) -> None:
    assert find_secret(text) == "pem_private_key on line 1"


def test_every_checked_pattern_exists_and_no_identifier_pattern_is_checked() -> None:
    assert set(SECRET_PATTERNS) <= set(PATTERN_NAMES)
    assert not {"uuid", "ipv4", "ipv6", "fqdn"} & set(SECRET_PATTERNS)
