# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command line client checks the same secret shapes as the server.

``meho sessions push`` checks a session file on the laptop, in Go
(``cli/internal/cmd/sessions/secretcheck.go``), before it sends it. Go
cannot read the Python list, so the Go file keeps a copy of the vendor
token forms (``vendorTokenShapes``). These tests fail when the copy and
:data:`~meho_backplane.redaction.patterns.VENDOR_TOKEN_SHAPES` differ in
one form, and when the Go check names a pattern that the server's upload
check does not replace (other than the two names that the CLI of v0.48.0
wrote).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from meho_backplane.redaction.patterns import VENDOR_TOKEN_SHAPES
from meho_backplane.session_store.secret_check import KNOWN_SECRET_PATTERNS

_GO_FILE = Path(__file__).resolve().parents[2] / "cli/internal/cmd/sessions/secretcheck.go"
_GO_LIST = re.compile(r"^var vendorTokenShapes = \[\]string\{\n(?P<body>.*?)^\}", re.M | re.S)
_GO_ENTRY = re.compile(r"^\t`(?P<shape>[^`]*)`,$", re.M)
_GO_NAME = re.compile(r'\{name: "(?P<name>[a-z_]+)"')


def go_vendor_token_shapes(source: str) -> tuple[str, ...]:
    """The entries of ``vendorTokenShapes`` in the Go *source*, in order."""
    found = _GO_LIST.search(source)
    assert found is not None, "vendorTokenShapes is not in the Go file"
    body = found["body"]
    entries = tuple(match["shape"] for match in _GO_ENTRY.finditer(body))
    assert len(entries) == len(body.splitlines()), "a line of the Go list is not one form"
    return entries


def test_the_go_list_has_the_same_vendor_token_forms() -> None:
    assert go_vendor_token_shapes(_GO_FILE.read_text()) == VENDOR_TOKEN_SHAPES


@pytest.mark.parametrize("index", range(len(VENDOR_TOKEN_SHAPES)))
def test_a_form_taken_out_of_the_go_list_is_found(index: int) -> None:
    source = _GO_FILE.read_text()
    line = f"\t`{VENDOR_TOKEN_SHAPES[index]}`,\n"
    assert line in source
    assert go_vendor_token_shapes(source.replace(line, "", 1)) != VENDOR_TOKEN_SHAPES


#: The names of the CLI of v0.48.0 that the Go check keeps, with their
#: patterns, so the lines that it sent of an open session keep their bytes.
_OLD_CLI_NAMES = frozenset({"github_token", "aws_access_key"})


def test_the_go_check_names_only_patterns_of_the_server_check() -> None:
    names = {match["name"] for match in _GO_NAME.finditer(_GO_FILE.read_text())}
    assert names == set(KNOWN_SECRET_PATTERNS) | _OLD_CLI_NAMES
