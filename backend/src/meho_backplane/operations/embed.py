# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Endpoint-surface embedding helpers for the G0.6 operation substrate.

Two small responsibilities so the registration helper
:func:`~meho_backplane.operations.typed_register.register_typed_operation`
stays readable:

* :func:`build_embedding_text` -- canonicalises the text the embedding
  is computed from. Every consumer that needs the change-detection
  hash recomputes it from the same composer, so a future tweak to
  what counts as "embeddable surface" (e.g. adding ``group_key``
  prose) lands in exactly one place.
* :func:`compute_embedding_text_hash` -- thin SHA-256 wrapper around
  the composed text. Reuses the existing G0.4-T3 ``compute_body_hash``
  contract (UTF-8 encoded, 64-char hex) so the substrate doesn't
  fork the change-detection algorithm. The function is kept here
  rather than re-exporting the indexer's helper directly so the
  endpoint surface owns its own load-bearing import path -- callers
  in T5 / T8 / G0.7 can swap in a different hash algorithm for this
  surface without touching the retrieval substrate.
* :func:`encode_endpoint_text` -- ``asyncio.to_thread``-wrapped
  ``encode_one`` against the process-wide :class:`EmbeddingService`.
  Returns the 384-dim ``list[float]`` matching
  :attr:`~meho_backplane.db.models.EndpointDescriptor.embedding` /
  :data:`~meho_backplane.retrieval.embedding.EMBEDDING_DIMENSION`.

The split between text composition and embedding compute lets the
register helper short-circuit on body-hash match (recompute the hash
of the persisted row's text, compare to the incoming hash) without
calling the embedding service at all -- the dominant connector-init
shape on restart.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence

from meho_backplane.redaction.flight_recorder.families import has_no_trace_body_tag
from meho_backplane.retrieval.embedding import (
    EMBEDDING_DIMENSION,
    EmbeddingService,
    get_embedding_service,
    passage_text,
)
from meho_backplane.retrieval.indexer import compute_body_hash

__all__ = [
    "build_embedding_text",
    "compute_embedding_text_hash",
    "encode_endpoint_text",
    "encode_endpoint_texts",
]

#: Texts per call of :meth:`EmbeddingService.encode` in :func:`encode_endpoint_texts`.
_ENCODE_BATCH = 64

#: A hook for the tests and the local dev server, not a setting: no
#: variable turns it on. When ``True``, the default path (no explicit
#: service) gives a zero vector instead of loading the embedding model
#: (#771). ``tests/conftest.py`` sets it with ``monkeypatch``;
#: ``dev/devserver.py`` sets it for the console dev loop. Operation search
#: ranks meaninglessly with it on, so MEHO itself never sets it (#8056).
STUB_DEFAULT_EMBEDDING: bool = False


def build_embedding_text(
    *,
    summary: str,
    description: str,
    custom_description: str | None,
    tags: Iterable[str] | None,
) -> str:
    """Compose the canonical embeddable text for an endpoint descriptor.

    Layout (locked by Task #395 contract):

    ``summary + "\\n\\n" + description + "\\n\\n" + (custom_description or "")``
    ``+ "\\n" + " ".join(tags or [])``

    The blank-line separator between ``summary`` / ``description`` /
    ``custom_description`` keeps the tokenisation paragraph-aware --
    the BGE-small embedding model the retrieval service uses gives
    paragraph-bounded text noticeably better cluster geometry than a
    single space-joined run, per BGE's own evaluation card. The tags
    join is a single space because each tag is a short keyword token
    where paragraph semantics would dilute the signal.

    ``tags`` defaults to ``[]`` when ``None`` so callers can pass
    ``None`` without a defensive shim at every call site; the trailing
    ``"\\n"`` separator stays in either case so the composed shape is
    stable across "no tags" and "empty tag list" inputs (both produce
    a trailing ``"\\n"`` followed by an empty join).

    The tag ``no-trace-body`` is left out: it only keeps bodies out of the
    trace, so it must not change how search ranks the operation.
    """
    tag_list = [tag for tag in tags or [] if not has_no_trace_body_tag([tag])]
    return (
        summary
        + "\n\n"
        + description
        + "\n\n"
        + (custom_description or "")
        + "\n"
        + " ".join(tag_list)
    )


def compute_embedding_text_hash(text: str) -> str:
    """SHA-256 hex digest of *text* (UTF-8 encoded).

    Delegates to :func:`~meho_backplane.retrieval.indexer.compute_body_hash`
    so the operation substrate inherits the retrieval substrate's
    change-detection contract verbatim (UTF-8 encoding, 64-char
    hex, deterministic). A future hash-algorithm swap for the
    endpoint surface specifically -- e.g. switching to BLAKE2b for
    performance -- lands here without disturbing the retrieval
    pipeline.
    """
    return compute_body_hash(text)


async def encode_endpoint_text(
    text: str,
    *,
    service: EmbeddingService | None = None,
) -> list[float]:
    """Embed *text* into the 384-dim dense vector used by ``endpoint_descriptor``.

    Thin wrapper around :meth:`EmbeddingService.encode_one` so the
    registration helper has a single call shape and tests can inject
    a mock service. ``service=None`` resolves the process-wide
    singleton via :func:`get_embedding_service`; passing an explicit
    service is the supported test seam (production callers never
    bother).
    """
    if service is None:
        # Default path (production + the per-test app-lifespan boot's
        # run_typed_op_registrars). The #771 test stub applies ONLY
        # here — never when a caller passes an explicit service, which
        # is the deterministic-embedding test seam
        # (e.g. test_operations_meta_tools seeds [0.1]*384 vectors and
        # asserts ranking against them). Stubbing the default path skips
        # the fastembed encode that dominates the per-test lifespan boot
        # (~5.5s local / 35-47s CI per app-booting test); descriptor rows
        # still INSERT with a valid-shaped zero vector, so tool-
        # registration / RBAC / schema tests (which never read the
        # vector) are unaffected.
        if STUB_DEFAULT_EMBEDDING:
            return [0.0] * EMBEDDING_DIMENSION
        service = get_embedding_service()
    return await service.encode_one(passage_text(text))


async def encode_endpoint_texts(
    texts: Sequence[str],
    *,
    service: EmbeddingService | None = None,
) -> list[list[float]]:
    """Embed many *texts* at once: one :meth:`EmbeddingService.encode` call per 64 texts.

    The answer has one vector per text, in the order of *texts*. A service
    that gives back another number of vectors raises :exc:`ValueError`, so
    no row ever gets the vector of another text. ``service=None`` works like
    :func:`encode_endpoint_text`, the test stub included.
    """
    if not texts:
        return []
    if service is None:
        if STUB_DEFAULT_EMBEDDING:
            return [[0.0] * EMBEDDING_DIMENSION for _ in texts]
        service = get_embedding_service()
    vectors: list[list[float]] = []
    for start in range(0, len(texts), _ENCODE_BATCH):
        chunk = [passage_text(text) for text in texts[start : start + _ENCODE_BATCH]]
        encoded = await service.encode(chunk)
        if len(encoded) != len(chunk):
            raise ValueError(
                f"the embedding service gave {len(encoded)} vectors for {len(chunk)} texts"
            )
        vectors.extend(encoded)
        # Let other tasks on the event loop run between two calls.
        await asyncio.sleep(0)
    return vectors
