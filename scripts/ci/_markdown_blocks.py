# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read the fenced code blocks of a Markdown page.

The scripts in ``scripts/ci/`` that read code blocks use this one reader:
``check_install_secrets.py`` and ``gen_consumer_routing.py``.

A fence is a line of three or more backticks or three or more tildes. It
may be indented (a block inside a list item is). The first word after the
opening fence is the language (``bash``, ``sql``, or empty). A block ends at
a line of the same fence character, at least as long as the opening fence,
with nothing else on it. A block with no closing fence runs to the end of
the page, as Markdown shows it.

Line numbers start at 1. The page is split at ``\\n`` only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_OPEN = re.compile(r"^\s*(`{3,}|~{3,})\s*([^\s`{]*)")
_CLOSE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")


@dataclass
class Block:
    """One fenced code block.

    ``start`` is the line of the opening fence. ``end`` is the line of the
    closing fence, or the last line of the page when ``closed`` is False.
    ``lines`` holds (line number, text) for each line between the fences.
    """

    language: str
    start: int
    end: int = 0
    closed: bool = False
    lines: list[tuple[int, str]] = field(default_factory=list)


def fenced_blocks(text: str) -> list[Block]:
    """Return the fenced code blocks of a Markdown page, in page order."""
    blocks: list[Block] = []
    fence = ""
    block: Block | None = None
    lines = text.split("\n")
    for number, line in enumerate(lines, start=1):
        if block is None:
            match = _OPEN.match(line)
            if match:
                fence = match.group(1)
                block = Block(language=match.group(2).lower(), start=number)
            continue
        close = _CLOSE.match(line)
        if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
            block.end, block.closed = number, True
            blocks.append(block)
            block = None
            continue
        block.lines.append((number, line))
    if block is not None:
        block.end = len(lines)
        blocks.append(block)
    return blocks


def fenced_line_numbers(text: str) -> set[int]:
    """Return the numbers of the lines that are a fence or inside a block."""
    numbers: set[int] = set()
    for block in fenced_blocks(text):
        numbers.update(range(block.start, block.end + 1))
    return numbers
