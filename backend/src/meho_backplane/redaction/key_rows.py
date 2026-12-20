# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Where the two key rules hit the texts of a list of lists, row by row.

The engine reads a list of lists of one length by column, like a list of
objects, so the line column of a log read of ``[time, line]`` pairs is one
text (:func:`meho_backplane.redaction.engine._apply_to_objects`). A key
block can also sit inside one inner list, with one line per position. So
the two key rules also run over each inner list, joined in position order,
as for a list of texts, and a span found either way is hidden.

* A whole key block inside one inner list (``BEGIN`` to ``END``) is taken
  out of the column scan, so its ``BEGIN`` line does not open a block that
  runs down the column into the rows below. Only the text of the block is
  taken out: a second key that starts after it in the same text still
  runs down the column.
* A part of a key inside one inner list (a ``BEGIN`` line with no ``END``
  line after it in the row, or the other way round) is hidden in the row,
  unless one of its texts is in a whole key block of its column. Then the
  key runs down the column, and the column scan hides it.
* The time of an entry (:mod:`.entry_time`) is never a line of a key, so
  it is left out of the row scan.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from meho_backplane.redaction.patterns import ends_with_key_end, get_pattern, secret_spans

__all__ = ["cell_spans", "column_key_cells", "merge_spans", "row_key_spans", "without_spans"]

#: The rule whose spans are the key blocks, ``BEGIN`` to ``END``.
_WHOLE_BLOCK_RULE = "pem_private_key"

Span = tuple[int, int]
Cell = tuple[int, object]


def cell_spans(rows: list[str], spans: list[Span]) -> list[tuple[int, list[Span]]]:
    """Map *spans* of ``"\\n".join(rows)`` to ``(row index, spans in that row)``.

    The spans come sorted and never overlap, so rows and spans are walked
    together, each once, by index: a span that ends before the current
    row is left behind, and a span that starts after the row's end waits
    for a later row. The cost grows with the number of rows plus the
    number of spans, not their product.
    """
    if not spans:
        return []
    hits: list[tuple[int, list[Span]]] = []
    offset = 0
    first = 0
    total = len(spans)
    for index, row in enumerate(rows):
        end = offset + len(row)
        while first < total and spans[first][1] <= offset:
            first += 1
        row_spans: list[Span] = []
        probe = first
        while probe < total and spans[probe][0] < end:
            start, stop = spans[probe]
            if start < stop:
                row_spans.append((max(start, offset) - offset, min(stop, end) - offset))
            probe += 1
        if row_spans:
            hits.append((index, row_spans))
        offset = end + 1
    return hits


def row_key_spans(
    items: Sequence[Mapping[object, object]],
    pattern_name: str,
    *,
    time_key: object,
    order: Sequence[int],
) -> tuple[dict[Cell, list[Span]], dict[Cell, list[Span]]]:
    """Run one key rule over the texts of each inner list, joined in position order.

    Returns the spans per ``(row index, position)`` and, per cell, the
    spans of the whole key blocks inside one row, which the column scan
    leaves out (:func:`without_spans`). *order* is the order of the rows
    in the column scan.
    """
    rows = [_row_texts(item, time_key) for item in items]
    block = get_pattern(_WHOLE_BLOCK_RULE)
    whole: dict[Cell, list[Span]] = {}
    for index, (keys, texts, joined) in enumerate(rows):
        closed = [
            span for span in secret_spans(block, joined) if ends_with_key_end(joined, span[1])
        ]
        for row, parts in cell_spans(texts, closed):
            whole[(index, keys[row])] = parts
    in_column_key = column_key_cells(items, order, whole)
    pattern = get_pattern(pattern_name)
    found: dict[Cell, list[Span]] = {}
    for index, (keys, texts, joined) in enumerate(rows):
        for span in secret_spans(pattern, joined):
            hits = [((index, keys[row]), part) for row, part in cell_spans(texts, [span])]
            if any(cell in whole for cell, _ in hits) or not any(
                cell in in_column_key for cell, _ in hits
            ):
                for cell, part in hits:
                    found.setdefault(cell, []).extend(part)
    return found, whole


def _row_texts(
    item: Mapping[object, object], time_key: object
) -> tuple[list[object], list[str], str]:
    """Return the keys, the texts and the joined text of one inner list, without its time."""
    keys = [key for key, value in item.items() if isinstance(value, str) and key != time_key]
    texts = [str(item[key]) for key in keys]
    return keys, texts, "\n".join(texts)


def without_spans(text: str, spans: Sequence[Span]) -> str:
    """*text* with each of *spans* written over with spaces, so every other offset stays."""
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, stop in spans:
        parts.append(text[cursor:start])
        parts.append(" " * (stop - start))
        cursor = stop
    parts.append(text[cursor:])
    return "".join(parts)


def column_key_cells(
    items: Sequence[Mapping[object, object]],
    order: Sequence[int],
    whole: Mapping[Cell, list[Span]],
) -> set[Cell]:
    """Return the cells in a whole key block of their column, the *whole* blocks left out."""
    columns: dict[object, list[tuple[int, str]]] = {}
    for index in order:
        for key, value in items[index].items():
            if isinstance(value, str):
                text = without_spans(value, whole.get((index, key), ()))
                columns.setdefault(key, []).append((index, text))
    block = get_pattern(_WHOLE_BLOCK_RULE)
    cells: set[Cell] = set()
    for key, column in columns.items():
        texts = [text for _, text in column]
        joined = "\n".join(texts)
        closed = [
            span for span in secret_spans(block, joined) if ends_with_key_end(joined, span[1])
        ]
        cells.update((column[row][0], key) for row, _ in cell_spans(texts, closed))
    return cells


def merge_spans(first: list[Span], second: list[Span]) -> list[Span]:
    """Return the sorted union of two span lists; spans that overlap or touch become one."""
    merged: list[Span] = []
    for start, stop in sorted(first + second):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    return merged
