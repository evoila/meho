# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fixtures that turn off one switch that is on by default.

``kb_plain_sentences_off`` exists because with ``KB_SEARCH_PLAIN_SENTENCES`` on,
a knowledge search first asks the database whether a passage holds every word of
the question (``retrieval.retriever.every_word_match_exists``). That query is
PostgreSQL full-text SQL. The unit tests run on SQLite, which cannot run it, and
they fake the store search at ``retrieve``. The tests of the switch itself run
on PostgreSQL, in ``tests/integration/test_retrieval_e2e.py``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.settings import get_settings


def _off(monkeypatch: pytest.MonkeyPatch, env_name: str) -> Iterator[None]:
    monkeypatch.setenv(env_name, "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def kb_plain_sentences_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A knowledge search runs no every-word check (see the module text)."""
    yield from _off(monkeypatch, "KB_SEARCH_PLAIN_SENTENCES")
