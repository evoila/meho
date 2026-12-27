# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fixtures for unit tests that need a PostgreSQL-only check stubbed out.

``kb_every_word_found`` is no switch. A knowledge search first asks the
database whether a passage holds every word of the question
(``retrieval.retriever.every_word_match_exists``). That query is PostgreSQL
full-text SQL. The unit tests run on SQLite, which cannot run it, and they
fake the store search at ``retrieve``. So this fixture answers "yes". The
tests of the rule itself run on PostgreSQL, in
``tests/integration/test_retrieval_e2e.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture
def kb_every_word_found() -> Iterator[None]:
    """The every-word check of a knowledge search answers yes (see the module text)."""
    with patch(
        "meho_backplane.kb.service.every_word_match_exists", new=AsyncMock(return_value=True)
    ):
        yield
