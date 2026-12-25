# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``mode=exact``: the query text as it is written (:mod:`meho_backplane.kb.exact_search`)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from meho_backplane.api.v1.retrieve import RetrieveRequest, retrieve_endpoint
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Document, Tenant
from meho_backplane.kb import exact_search
from meho_backplane.kb.exact_search import KbExactResult, search_exact
from meho_backplane.kb.service import KbService
from meho_backplane.retrieval.time_window import TimeWindow
from meho_backplane.settings import get_settings
from tests._kb_embedding_stub import fake_embedding_service

A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield
    get_settings.cache_clear()


async def _add(tenant: uuid.UUID, slug: str, body: str, **header: Any) -> None:
    await KbService().create_entry(tenant, slug, body, header)


def _slugs(found: KbExactResult) -> list[str]:
    return [hit.slug for hit in found.entry_hits()]


@pytest.mark.parametrize(
    ("query", "text", "matches"),
    [
        ("192.0.2.14", "The proxy is 192.0.2.14.", True),
        ("192.0.2.14", "The proxy is 192.0.2.140.", False),
        ("192.0.2.14", "The proxy is 1192.0.2.14.", False),
        ("192.0.2.14", "Not 192.0.2.140 but 192.0.2.14", True),
        ("192.0.2.14", "192x0y2z14", False),
        ("MEHO-1234", "See MEHO-1234, fixed.", True),
        ("MEHO-1234", "See MEHO-12345.", False),
        ("MEHO-1234", "see meho-1234", False),
        ("vc01.example.test", "https://vc01.example.test/ui", True),
        ("vc01.example.test", "vc01.example.test2", False),
        ("100%_done", "It is 100%_done now", True),
        ("100%_done", "It is 100 xdone now", False),
        ("C:\\temp/x", "open C:\\temp/x", True),
        ("Zürich", "in Zürich.", True),
        ("Z", "Zürich", False),
        ("aa", "aaa aa", True),
    ],
)
async def test_only_the_text_as_written_matches(query: str, text: str, matches: bool) -> None:
    await _add(A, "entry", text)
    found = await search_exact(A, query, limit=10)
    assert _slugs(found) == (["entry"] if matches else [])
    assert found.complete is True


async def test_only_the_current_text_is_searched() -> None:
    service = KbService()
    first, _ = await service.create_entry(A, "host", "host is vc01")
    await service.create_entry(A, "host", "host is vc02", expected_revision=first.revision_id)
    assert _slugs(await search_exact(A, "vc01", limit=5)) == []
    assert _slugs(await search_exact(A, "vc02", limit=5)) == ["host"]


async def test_the_snippet_shows_the_match_in_a_long_text() -> None:
    await _add(A, "long", "x " * 5000 + "ERR-77 here" + " y" * 5000)
    hit = (await search_exact(A, "ERR-77", limit=5)).entry_hits()[0]
    assert "ERR-77 here" in hit.snippet
    assert len(hit.snippet) < 300
    assert hit.coverage == "partial"


async def test_more_matches_than_the_limit_are_reported() -> None:
    for number in range(3):
        await _add(A, f"entry-{number}", "same key K-1")
    cut = await search_exact(A, "K-1", limit=2)
    assert (_slugs(cut), cut.complete) == (["entry-0", "entry-1"], False)
    whole = await search_exact(A, "K-1", limit=3)
    assert (len(_slugs(whole)), whole.complete) == (3, True)


async def test_a_scan_that_stops_early_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exact_search, "EXACT_SCAN_LIMIT", 2)
    for number in range(3):
        await _add(A, f"near-{number}", "K-10")
    found = await search_exact(A, "K-1", limit=5)
    assert (_slugs(found), found.complete) == ([], False)


@pytest.mark.parametrize("query", ["", "  \n", "a\x00b"])
async def test_a_query_that_cannot_be_searched_is_refused(query: str) -> None:
    with pytest.raises(ValueError, match="exact search"):
        await search_exact(A, query, limit=5)


async def test_a_database_error_is_not_an_empty_answer() -> None:
    broken = AsyncMock()
    broken.__aenter__.return_value.stream_scalars.side_effect = ConnectionError("down")
    with (
        patch.object(exact_search, "get_sessionmaker", return_value=lambda: broken),
        pytest.raises(ConnectionError),
    ):
        await search_exact(A, "K-1", limit=5)


