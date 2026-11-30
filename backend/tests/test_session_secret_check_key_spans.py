# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The server's upload check hides private key blocks like the laptop check.

The rows are in ``cli/internal/cmd/sessions/testdata/private_key_spans.json``.
The Go check of ``meho sessions push`` runs the same rows
(``secretcheck_keys_test.go``), so both checks give the same answer for the
same text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.session_store.secret_check import check_part, open_private_keys

_SESSIONS_DIR = Path(__file__).resolve().parents[2] / "cli/internal/cmd/sessions"
_ROWS_FILE = _SESSIONS_DIR / "testdata/private_key_spans.json"
_ROWS: list[dict[str, Any]] = json.loads(_ROWS_FILE.read_text(encoding="utf-8"))["rows"]
_KEY_TOKEN = re.compile(r"\{(BEGIN|END)((?: [A-Z0-9]+)*)\}")
_MARKER = "[REDACTED:pem_private_key]"


def _expand(lines: list[str]) -> bytes:
    """The file of a row. The key lines are built here, so no file holds a whole key line."""
    text = "\n".join(lines) + "\n"
    text = text.replace("{HIDDEN}", _MARKER)
    return _KEY_TOKEN.sub(r"-----\1\2 PRIVATE KEY-----", text).encode()


@pytest.mark.parametrize("row", _ROWS, ids=[row["name"] for row in _ROWS])
def test_check_hides_key_blocks_like_the_laptop_check(row: dict[str, Any]) -> None:
    part = check_part(_expand(row["text"]))
    assert part.content == _expand(row["want"])
    assert b"keybody" not in part.content
    assert part.unclear_reasons == (("split_private_key",) if row["held_back"] else ())
    assert part.redactions == {"pem_private_key": row["blocks"]}


def _row(name: str) -> dict[str, Any]:
    return next(row for row in _ROWS if row["name"] == name)


def test_check_hides_mixed_keys_split_between_two_uploads() -> None:
    data = _expand(_row("three keys with mixed lines")["text"])
    cuts = [i + 1 for i, byte in enumerate(data) if byte == ord("\n")][:-1]
    for cut in cuts:
        first = check_part(data[:cut])
        second = check_part(data[cut:], open_keys=open_private_keys(data, cut), stored_before=True)
        for part in (first, second):
            assert b"keybody" not in part.content, cut
        split = bool(open_private_keys(data, cut))
        assert ("split_private_key" in first.unclear_reasons) is split
        assert ("split_private_key" in second.unclear_reasons) is split
    assert not open_private_keys(data, len(data))


def test_open_private_keys_counts_per_label() -> None:
    data = _expand(["{BEGIN RSA}", "keybody-a1", "{BEGIN RSA}", "{BEGIN EC}", "{END RSA}"])
    assert open_private_keys(data, len(data)) == {"RSA ": 1, "EC ": 1}


def test_end_line_with_no_begin_line_in_a_later_upload_goes_to_quarantine() -> None:
    # The key can start in the part stored before, so the server cannot hide all of it.
    data = _expand(_row("an END line with no BEGIN line")["text"])
    cut = data.index(b"keybody-a2")
    second = check_part(data[cut:], open_keys=open_private_keys(data, cut), stored_before=True)
    assert second.content == _expand(["{HIDDEN}", "after"])
    assert second.unclear_reasons == ("split_private_key",)
