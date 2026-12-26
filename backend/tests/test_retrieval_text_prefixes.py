# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The text MEHO puts in front of a question and of a stored text (#6787).

``intfloat/multilingual-e5-small`` was trained with ``query: `` and
``passage: `` in front of its input. The default model gets the plain text.
No test here downloads a model.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastembed import TextEmbedding
from fastembed.text.custom_text_embedding import CustomTextEmbedding
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Document
from meho_backplane.operations.embed import encode_endpoint_text, encode_endpoint_texts
from meho_backplane.retrieval.embedding import (
    DEFAULT_EMBEDDING_MODEL,
    MULTILINGUAL_E5_SMALL,
    EmbeddingService,
    PassageTokenizer,
    _register_custom_model,
    passage_text,
    query_text,
)
from meho_backplane.retrieval.indexer import (
    IndexItem,
    compute_body_hash,
    index_document,
    prepare_index_batch,
)
from meho_backplane.retrieval.retriever import retrieve
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import required_settings_env  # noqa: F401 -- autouse fixture

_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

#: (model, prefix of a question, prefix of a stored text)
_MODELS = [
    pytest.param(DEFAULT_EMBEDDING_MODEL, "", "", id="default"),
    pytest.param("example/other-model", "", "", id="other"),
    pytest.param(MULTILINGUAL_E5_SMALL, "query: ", "passage: ", id="e5"),
    # fastembed finds a model in any case, so the prefixes must too.
    pytest.param("intfloat/Multilingual-E5-Small", "query: ", "passage: ", id="e5-other-case"),
]


def _use_model(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    monkeypatch.setenv("RETRIEVAL_EMBEDDING_MODEL", model)
    get_settings.cache_clear()


class _RecordingService:
    """Keeps each text it is asked to encode."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def encode(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.1] * 384 for _ in texts]

    async def encode_one(self, text: str) -> list[float]:
        return (await self.encode([text]))[0]


@pytest.mark.parametrize("text", ["", "   ", "Wie starte ich den Dienst neu?", "query: x"])
@pytest.mark.parametrize(("model", "query", "passage"), _MODELS)
def test_prefix_of_each_model(
    monkeypatch: pytest.MonkeyPatch, model: str, query: str, passage: str, text: str
) -> None:
    _use_model(monkeypatch, model)
    assert query_text(text) == query + text
    assert passage_text(text) == passage + text


@pytest.mark.parametrize(("model", "query", "passage"), _MODELS)
async def test_a_search_question_gets_the_query_prefix(
    monkeypatch: pytest.MonkeyPatch, model: str, query: str, passage: str
) -> None:
    _use_model(monkeypatch, model)
    service = _RecordingService()
    words = AsyncMock(return_value=[])
    with (
        patch("meho_backplane.retrieval.retriever.get_embedding_service", return_value=service),
        patch("meho_backplane.retrieval.retriever._bm25_candidates", words),
        patch("meho_backplane.retrieval.retriever._cosine_candidates", AsyncMock(return_value=[])),
        patch("meho_backplane.retrieval.retriever._hydrate_hits", AsyncMock(return_value=[])),
    ):
        await retrieve(_TENANT_A, "Dienst neu starten", source="kb", session=AsyncMock())
    assert service.texts == [f"{query}Dienst neu starten"]
    # The word search gets the plain question.
    assert {call.args[2] for call in words.await_args_list} == {"Dienst neu starten"}


@pytest.mark.parametrize(("model", "query", "passage"), _MODELS)
async def test_stored_texts_get_the_passage_prefix_and_the_rows_stay_plain(
    monkeypatch: pytest.MonkeyPatch, model: str, query: str, passage: str
) -> None:
    """Two tenants store the same page: each gets its own row with the plain body."""
    _use_model(monkeypatch, model)
    service = _RecordingService()
    body = "Den Dienst neu starten."
    with patch("meho_backplane.retrieval.indexer.get_embedding_service", return_value=service):
        for tenant in (_TENANT_A, _TENANT_B):
            await index_document(tenant, "kb", "page", "kb-entry", body)
        await prepare_index_batch(
            _TENANT_A,
            [
                IndexItem(source="kb", source_id="a", kind="k", body="body", metadata={}),
                IndexItem(
                    source="kb", source_id="b", kind="k", body="b", metadata={}, embed_text="T > b"
                ),
            ],
        )
    assert service.texts == [passage + text for text in (body, body, "body", "T > b")]
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(Document))).scalars().all()
    assert {row.tenant_id for row in rows} == {_TENANT_A, _TENANT_B}
    assert {(row.body, row.body_hash) for row in rows} == {(body, compute_body_hash(body))}


@pytest.mark.parametrize(("model", "query", "passage"), _MODELS)
async def test_operation_texts_get_the_passage_prefix(
    monkeypatch: pytest.MonkeyPatch, model: str, query: str, passage: str
) -> None:
    _use_model(monkeypatch, model)
    service: Any = _RecordingService()
    await encode_endpoint_text("List pods.", service=service)
    await encode_endpoint_texts([f"Read {n}." for n in range(70)], service=service)
    assert service.texts == [f"{passage}List pods."] + [f"{passage}Read {n}." for n in range(70)]


class _WordTokenizer:
    """One token per word, and the two special tokens of a BERT-style model."""

    def encode(self, text: str, add_special_tokens: bool) -> Any:
        return type("E", (), {"ids": [0, *range(len(text.split())), 0]})()


def test_the_passage_count_holds_the_prefix() -> None:
    assert PassageTokenizer(_WordTokenizer(), 512).count("two words") == 4
    assert PassageTokenizer(_WordTokenizer(), 512, "passage: ").count("two words") == 5
    assert PassageTokenizer(_WordTokenizer(), 512, "passage: ").count("") == 3


@pytest.fixture
def _empty_model_list(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """fastembed keeps added models for the whole process; start and end without them."""
    monkeypatch.setattr(CustomTextEmbedding, "SUPPORTED_MODELS", [])
    monkeypatch.setattr(CustomTextEmbedding, "POSTPROCESSING_MAPPING", {})
    yield


def _listed() -> list[str]:
    names = [str(model["model"]).lower() for model in TextEmbedding.list_supported_models()]
    return [name for name in names if name == MULTILINGUAL_E5_SMALL]


@pytest.mark.usefixtures("_empty_model_list")
def test_the_model_is_named_to_fastembed_once() -> None:
    _register_custom_model(DEFAULT_EMBEDDING_MODEL)
    assert _listed() == []
    _register_custom_model("intfloat/Multilingual-E5-Small")
    _register_custom_model(MULTILINGUAL_E5_SMALL)
    assert _listed() == [MULTILINGUAL_E5_SMALL]
    (model,) = CustomTextEmbedding.SUPPORTED_MODELS
    assert (model.dim, model.model_file) == (384, "onnx/model.onnx")


@pytest.mark.usefixtures("_empty_model_list")
async def test_a_model_that_cannot_be_loaded_is_an_error(tmp_path: Path) -> None:
    """No vector and no quiet change to another model when the files are missing."""
    service = EmbeddingService(MULTILINGUAL_E5_SMALL, str(tmp_path))
    with (
        patch("fastembed.TextEmbedding.__init__", side_effect=ValueError("could not download")),
        pytest.raises(RuntimeError, match=r"multilingual-e5-small.*could not download"),
    ):
        await service.encode_one("text")
