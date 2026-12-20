# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The server's upload check hides private key blocks like the laptop check.

The rows are in ``cli/internal/cmd/sessions/testdata/private_key_spans.json``.
This test runs every row. The Go check of ``meho sessions push`` runs the
same rows but the server rows (``secretcheck_keys_test.go``), and both
checks give the same answer for them. A server row has an END line with no
BEGIN line, and this test checks the server's answer for its text as it is.
In the rows "an END line with no BEGIN line" and "an END line with no BEGIN
line after a whole key", the laptop sends that text as it is, and the server
hides the text before the END line before it stores it. In the row "an END
line with no BEGIN line inside another key", that END line is in the block
of the EC key: the laptop hides the block with it, so the server gets no END
line with no BEGIN line in that upload.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.session_store.archive import read_archive, write_archive
from meho_backplane.session_store.prepare import prepare_upload
from meho_backplane.session_store.secret_check import (
    check_part,
    key_start_before,
    open_private_keys,
)

_SESSIONS_DIR = Path(__file__).resolve().parents[2] / "cli/internal/cmd/sessions"
_ROWS_FILE = _SESSIONS_DIR / "testdata/private_key_spans.json"
_ROWS: list[dict[str, Any]] = json.loads(_ROWS_FILE.read_text(encoding="utf-8"))["rows"]
_PUSHES_FILE = _SESSIONS_DIR / "testdata/growing_session_pushes.json"
_PARTS: list[list[str]] = json.loads(_PUSHES_FILE.read_text(encoding="utf-8"))["parts"]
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


def _upload(n: int) -> bytes:
    """Upload *n* of the growing session: the file after the first *n* parts.

    The laptop hides nothing in it; the Go tests ``TestPushGrowingSession...``
    in ``push_test.go`` check that ``meho sessions push`` sends these bytes.
    """
    return b"".join(_expand(lines) for lines in _PARTS[:n])


_PATH = "s.jsonl"
_LIMITS = {"max_files": 10, "max_unpacked_bytes": 1 << 20}


def _store(sizes: list[int]) -> bytes:
    """Run the uploads after these parts through the server's upload check.

    It works as the session store does: each upload is compared with the
    stored file states (``prepare_upload``), and the checked tail is added
    to what is stored. Returns the stored text.
    """
    stored: dict[str, dict[str, Any]] = {}
    earlier: list[dict[str, dict[str, Any]]] = []
    text = b""
    size_before = 0
    for n in sizes:
        upload = _upload(n)
        prepared = prepare_upload(
            write_archive({_PATH: upload}), **_LIMITS, stored=stored, earlier=earlier, final=False
        )
        assert prepared.conflicts == [], n
        assert prepared.archive is not None, n
        assert prepared.archive.files[_PATH]["offset"] == size_before, n
        text += read_archive(prepared.archive.data, **_LIMITS)[_PATH]
        stored = {path: state.as_json() for path, state in prepared.states.items()}
        earlier.append(stored)
        size_before = len(upload)
    return text


@pytest.mark.parametrize(
    "sizes",
    [
        pytest.param([1, 2, 3, 4, 5], id="five pushes"),
        pytest.param([1, 2, 3, 4], id="started by the older tool"),
        pytest.param([1, 2, 3], id="after a lost answer"),
        pytest.param([1, 2, 3, 4], id="tenant A, after a push to another tenant"),
        pytest.param([2], id="tenant B"),
    ],
)
def test_growing_session_is_stored_with_no_key_text(sizes: list[int]) -> None:
    # Each upload starts with the stored file, so the server adds only its tail.
    stored = _store(sizes)
    assert b"madeup" not in stored
    assert b"PRIVATE KEY" not in stored
    assert stored.endswith(_expand(_PARTS[sizes[-1] - 1][-1:]))


def _prepare(upload: bytes, stored: dict[str, dict[str, Any]]) -> Any:
    earlier = [stored] if stored else []
    return prepare_upload(
        write_archive({_PATH: upload}), **_LIMITS, stored=stored, earlier=earlier, final=False
    )


def test_session_sent_by_the_older_tool_with_a_key_block_gets_a_conflict() -> None:
    # The older laptop check dropped the whole END line of a key block. The
    # laptop now keeps the text after it (the row "text around the BEGIN and
    # the END line"), so the part sent before changes. The upgrade row
    # docs/upgrade-rows/v0.50.0/sessions-push-key-blocks.md says: start a new session.
    older = _expand(["cat key.pem {HIDDEN}"])
    newer = _expand([*_row("text around the BEGIN and the END line")["want"], "next"])
    first = _prepare(older, {})
    assert first.conflicts == []
    stored = {path: state.as_json() for path, state in first.states.items()}
    assert _prepare(newer, stored).conflicts == [_PATH]
    fresh = _prepare(newer, {})
    assert fresh.conflicts == []
    assert fresh.archive is not None
    assert read_archive(fresh.archive.data, **_LIMITS)[_PATH] == newer


@pytest.mark.parametrize(
    ("data", "end", "expected"),
    [
        (b"", 0, 0),
        (b"plain text\nmore\n", 16, 0),
        (b"\xff\xfe not utf-8\n-----END " + b"EC PRIVATE KEY-----\nbody\n", 50, 0),
        (b"a\n-----BEGIN " + b"RSA PRIVATE KEY-----\nbody\n", 2, 0),
    ],
)
def test_key_start_before_always_fails_closed_to_file_start(
    data: bytes, end: int, expected: int
) -> None:
    assert key_start_before(data, end) == expected


def test_a_lone_end_line_after_a_stored_start_says_the_key_starts_before() -> None:
    lone_end = b"body\n-----END " + b"RSA PRIVATE KEY-----\n"
    assert check_part(lone_end, stored_before=True).key_before
    assert not check_part(lone_end, stored_before=False).key_before
    assert not check_part(b"no key here\n", stored_before=True).key_before

    # Non-UTF-8 prefix before an ASCII END line still flags key_before (fail closed).
    assert check_part(b"\xff" + lone_end, stored_before=True).key_before
    assert not check_part(b"\xff" + lone_end, stored_before=False).key_before

    # Unmatched END line inside a decoded JSON string also flags key_before.
    json_end = b'{"output":"body\\n-----END ' + b'RSA PRIVATE KEY-----\\n"}\n'
    assert check_part(json_end, stored_before=True).key_before
    assert not check_part(json_end, stored_before=False).key_before
