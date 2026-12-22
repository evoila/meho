# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the shared reader of fenced Markdown code blocks.

The reader is ``scripts/ci/_markdown_blocks.py``. The scripts
``check_install_secrets.py`` and ``gen_consumer_routing.py`` use it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# backend/tests/<this> -> parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "_markdown_blocks.py"

_spec = importlib.util.spec_from_file_location("_markdown_blocks", _SCRIPT)
assert _spec is not None and _spec.loader is not None
mb = importlib.util.module_from_spec(_spec)
sys.modules["_markdown_blocks"] = mb
_spec.loader.exec_module(mb)


@pytest.mark.parametrize("fence", ["```", "~~~", "````", "~~~~~"])
def test_a_backtick_or_tilde_fence_makes_a_block(fence: str) -> None:
    blocks = mb.fenced_blocks(f"Text.\n{fence}bash\necho one\n{fence}\nMore.\n")
    assert len(blocks) == 1
    block = blocks[0]
    assert (block.language, block.start, block.end, block.closed) == ("bash", 2, 4, True)
    assert block.lines == [(3, "echo one")]


def test_an_indented_fence_makes_a_block() -> None:
    page = "1. Step:\n\n    ```sh\n    echo one\n    ```\n"
    (block,) = mb.fenced_blocks(page)
    assert (block.language, block.lines, block.closed) == ("sh", [(4, "    echo one")], True)


@pytest.mark.parametrize(
    ("opening", "language"),
    [("```", ""), ("```Bash", "bash"), ("``` console", "console"), ('```bash title="x"', "bash")],
)
def test_the_language_is_the_first_word(opening: str, language: str) -> None:
    (block,) = mb.fenced_blocks(f"{opening}\nx\n```\n")
    assert block.language == language


def test_a_block_with_no_closing_fence_runs_to_the_end() -> None:
    (block,) = mb.fenced_blocks("Text.\n```bash\necho one\n\necho two")
    assert block.closed is False
    assert block.end == 5
    assert block.lines == [(3, "echo one"), (4, ""), (5, "echo two")]


@pytest.mark.parametrize("inner", ["~~~", "```python", "``", "```` x"])
def test_another_fence_line_does_not_close_the_block(inner: str) -> None:
    (block,) = mb.fenced_blocks(f"````\n{inner}\n````\n")
    assert block.closed is True
    assert block.lines == [(2, inner)]


def test_a_shorter_fence_does_not_close_a_longer_one() -> None:
    (block,) = mb.fenced_blocks("````\n```\n````\n")
    assert block.lines == [(2, "```")]


def test_two_blocks_and_their_line_numbers() -> None:
    page = "# Title\n```\na\n```\ntext\n~~~yaml\nb: 1\n~~~\n"
    blocks = mb.fenced_blocks(page)
    assert [(b.language, b.start, b.end) for b in blocks] == [("", 2, 4), ("yaml", 6, 8)]
    assert mb.fenced_line_numbers(page) == {2, 3, 4, 6, 7, 8}


def test_a_page_without_fences_has_no_blocks() -> None:
    assert mb.fenced_blocks("") == []
    assert mb.fenced_blocks("Plain text with `code` and ``more``.\n") == []
    assert mb.fenced_line_numbers("Plain.\n") == set()
