# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find the private key of a kubeconfig (``client-key-data``) in any text.

The named rule ``kubeconfig`` (:mod:`.patterns`) uses it next to its rule for a
whole file. The key is found in JSON (escaped too, more than once), in a cut
part of a file, in a sentence, and in every YAML form: plain, quoted or block
(``|``, ``>-``), with a tag, an anchor or comments before it, over more lines.
Only the base64 value is reported.

This is a small scanner and not one regex, for two reasons:

* A comment can hold ``client-key-data:`` itself. One regex then reads the same
  comments again for each name in them, so its time grows with the square of
  the text. Here the scan keeps each place it has been, and reads on from a
  place only once.
* ``\\n`` in a comment is a line end in JSON text, but plain text in a YAML
  file (``# see C:\\new``). Both ways are followed, so the key is found in both.
"""

from __future__ import annotations

import binascii
import re
from bisect import bisect_left
from typing import Final

__all__ = ["client_key_spans"]

#: Escaped line end in JSON text; more backslashes when the JSON is escaped
#: again. The look-behind reads a run of backslashes only from its start.
_SOFT_BREAK: Final[str] = r"(?<!\\)\\++(?:r(?:\\++n)?|n)"
#: A real line end, also after the ``\`` that joins two lines of a quoted value.
_BREAK: Final[str] = r"(?:\\?(?:\r\n?|\n)|" + _SOFT_BREAK + ")"
_BLANK: Final[str] = r"(?:[ \t]|(?<!\\)\\++t)"
_QUOTE: Final[str] = r"(?:\\*+['\"])?"
#: One base64 character; ``/``, ``+`` and ``=`` can be escaped in JSON.
_BASE64: Final[str] = r"(?:[A-Za-z0-9+/=]|\\++(?:/|u00(?:2[bBfF]|3[dD])))"
#: Up to this length a word before a ``:`` is always a name. The shortest private
#: key a kubeconfig holds (Ed25519) has about 160 base64 characters. Divides by 4.
_SURE_NAME: Final[int] = 128

_LABEL = re.compile(
    r"client[_-]?key[_-]?data" + _QUOTE + "(?:" + _BLANK + "|" + _BREAK + ")*+[:=]",
    re.IGNORECASE,
)
#: What may stand before the value, except a comment, a tag and an anchor.
_GAP = re.compile("(?:" + _BLANK + "|" + _BREAK + r"|[|>][0-9+\-]*+)*+")
_OPEN_QUOTE = re.compile(_QUOTE + "(?:" + _BLANK + "|" + _BREAK + ")*+")
#: The start of a line that can be the next ``name:`` (:func:`_is_next_name`).
_NAME_LINE = re.compile(r"([A-Za-z0-9_./+=\-]++)" + _QUOTE + r"[ \t]*+:")
_VALUE = re.compile(_BASE64 + "{16,}+")
_NEXT_LINE = re.compile("(?:[ \t]*+" + _BREAK + ")++" + _BLANK + "*+")
_MORE = re.compile(_BASE64 + "++")

_ANY_BREAK = re.compile(_BREAK)
_REAL_BREAK = re.compile(r"[\r\n]")
_WORD_END = re.compile(r"[\s,{}\[\]]|(?<!\\)\\++t")


class _Marks:
    """The places of one kind in a text, read once and only when asked for."""

    def __init__(self, pattern: re.Pattern[str], text: str) -> None:
        self._pattern = pattern
        self._text = text
        self._places: list[int] | None = None

    def next_from(self, pos: int) -> int:
        """The first place at or after *pos*, or the end of the text."""
        if self._places is None:
            self._places = [match.start() for match in self._pattern.finditer(self._text)]
        index = bisect_left(self._places, pos)
        return self._places[index] if index < len(self._places) else len(self._text)


def client_key_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` of each ``client-key-data`` value, left to right."""
    # A place to read on from, and whether it is on a later line than the name.
    todo = [(match.end(), False) for match in _LABEL.finditer(text)]
    if not todo:
        return []
    any_break = _Marks(_ANY_BREAK, text)
    real_break = _Marks(_REAL_BREAK, text)
    word_end = _Marks(_WORD_END, text)
    seen: set[tuple[int, bool]] = set()
    starts: list[tuple[int, bool]] = []
    while todo:
        place = todo.pop()
        if place in seen:
            continue
        seen.add(place)
        begin, later_line = place
        pos = _end_of(_GAP, text, begin)
        later_line = later_line or any_break.next_from(begin) < pos
        sign = text[pos : pos + 1]
        if sign == "#":
            todo += [
                (any_break.next_from(pos), later_line),
                (real_break.next_from(pos), later_line),
            ]
        elif sign in ("!", "&"):
            stop = word_end.next_from(pos)
            todo += [(min(any_break.next_from(pos), stop), later_line), (stop, later_line)]
        elif sign:
            start = _end_of(_OPEN_QUOTE, text, pos)
            starts.append((start, later_line or any_break.next_from(pos) < start))
    return _values_at(text, starts)


def _end_of(pattern: re.Pattern[str], text: str, pos: int) -> int:
    """Where *pattern* stops when read from *pos*."""
    match = pattern.match(text, pos)
    return match.end() if match else pos


def _is_next_name(text: str, pos: int) -> bool:
    """Whether the line read from *pos* is the next ``name:`` and not a part of the key.

    An error text can put a ``:`` after the key too. So a long word is a name
    only when neither its start nor its end is base64 of plain text, as a PEM
    key is. Both are read: a cut key can end in ``...``.
    """
    match = _NAME_LINE.match(text, pos)
    if match is None:
        return False
    word = match.group(1)
    if len(word) <= _SURE_NAME:
        return True
    ends = (word[:_SURE_NAME], word.rstrip("=")[-_SURE_NAME:])
    # Where a group of four starts is not known: the key can start on a line before.
    return not any(
        _is_base64_of_text(part[shift : shift - 4]) for part in ends for shift in range(4)
    )


def _is_base64_of_text(word: str) -> bool:
    try:
        return binascii.a2b_base64(word, strict_mode=True).isascii()
    except binascii.Error:
        return False


def _values_at(text: str, starts: list[tuple[int, bool]]) -> list[tuple[int, int]]:
    """Read the value at each of *starts*; a start inside a value found before adds nothing."""
    spans: list[tuple[int, int]] = []
    done = 0
    for start, later_line in sorted(starts):
        if start < done or (later_line and _is_next_name(text, start)):
            continue
        value = _VALUE.match(text, start)
        if value is None:
            continue
        done = value.end()
        while (line := _NEXT_LINE.match(text, done)) and not _is_next_name(text, line.end()):
            more = _MORE.match(text, line.end())
            if more is None:
                break
            done = more.end()
        spans.append((start, done))
    return spans
