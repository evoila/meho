# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fixtures that turn off one switch that is on by default.

A test that needs the off state of such a switch names its fixture, so the
setting is written in the test and not taken from a default::

    from tests._switches_off import same_call_reuse_off  # noqa: F401

    @pytest.mark.usefixtures("same_call_reuse_off")
    async def test_two_equal_calls_make_two_requests() -> None: ...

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

from meho_backplane.settings import get_settings


def _off(monkeypatch: pytest.MonkeyPatch, env_name: str) -> Iterator[None]:
    monkeypatch.setenv(env_name, "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def same_call_reuse_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Two equal calls that wait for approval each get their own request."""
    yield from _off(monkeypatch, "APPROVAL_SAME_CALL_REUSE")


@pytest.fixture
def retry_own_row_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A retry with the same key writes no audit row of its own."""
    yield from _off(monkeypatch, "APPROVAL_RETRY_OWN_AUDIT_ROW")


@pytest.fixture
def kb_every_word_found() -> Iterator[None]:
    """The every-word check of a knowledge search answers yes (see the module text)."""
    with patch(
        "meho_backplane.kb.service.every_word_match_exists", new=AsyncMock(return_value=True)
    ):
        yield
