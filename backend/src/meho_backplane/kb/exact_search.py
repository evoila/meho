# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Exact knowledge search: the query text as it is written, no ranking.

``mode=exact`` finds the entries whose **current** body holds the query
exactly as written (same letter case, same punctuation), with no letter
or digit directly before or after it. So ``192.0.2.14`` does not find
``192.0.2.140``, and ``MEHO-12`` does not find ``MEHO-1234``.

This is a plain scan of the entry bodies: no trigram index is needed, so
it works on every PostgreSQL install. The database keeps the rows that
contain the text (``LIKE``), and the letter-or-digit rule, the metadata
filters and the time window are checked here on each of those rows. At
most :data:`EXACT_SCAN_LIMIT` rows are read. When the scan stops there, or
more entries match than *limit*, the result says ``complete=False``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import aliased

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Document
from meho_backplane.kb.schemas import KB_SOURCE, META_SHARED, KbEntrySearchHit
from meho_backplane.kb.service import KbSearchScope
from meho_backplane.kb.shared import shared_owner_tenants, visible_to
from meho_backplane.retrieval.retriever import RetrievalHit
from meho_backplane.retrieval.time_window import TimeWindow, parse_time_limit

__all__ = [
    "EXACT_SCAN_LIMIT",
    "KbExactResult",
    "KbSearchMode",
    "check_exact_query",
    "search_exact",
]

#: How a knowledge search looks for the query: ``ranked`` (full text plus
#: meaning, the default) or ``exact`` (this module).
KbSearchMode = Literal["ranked", "exact"]

#: Most rows one exact search reads from the database.
EXACT_SCAN_LIMIT: Final[int] = 1000

#: Rows fetched at a time, so a scan does not hold every body in memory.
_FETCH_ROWS: Final[int] = 50

#: Characters of the body shown before and after the match.
_CONTEXT_CHARS: Final[int] = 100

#: An exact match has no rank. Every hit carries this score.
_EXACT_SCORE: Final[float] = 1.0


@dataclass(frozen=True)
class _Match:
    doc: Document
    excerpt: str


@dataclass(frozen=True)
class KbExactResult:
    """The matching entries, A to Z by slug.

    ``complete`` is ``False`` when more entries match than were asked for,
    or when the scan stopped at :data:`EXACT_SCAN_LIMIT` rows.
    """

    matches: list[_Match]
    complete: bool

    def entry_hits(self) -> list[KbEntrySearchHit]:
        """Return the matches as ``search_knowledge`` hits; the snippet surrounds the match."""
        owners = shared_owner_tenants()
        return [
            KbEntrySearchHit(
                slug=match.doc.source_id,
                tenant_id=match.doc.tenant_id,
                shared=_is_shared(match.doc, owners),
                snippet=match.excerpt,
                metadata=match.doc.doc_metadata,
                fused_score=_EXACT_SCORE,
                bm25_score=None,
                cosine_score=None,
                bm25_rank=None,
                cosine_rank=None,
            )
            for match in self.matches
        ]

    def retrieval_hits(self) -> list[RetrievalHit]:
        """Return the matches as ``/api/v1/retrieve`` hits; ``body`` surrounds the match."""
        return [
            RetrievalHit(
                document_id=match.doc.id,
                tenant_id=match.doc.tenant_id,
                source=match.doc.source,
                source_id=match.doc.source_id,
                kind=match.doc.kind,
                body=match.excerpt,
                doc_metadata=match.doc.doc_metadata,
                created_at=match.doc.created_at,
                updated_at=match.doc.updated_at,
                fused_score=_EXACT_SCORE,
                bm25_score=None,
                cosine_score=None,
                bm25_rank=None,
                cosine_rank=None,
            )
            for match in self.matches
        ]


def check_exact_query(query: str) -> str:
    """Return *query* unchanged; raise :class:`ValueError` when it cannot be searched."""
    if not query.strip():
        raise ValueError("an exact search needs a query that is not blank")
    if "\x00" in query:
        raise ValueError("an exact search cannot look for a NUL character")
    return query


