# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A JSON-answer client for an OpenAI-compatible model server.

The ``ask_docs`` model steps (question expansion and answer writing) call a
:class:`~meho_backplane.operations.ingest.llm_groups.StructuredJsonLlmClient`.
:class:`~meho_backplane.operations.ingest.anthropic_client.AnthropicMessagesLlmClient`
is the Anthropic one. This module is the one for an OpenAI-compatible
server (vLLM, Ollama, OpenRouter, OpenAI), used when
``AGENT_MODEL_BACKEND=openai``.

It reads the same settings as the agent runs: ``OPENAI_BASE_URL``,
``OPENAI_API_KEY`` and ``OPENAI_DEFAULT_MODEL`` with the ``openai:`` prefix
removed (:func:`~meho_backplane.agent.models.bare_openai_model_name`).

Fail closed:

* No ``OPENAI_BASE_URL`` or no ``OPENAI_API_KEY`` raises
  :class:`LlmClientUnavailable` before any request, so ``ask_docs`` answers
  ``model_unavailable`` (or ``expand_failed``) with a sentence that names
  the setting. An empty base URL would send the question to OpenAI's own
  servers, so it is refused here.
* An empty model name (``OPENAI_DEFAULT_MODEL`` is only ``openai:``)
  raises :class:`LlmClientUnavailable` before any request.
* A server that refuses the request (HTTP 400, 404 or 422), for example
  because it does not know the model or cannot force a JSON-schema answer,
  raises :class:`LlmClientUnavailable`
  too. The message names only the status code, never the server's answer
  text, which can repeat the question.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast

import structlog

from meho_backplane.operations.ingest.llm_groups import LlmJsonResult
from meho_backplane.operations.ingest.pipeline import LlmClientUnavailable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from openai import AsyncOpenAI

__all__ = [
    "OpenAICompatJsonLlmClient",
    "build_openai_compat_llm_client",
]

_log = structlog.get_logger(__name__)

#: Request timeout (seconds) and retry ceiling, the same bounds the
#: Anthropic client uses, so a hung model server fails the step fast.
_LLM_TIMEOUT_SECONDS: Final[float] = 120.0
_LLM_MAX_RETRIES: Final[int] = 1

#: The schema name sent in ``response_format``. OpenAI requires one.
_SCHEMA_NAME: Final[str] = "answer"

#: Chat Completions ``finish_reason`` -> the Messages-API ``stop_reason``
#: the callers check. ``length`` is an output-token cutoff.
_STOP_REASONS: Final[Mapping[str, str]] = {"length": "max_tokens", "stop": "end_turn"}


class OpenAICompatJsonLlmClient:
    """:class:`StructuredJsonLlmClient` on an OpenAI-compatible Chat Completions API.

    One instance wraps one SDK client and one bare model name. Retries and
    timeouts belong to the injected :class:`openai.AsyncOpenAI` client.
    """

    def __init__(self, *, client: AsyncOpenAI, model: str) -> None:
        self._client = client
        self._model = model

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        """Return the model's raw text (the caller checks the JSON)."""
        result = await self.generate_structured_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=max_output_tokens,
        )
        return result.text

    async def generate_structured_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        response_format: Mapping[str, object] | None = None,
    ) -> LlmJsonResult:
        """Return the raw text and stop reason, optionally forcing a JSON schema.

        ``response_format`` is the Messages-API shape
        (``{"type": "json_schema", "schema": {...}}``). It is sent as the
        Chat Completions ``json_schema`` response format. ``strict`` stays
        off: the answer schema has an optional field, which OpenAI's strict
        mode refuses, and vLLM enforces the schema either way.
        """
        import openai
        from openai.types.chat import ChatCompletionMessageParam
        from openai.types.chat.completion_create_params import ResponseFormat

        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        try:
            if response_format is None:
                completion = await self._client.chat.completions.create(
                    model=self._model,
                    max_tokens=max_output_tokens,
                    messages=messages,
                )
            else:
                schema = cast("Mapping[str, object]", response_format.get("schema") or {})
                wire_format: ResponseFormat = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": _SCHEMA_NAME,
                        "schema": dict(schema),
                        "strict": False,
                    },
                }
                completion = await self._client.chat.completions.create(
                    model=self._model,
                    max_tokens=max_output_tokens,
                    messages=messages,
                    response_format=wire_format,
                )
        except (
            openai.BadRequestError,
            openai.NotFoundError,
            openai.UnprocessableEntityError,
        ) as exc:
            raise LlmClientUnavailable(
                f"the OpenAI-compatible model server (OPENAI_BASE_URL) refused the "
                f"request with HTTP {exc.status_code}; check OPENAI_DEFAULT_MODEL and "
                "that the server can answer in a JSON schema format",
            ) from None
        if not completion.choices:
            # No answer at all: the caller's parser turns "" into a typed error.
            return LlmJsonResult(text="", stop_reason=None)
        choice = completion.choices[0]
        finish = choice.finish_reason
        return LlmJsonResult(
            text=choice.message.content or "",
            stop_reason=_STOP_REASONS.get(finish, finish) if finish else None,
        )


def build_openai_compat_llm_client() -> OpenAICompatJsonLlmClient:
    """Build the client from ``OPENAI_BASE_URL``, ``OPENAI_API_KEY`` and the model name.

    Raises:
        LlmClientUnavailable: ``OPENAI_BASE_URL`` or ``OPENAI_API_KEY`` is
            not set, or the model name is empty. No request is sent.
    """
    from openai import AsyncOpenAI

    from meho_backplane.agent.models import bare_openai_model_name
    from meho_backplane.settings import get_settings

    settings = get_settings()
    if not settings.openai_base_url:
        raise LlmClientUnavailable(
            "AGENT_MODEL_BACKEND is openai, but OPENAI_BASE_URL is not set; "
            "set it to the address of your OpenAI-compatible model server.",
        )
    if not settings.openai_api_key.get_secret_value():
        raise LlmClientUnavailable(
            "AGENT_MODEL_BACKEND is openai, but OPENAI_API_KEY is not set; "
            "set it to the key of your OpenAI-compatible model server.",
        )
    model = bare_openai_model_name(settings.openai_default_model).strip()
    if not model:
        raise LlmClientUnavailable(
            "AGENT_MODEL_BACKEND is openai, but OPENAI_DEFAULT_MODEL names no model; "
            "set it to a model your OpenAI-compatible server serves.",
        )
    _log.info("docs_answer_llm_client_built", backend="openai", model=model)
    return OpenAICompatJsonLlmClient(
        client=AsyncOpenAI(
            base_url=settings.openai_base_url,
            api_key=settings.openai_api_key.get_secret_value(),
            timeout=_LLM_TIMEOUT_SECONDS,
            max_retries=_LLM_MAX_RETRIES,
        ),
        model=model,
    )
