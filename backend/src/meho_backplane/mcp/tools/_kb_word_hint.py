# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The key-word hint of ``search_knowledge``.

The ``query`` input tells the agent to search with a few key words, and to
search again with other words when ``word_match`` in the answer is ``none``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from meho_backplane.kb.schemas import KbEntrySearchHit

__all__ = ["QUERY_HINT", "word_match"]

#: The text of the ``query`` input, in the full and in the short tool text.
QUERY_HINT: Final[str] = (
    "Free text; ranked by BM25 and meaning. Search with a few key words "
    "(product, error text, the main nouns), not the whole ticket text. If "
    "`word_match` is `none`, search again with other words."
)


def word_match(hits: Sequence[KbEntrySearchHit]) -> Literal["some", "none"]:
    """Say if at least one stored hit has a word score (``bm25_score``).

    Knowledge repo hits are not in *hits*, so they do not count.
    """
    return "some" if any(hit.bm25_score is not None for hit in hits) else "none"
