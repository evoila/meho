# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every ``curl`` download in the CI workflows tries again after a network error.

A release site sometimes answers with an error for a moment. A job that
downloaded a tool once then failed, and had to be run again by hand. So
every ``curl`` call in ``.github/workflows/`` uses one form:
``--retry 3 --retry-all-errors --max-time 120``. That is three more tries,
also after a refused connection or an error answer, and at most two
minutes for each try.

One kind of call is left out: a call that writes to ``/dev/null``. It only
checks that an address answers, inside a loop that already tries again.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOWS = _REPO / ".github" / "workflows"
_FORM = "--retry 3 --retry-all-errors --max-time 120"

# "curl" as a command: at the start of the line, or after "$(", "|", ";" or "&".
# A "curl" inside a quoted text (for example in an echo) does not match.
_CURL_CALL = re.compile(r"(?:^|[(|;&]\s*)curl\s")


def _curl_calls(text: str) -> list[tuple[int, str]]:
    """Return (line number, command) for each curl call; joins lines that end in a backslash."""
    calls: list[tuple[int, str]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        start = i
        command = lines[i].strip()
        while command.endswith("\\") and i + 1 < len(lines):
            i += 1
            command = command[:-1] + " " + lines[i].strip()
        i += 1
        command = " ".join(command.split())
        if command.startswith("#"):
            continue
        if _CURL_CALL.search(command):
            calls.append((start + 1, command))
    return calls


def _missing_retry(text: str) -> list[tuple[int, str]]:
    return [
        (line, command)
        for line, command in _curl_calls(text)
        if _FORM not in command and "-o /dev/null" not in command
    ]


def test_every_workflow_curl_download_retries() -> None:
    files = sorted([*_WORKFLOWS.glob("*.yml"), *_WORKFLOWS.glob("*.yaml")])
    assert files, f"no workflow files found in {_WORKFLOWS}"
    problems = [
        f"{path.relative_to(_REPO)}:{line}: {command}"
        for path in files
        for line, command in _missing_retry(path.read_text(encoding="utf-8"))
    ]
    assert not problems, f"These curl downloads must use '{_FORM}':\n" + "\n".join(problems)


def test_the_guard_finds_a_download_without_retry() -> None:
    text = "\n".join(
        [
            "      - run: |",
            '          curl -fsSL -o "/tmp/tool.tar.gz" \\',
            '            "https://example.invalid/tool.tar.gz"',
            "          COUNT=$(curl -fsS \"$URL\" | jq 'length')",
            "          ok=1 && curl -fsSL -o out.json https://example.invalid/a.json",
        ]
    )
    assert [line for line, _ in _missing_retry(text)] == [2, 4, 5]


def test_the_guard_accepts_the_form_and_skips_text_and_probes() -> None:
    text = "\n".join(
        [
            "          # curl -fsSL -o x https://example.invalid/x",
            '          echo "curl -LO https://example.invalid/tool.tar.gz"',
            f'          curl -fsSL {_FORM} -o "/tmp/tool.tar.gz" \\',
            '            "https://example.invalid/tool.tar.gz"',
            "          code=$(curl -sSL --max-time 30 -o /dev/null -w '%{http_code}' \"$URL\")",
        ]
    )
    assert _missing_retry(text) == []
    assert [line for line, _ in _curl_calls(text)] == [3, 5]


def test_the_form_split_over_lines_counts() -> None:
    text = "\n".join(
        [
            "          curl -fsSL --retry 3 \\",
            "            --retry-all-errors --max-time 120 -o out https://example.invalid/a",
        ]
    )
    assert _missing_retry(text) == []