async def search_exact(
    tenant_id: uuid.UUID,
    query: str,
    *,
    limit: int,
    kind: str | None = None,
    metadata_filters: Mapping[str, Any] | None = None,
    time_window: TimeWindow | None = None,
    scope: KbSearchScope = "all",
) -> KbExactResult:
    """Return up to *limit* entries *tenant_id* may read that hold *query* exactly.

    The filters, the time window and the scope mean the same as in the
    ranked search. An own entry wins over a shared entry of another tenant
    with the same slug, as in every other read. Database errors propagate.
    """
    check_exact_query(query)
    own = aliased(Document)
    stmt = (
        select(Document)
        .where(
            Document.source == KB_SOURCE,
            visible_to(tenant_id),
            Document.body.contains(query, autoescape=True),
            (Document.tenant_id == tenant_id)
            | ~select(own.id)
            .where(
                own.tenant_id == tenant_id,
                own.source == KB_SOURCE,
                own.source_id == Document.source_id,
            )
            .exists(),
        )
        .order_by(Document.source_id, Document.id)
        .limit(EXACT_SCAN_LIMIT + 1)
        .execution_options(yield_per=_FETCH_ROWS)
    )
    if scope == "tenant":
        stmt = stmt.where(Document.tenant_id == tenant_id)
    if kind is not None:
        stmt = stmt.where(Document.kind == kind)

    owners = shared_owner_tenants()
    matches: list[_Match] = []
    read = 0
    async with get_sessionmaker()() as session:
        async for doc in await session.stream_scalars(stmt):
            read += 1
            if read > EXACT_SCAN_LIMIT:
                return KbExactResult(matches, complete=False)
            at = _find_whole(doc.body, query)
            if at is None or (scope == "shared" and not _is_shared(doc, owners)):
                continue
            if not _holds(doc.doc_metadata, dict(metadata_filters or {})):
                continue
            if time_window is not None and not _in_window(doc, time_window):
                continue
            if len(matches) == limit:
                return KbExactResult(matches, complete=False)
            session.expunge(doc)
            matches.append(_Match(doc, _excerpt(doc.body, at, len(query))))
    return KbExactResult(matches, complete=True)


def _find_whole(body: str, query: str) -> int | None:
    """Return where *query* stands in *body* with no letter or digit next to it."""
    at = body.find(query)
    while at != -1:
        end = at + len(query)
        if not body[max(at - 1, 0) : at].isalnum() and not body[end : end + 1].isalnum():
            return at
        at = body.find(query, at + 1)
    return None


def _excerpt(body: str, at: int, length: int) -> str:
    """Return the match with some text around it; ``…`` marks a cut end."""
    start = max(at - _CONTEXT_CHARS, 0)
    end = at + length + _CONTEXT_CHARS
    return ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")


def _is_shared(doc: Document, owners: frozenset[uuid.UUID]) -> bool:
    return doc.doc_metadata.get(META_SHARED) is True and doc.tenant_id in owners


def _holds(stored: Any, wanted: Any) -> bool:
    """Say whether *stored* contains *wanted*, by the rule of PostgreSQL ``jsonb @>``."""
    if isinstance(wanted, dict):
        return isinstance(stored, dict) and all(
            key in stored and _holds(stored[key], value) for key, value in wanted.items()
        )
    if isinstance(wanted, list):
        return isinstance(stored, list) and all(
            any(_holds(item, value) for item in stored) for value in wanted
        )
    # In JSON ``true`` is not ``1``; in Python they are equal.
    return isinstance(stored, bool) == isinstance(wanted, bool) and bool(stored == wanted)


def _in_window(doc: Document, window: TimeWindow) -> bool:
    updated = doc.updated_at if doc.updated_at.tzinfo else doc.updated_at.replace(tzinfo=UTC)
    try:
        confirmed = parse_time_limit("confirmed_at", doc.doc_metadata.get("confirmed_at"))
    except ValueError:
        confirmed = None
    return _between(updated, window.updated_after, window.updated_before) and _between(
        confirmed, window.confirmed_after, window.confirmed_before
    )


def _between(value: datetime | None, after: datetime | None, before: datetime | None) -> bool:
    """Both ends count. A missing *value* never matches a limit that is set."""
    if after is None and before is None:
        return True
    if value is None:
        return False
    return (after is None or value >= after) and (before is None or value <= before)
