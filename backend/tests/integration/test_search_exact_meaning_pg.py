# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The meaning half of the operation search finds the real nearest operations (#7642).

The vector index on ``endpoint_descriptor`` is built by the migration on an
empty table and reads 1 of its 100 lists by default. A search through it
returns only the rows of one list, so most of the real nearest operations
are lost. This test loads a catalogue large enough to show that, and checks
that the search's candidates are exactly the nearest ones by cosine.

One more row holds an all-zero vector, the kind the test-mode embedding
writes. Its cosine score is not a number, so it is not a candidate.
"""

from __future__ import annotations

import math
import random
import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, text

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._search import hybrid_search
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from meho_backplane.retrieval.retriever import CANDIDATE_LIMIT

from .conftest import DOCKER_AVAILABLE, SKIP_REASON, pg_engine  # noqa: F401

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111117642")
_CATALOGUE_SIZE = 800
_QUESTION_COUNT = 5
# No operation text holds this word, so the keyword half finds nothing and
# the order of the hits is the meaning order alone.
_QUERY = "zqxjv"
_ZERO_OP_ID = "test.op.zero"


def _unit_vector(rng: random.Random) -> list[float]:
    values = [rng.gauss(0.0, 1.0) for _ in range(EMBEDDING_DIMENSION)]
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture
def catalogue() -> dict[str, list[float]]:
    rng = random.Random(7642)
    return {f"test.op.{n:04d}": _unit_vector(rng) for n in range(_CATALOGUE_SIZE)}


@pytest.fixture
def questions() -> list[list[float]]:
    rng = random.Random(4276)
    return [_unit_vector(rng) for _ in range(_QUESTION_COUNT)]


@pytest.fixture(autouse=True)
def _fresh_caches() -> Iterator[None]:
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()


async def _seed(catalogue: dict[str, list[float]]) -> None:
    rows = {**catalogue, _ZERO_OP_ID: [0.0] * EMBEDDING_DIMENSION}
    async with get_sessionmaker()() as session:
        await session.execute(
            delete(EndpointDescriptor).where(EndpointDescriptor.tenant_id == _TENANT)
        )
        for op_id, vector in rows.items():
            session.add(
                EndpointDescriptor(
                    tenant_id=_TENANT,
                    product="testprod",
                    version="1.0",
                    impl_id="testprod-rest",
                    op_id=op_id,
                    source_kind="ingested",
                    method="GET",
                    path=f"/api/{op_id}",
                    summary=f"Read item {op_id}.",
                    description="Reads one item.",
                    parameter_schema={"type": "object"},
                    embedding=vector,
                    is_enabled=True,
                )
            )
        await session.commit()
        # Fresh statistics, as autovacuum keeps them on a live install. Without
        # them PostgreSQL guesses a tiny table and sorts the rows itself, so the
        # old query would not use the vector index and the test could not fail.
        await session.execute(text("ANALYZE endpoint_descriptor"))
        await session.commit()


@pytest.mark.asyncio
async def test_meaning_candidates_are_the_exact_nearest_operations(
    pg_engine: None,  # noqa: F811 -- fixture
    catalogue: dict[str, list[float]],
    questions: list[list[float]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(catalogue)
    service = AsyncMock()
    monkeypatch.setattr("meho_backplane.operations._search.get_embedding_service", lambda: service)

    for question in questions:
        service.encode_one.return_value = question
        exact = sorted(
            catalogue, key=lambda op_id: _cosine(catalogue[op_id], question), reverse=True
        )
        async with get_sessionmaker()() as session:
            hits = await hybrid_search(
                session,
                tenant_id=_TENANT,
                product="testprod",
                version="1.0",
                impl_id="testprod-rest",
                group_id=None,
                query=_QUERY,
                limit=CANDIDATE_LIMIT,
            )
        assert all(hit.bm25_score is None for hit in hits)
        assert _ZERO_OP_ID not in [hit.op_id for hit in hits]
        assert [hit.op_id for hit in hits] == exact[:CANDIDATE_LIMIT]