async def test_the_filters_mean_the_same_as_in_the_ranked_search() -> None:
    await _add(A, "one", "K-1", tags=["vm", "disk"], product="vsphere", level=1)
    await _add(A, "two", "K-1", tags=["vm"], level=True)

    async def found(**filters: Any) -> list[str]:
        return _slugs(await search_exact(A, "K-1", limit=5, metadata_filters=filters))

    assert await found() == ["one", "two"]
    assert await found(tags=["vm"]) == ["one", "two"]
    assert await found(tags=["disk", "vm"]) == ["one"]
    assert await found(tags="vm") == []
    assert await found(product=None) == []
    assert await found(level=1) == ["one"]
    assert await found(level=True) == ["two"]
    assert _slugs(await search_exact(A, "K-1", limit=5, kind="kb-entry")) == ["one", "two"]
    assert _slugs(await search_exact(A, "K-1", limit=5, kind="other")) == []


async def test_the_time_window_applies() -> None:
    await _add(A, "dated", "K-1", confirmed_at="2026-03-01")
    await _add(A, "undated", "K-1")
    march = datetime(2026, 3, 1, tzinfo=UTC)

    async def found(**limits: datetime) -> list[str]:
        window = TimeWindow(**limits)
        return _slugs(await search_exact(A, "K-1", limit=5, time_window=window))

    assert await found(confirmed_after=march) == ["dated"]
    assert await found(confirmed_after=march + timedelta(days=1)) == []
    assert await found(updated_before=march - timedelta(days=9999)) == []
    assert await found(updated_after=march - timedelta(days=9999)) == ["dated", "undated"]


async def test_another_tenant_sees_only_shared_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_SHARED_TENANT_IDS", str(A))
    get_settings.cache_clear()
    await _add(A, "private", "K-1")
    await _add(A, "company", "K-1", shared=True)
    await _add(B, "own", "K-1")

    async def found(tenant: uuid.UUID, scope: Any) -> list[tuple[str, bool]]:
        hits = (await search_exact(tenant, "K-1", limit=5, scope=scope)).entry_hits()
        return [(hit.slug, hit.shared) for hit in hits]

    assert await found(B, "all") == [("company", True), ("own", False)]
    assert await found(B, "tenant") == [("own", False)]
    assert await found(B, "shared") == [("company", True)]
    assert await found(A, "shared") == [("company", True)]
    assert await found(A, "all") == [("company", True), ("private", False)]


async def test_an_own_entry_hides_a_shared_one_with_its_slug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _add(B, "same", "own text without the key")
    monkeypatch.setenv("KB_SHARED_TENANT_IDS", str(A))
    get_settings.cache_clear()
    await _add(A, "same", "K-1", shared=True)
    assert _slugs(await search_exact(B, "K-1", limit=5)) == []


@pytest.mark.parametrize(
    "bad", [{"source": None}, {"source": "memory"}, {"query": "   "}, {"mode": "fuzzy"}]
)
def test_rest_refuses_what_an_exact_search_cannot_do(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RetrieveRequest(**{"query": "K-1", "source": "kb", "mode": "exact", **bad})


async def test_rest_names_the_mode_and_skips_the_wiki() -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=A, slug="a", name="A", knowledge_wiki_collection="team-wiki"))
    await _add(A, "entry", "K-1")
    operator: Any = SimpleNamespace(
        tenant_id=A, sub="op-1", capabilities=frozenset({"meho-docs"}), tenant_role=None
    )
    body = RetrieveRequest(query="K-1", source="kb", mode="exact")
    answer = await retrieve_endpoint(body, operator)
    assert (answer.mode, answer.complete) == ("exact", True)
    assert [(hit.source, hit.source_id) for hit in answer.hits] == [("kb", "entry")]
    assert answer.wiki is not None
    assert answer.wiki.searched is False
    assert "exact text" in str(answer.wiki.message)


async def test_an_entry_with_an_unreadable_confirmed_date_never_matches_a_limit() -> None:
    await _add(A, "odd", "K-1")
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(Document)
            .where(Document.source == "kb")
            .values(doc_metadata={"confirmed_at": ["not", "a", "date"]})
        )
    window = TimeWindow(confirmed_after=datetime(2000, 1, 1, tzinfo=UTC))
    assert _slugs(await search_exact(A, "K-1", limit=5, time_window=window)) == []
