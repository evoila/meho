# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``ask_docs`` JSON-answer client for an OpenAI-compatible server.

Only the ``httpx2`` transport of the ``openai`` SDK is replaced, so each test
reads the request exactly as it would go on the wire. No network is used.

* The request goes to ``OPENAI_BASE_URL`` with the key, the bare model name,
  the system and user prompts and the output-token cap.
* A schema is sent as the Chat Completions ``json_schema`` response format;
  without a schema no response format is sent.
* ``finish_reason`` ``length`` comes back as ``max_tokens``, so a cut-off
  answer is reported as truncated.
* No base URL or no key stops before any request, with a sentence naming
  the setting.
* A server that refuses the request stops with ``LlmClientUnavailable`` and
  never repeats the server's answer text; a 5xx is raised, never an empty
  answer.
* The key never reaches a log line or an error message.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx2
import openai
import pytest
from structlog.testing import capture_logs

from meho_backplane.operations.ingest import (
    LlmClientUnavailable,
    OpenAICompatJsonLlmClient,
    build_openai_compat_llm_client,
)
from meho_backplane.settings import get_settings

from ._httpx2_capture import OPENAI_TEXT_REPLY, capture_httpx2_requests, no_httpx2_egress

pytestmark = pytest.mark.asyncio

_BASE_URL = "http://model-server.invalid/v1"
_MODEL = "meta-llama/Llama-3.1-8B-Instruct"
#: A made-up key: it must never show up in a log line or an error.
_FAKE_KEY = "sk-made-up-docs-key-do-not-log"
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the settings Settings needs and a working OpenAI-compatible setup."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("AGENT_MODEL_BACKEND", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", _BASE_URL)
    monkeypatch.setenv("OPENAI_API_KEY", _FAKE_KEY)
    monkeypatch.setenv("OPENAI_DEFAULT_MODEL", f"openai:{_MODEL}")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _reply(content: str | None, finish_reason: str = "stop") -> dict[str, Any]:
    return {
        **OPENAI_TEXT_REPLY,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
    }


def _server(
    monkeypatch: pytest.MonkeyPatch, status: int = 200, body: dict[str, Any] | None = None
) -> list[httpx2.Request]:
    payload = body if body is not None else _reply('{"answer": "ok"}')
    return capture_httpx2_requests(monkeypatch, lambda _req: httpx2.Response(status, json=payload))


async def _ask(response_format: dict[str, Any] | None = None) -> Any:
    client = build_openai_compat_llm_client()
    return await client.generate_structured_json(
        system_prompt="system text",
        user_prompt="user text",
        max_output_tokens=321,
        response_format=response_format,
    )


async def test_request_goes_to_the_base_url_with_bare_model_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One request to ``OPENAI_BASE_URL``; the ``openai:`` prefix is removed."""
    sent = _server(monkeypatch)

    result = await _ask()

    assert len(sent) == 1
    assert str(sent[0].url) == f"{_BASE_URL}/chat/completions"
    assert sent[0].headers["Authorization"] == f"Bearer {_FAKE_KEY}"
    body = json.loads(sent[0].content)
    assert body["model"] == _MODEL
    assert body["max_tokens"] == 321
    assert body["messages"] == [
        {"role": "system", "content": "system text"},
        {"role": "user", "content": "user text"},
    ]
    assert "response_format" not in body
    assert (result.text, result.stop_reason) == ('{"answer": "ok"}', "end_turn")


async def test_schema_is_sent_as_json_schema_response_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Messages-API schema shape becomes the Chat Completions one."""
    sent = _server(monkeypatch)

    await _ask({"type": "json_schema", "schema": _SCHEMA})

    assert json.loads(sent[0].content)["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "answer", "schema": _SCHEMA, "strict": False},
    }


async def test_generate_json_returns_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grouping-style call returns the bare text."""
    _server(monkeypatch, body=_reply('{"queries": ["a"]}'))
    client = build_openai_compat_llm_client()

    text = await client.generate_json(system_prompt="s", user_prompt="u", max_output_tokens=10)

    assert text == '{"queries": ["a"]}'


async def test_length_finish_is_reported_as_max_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cut-off answer reaches the caller as ``max_tokens`` (its truncated check)."""
    _server(monkeypatch, body=_reply('{"answer": "cut', finish_reason="length"))

    result = await _ask()

    assert result.stop_reason == "max_tokens"


@pytest.mark.parametrize(
    "body",
    [
        _reply(None),
        {**OPENAI_TEXT_REPLY, "choices": []},
    ],
    ids=["null-content", "no-choices"],
)
async def test_empty_answer_is_empty_text(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> None:
    """No content becomes ``""``; the caller's parser turns that into its typed error."""
    _server(monkeypatch, body=body)

    result = await _ask()

    assert result.text == ""


@pytest.mark.parametrize("unset", ["OPENAI_BASE_URL", "OPENAI_API_KEY"])
async def test_missing_setting_stops_before_any_request(
    monkeypatch: pytest.MonkeyPatch, unset: str
) -> None:
    """No base URL (which would mean OpenAI's own servers) or no key: no request."""
    monkeypatch.setenv(unset, "")
    get_settings.cache_clear()

    with no_httpx2_egress(), pytest.raises(LlmClientUnavailable) as excinfo:
        build_openai_compat_llm_client()

    assert unset in str(excinfo.value)
    assert "AGENT_MODEL_BACKEND is openai" in str(excinfo.value)


@pytest.mark.parametrize("model", ["openai:", "openai:  "])
async def test_empty_model_name_stops_before_any_request(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """A model name that is empty once ``openai:`` is removed: no request."""
    monkeypatch.setenv("OPENAI_DEFAULT_MODEL", model)
    get_settings.cache_clear()

    with no_httpx2_egress(), pytest.raises(LlmClientUnavailable) as excinfo:
        build_openai_compat_llm_client()

    assert "OPENAI_DEFAULT_MODEL" in str(excinfo.value)


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_refused_request_is_unavailable_without_server_text(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """An unknown model (404) or no forced JSON (400 / 422) fails closed; its text stays out."""
    server_text = "response_format json_schema is not supported: user text"
    _server(monkeypatch, status=status, body={"error": {"message": server_text}})

    with pytest.raises(LlmClientUnavailable) as excinfo:
        await _ask({"type": "json_schema", "schema": _SCHEMA})

    message = str(excinfo.value)
    assert f"HTTP {status}" in message
    assert "OPENAI_BASE_URL" in message
    assert server_text not in message
    assert excinfo.value.__cause__ is None


async def test_server_error_is_raised_not_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5xx raises (after the one retry); it never becomes an empty answer."""
    sent = _server(monkeypatch, status=500, body={"error": {"message": "boom"}})
    monkeypatch.setattr(openai.AsyncOpenAI, "_calculate_retry_timeout", lambda *_a, **_k: 0)

    with pytest.raises(openai.InternalServerError):
        await _ask()

    assert len(sent) == 2


async def test_key_never_reaches_a_log_line_or_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The made-up key is in no log line, no refusal message and no repr."""
    # Some servers repeat the key they got in the error text.
    _server(monkeypatch, status=400, body={"error": {"message": f"bad key {_FAKE_KEY}"}})

    with capture_logs() as logs, pytest.raises(LlmClientUnavailable) as excinfo:
        client = build_openai_compat_llm_client()
        assert isinstance(client, OpenAICompatJsonLlmClient)
        assert _FAKE_KEY not in repr(client)
        await _ask()

    assert logs, "the build should log the backend and model"
    assert _FAKE_KEY not in json.dumps(logs, default=str)
    assert _FAKE_KEY not in str(excinfo.value)
