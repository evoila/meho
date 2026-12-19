# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pick the model client for the ``ask_docs`` model steps from ``AGENT_MODEL_BACKEND``.

Question expansion (:mod:`~meho_backplane.docs_search.expansion`) and answer
writing (:mod:`~meho_backplane.docs_search.synthesis`) use the model server
the agent runs use (B-143):

* ``anthropic`` (the default): the Anthropic client, as before.
* ``openai``: the OpenAI-compatible client
  (:func:`~meho_backplane.operations.ingest.build_openai_compat_llm_client`).
  No request goes to Anthropic.
* ``bedrock`` and ``vcf-paif``: docs answers do not support them yet. The
  step stops with :class:`LlmClientUnavailable` (``model_unavailable``),
  and no request goes to Anthropic.

The group summaries at connector ingest do not follow this setting; they
keep the Anthropic client.
"""

from __future__ import annotations

from typing import cast

from meho_backplane.operations.ingest import (
    LlmClientUnavailable,
    StructuredJsonLlmClient,
    build_anthropic_ingest_llm_client,
    build_openai_compat_llm_client,
)

__all__ = ["build_docs_answer_llm_client"]


def build_docs_answer_llm_client() -> StructuredJsonLlmClient:
    """Return the ``ask_docs`` model client for the configured ``AGENT_MODEL_BACKEND``.

    Raises:
        LlmClientUnavailable: the chosen model server is not set up, or
            docs answers do not support it. No request is sent.
    """
    from meho_backplane.settings import get_settings

    backend = get_settings().agent_model_backend
    if backend == "anthropic":
        # Typed ``-> LlmClient`` for the grouping pass; the client it
        # returns also satisfies ``StructuredJsonLlmClient``.
        return cast(StructuredJsonLlmClient, build_anthropic_ingest_llm_client())
    if backend == "openai":
        return build_openai_compat_llm_client()
    raise LlmClientUnavailable(
        f"docs answers do not support AGENT_MODEL_BACKEND={backend} yet; "
        "set AGENT_MODEL_BACKEND to anthropic or openai to use ask_docs.",
    )
