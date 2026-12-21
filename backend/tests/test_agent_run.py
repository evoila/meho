# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the ``AgentRun`` seam (G11.1-T1 / #808).

These exercise the seam against a deterministic
:class:`~pydantic_ai.models.function.FunctionModel` so no real LLM is hit
(python_best_practices §14 — no network in unit tests). The acceptance
criteria from #808 map onto the tests as:

* ``test_loop_calls_call_operation_tool_against_seeded_op`` — a real
  in-process loop drives the ``call_operation`` tool against a seeded typed
  op and returns its result. Proves the dispatch path end to end.
* ``test_turn_budget_caps_the_loop`` — a model that loops forever is
  stopped by the ``request_limit`` turn budget, surfacing as a failed run.
* ``test_structured_output_is_validated`` — an ``output_type`` model is the
  run's typed output.
* ``test_operator_is_threaded_into_tool_calls`` — the operator handed to
  ``start`` reaches the tool (RBAC/audit see the right principal).

The ``FunctionModel`` callback decides each turn from the message history:
turn 1 emits a ``call_operation`` tool call; once the tool result is in the
history it emits either a final text answer or the structured-output tool
call, depending on whether the agent was configured with an ``output_type``.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import BaseModel
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from meho_backplane.agent import (
    AgentDefinition,
    AgentRunError,
    AgentRunStatus,
    PydanticAgentRun,
    find_runbook_instruction,
)
from meho_backplane.agent.run import _MAX_SCANNED_CHARS
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from meho_backplane.settings import get_settings

pytestmark = pytest.mark.asyncio

_TENANT_A = UUID("11111111-1111-1111-1111-111111111111")


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env vars :class:`Settings` requires for this module.

    ``get_settings`` is :func:`functools.lru_cache`-wrapped, so the cache is
    cleared around each test to pick up the pinned values (and not leak a
    stale ``Settings`` into the next module).
    """
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_state() -> Iterator[None]:
    """Clear the connector registry + dispatcher caches around each test."""
    clear_registry()
    reset_dispatcher_caches()
    yield
    clear_registry()
    reset_dispatcher_caches()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    """A stub embedding service returning a fixed-dimension vector.

    The seeded descriptor needs an embedding column; the value is irrelevant
    to these tests (no semantic search runs), so a deterministic vector
    keeps registration fast and offline. The shape mirrors
    :class:`~meho_backplane.retrieval.embedding.EmbeddingService` —
    ``encode_one`` / ``encode`` / ``dimension``.
    """
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * EMBEDDING_DIMENSION
    service.encode.return_value = [[0.1] * EMBEDDING_DIMENSION]
    service.dimension = EMBEDDING_DIMENSION
    return service


def _make_operator(
    *,
    tenant_id: UUID = _TENANT_A,
    role: TenantRole = TenantRole.OPERATOR,
    sub: str = "op-agent",
) -> Operator:
    return Operator(
        sub=sub,
        name="Agent Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
    )


class _NoOpVaultConnector(Connector):
    """Connector class registered so resolver/dispatch lookups succeed."""

    product = "vault"
    version = "1.x"
    impl_id = "vault"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(  # type: ignore[override]
        self,
        target: Any,
        op_id: str,
        params: dict[str, Any],
    ) -> OperationResult:
        raise NotImplementedError


#: Records the operator sub each handler invocation saw, so a test can assert
#: the seam threaded the right principal all the way to the dispatch handler.
_seen_operator_subs: list[str] = []


async def _echo_handler(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Typed handler that echoes its params and records the operator sub."""
    _seen_operator_subs.append(operator.sub)
    return {"echo": params, "operator_sub": operator.sub}


async def _seed_echo_op(stub_embedding_service: AsyncMock) -> None:
    """Register the ``vault.kv.read`` typed op the agent tool will dispatch."""
    register_connector_v2(product="vault", version="", impl_id="", cls=_NoOpVaultConnector)
    await register_typed_operation(
        product="vault",
        version="1.x",
        impl_id="vault",
        op_id="vault.kv.read",
        handler=_echo_handler,
        summary="Read a secret.",
        description="reads.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        embedding_service=stub_embedding_service,
    )


def _call_op_then(final_part: TextPart | ToolCallPart):
    """Build a FunctionModel callback: call the op once, then emit *final_part*.

    Turn 1 (only a system + user request in history) emits a
    ``call_operation_tool`` tool call. Once the tool's return is in the
    message history, the callback emits *final_part* — either a final text
    answer or the structured-output tool call.
    """

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        has_tool_return = any(
            part.part_kind == "tool-return"
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if not has_tool_return:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "call_operation_tool",
                        {
                            "connector_id": "vault-1.x",
                            "op_id": "vault.kv.read",
                            "params": {"path": "secret/foo"},
                        },
                    )
                ]
            )
        return ModelResponse(parts=[final_part])

    return fn


async def test_loop_calls_call_operation_tool_against_seeded_op(
    stub_embedding_service: AsyncMock,
) -> None:
    """A real loop drives ``call_operation`` against a seeded op and returns."""
    await _seed_echo_op(stub_embedding_service)
    _seen_operator_subs.clear()

    model = FunctionModel(_call_op_then(TextPart("done: secret read")))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="reader",
        system_prompt="You read secrets via MEHO operations.",
        request_limit=5,
    )

    handle = runtime.start(definition, _make_operator(), "read secret/foo")
    result = await runtime.result(handle)

    assert runtime.poll(handle) is AgentRunStatus.SUCCEEDED
    assert result.output == "done: secret read"
    # The loop made >=2 model requests (tool call, then final) and 1 tool call.
    assert result.request_count >= 2
    assert result.tool_call_count == 1


async def test_turn_budget_caps_the_loop(
    stub_embedding_service: AsyncMock,
) -> None:
    """A runaway model is stopped by the ``request_limit`` turn budget.

    The op is seeded so the tool call *succeeds* every turn — the loop is
    stopped by the budget, not by a tool error, which is what the turn-budget
    contract must guarantee.
    """
    await _seed_echo_op(stub_embedding_service)

    def loop_forever(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # Always call a tool that succeeds — never terminate on its own, so
        # only the turn budget can end the loop.
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "call_operation_tool",
                    {
                        "connector_id": "vault-1.x",
                        "op_id": "vault.kv.read",
                        "params": {"path": "secret/foo"},
                    },
                )
            ]
        )

    model = FunctionModel(loop_forever)
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="runaway",
        system_prompt="loop",
        request_limit=3,
    )

    handle = runtime.start(definition, _make_operator(), "go")
    with pytest.raises(AgentRunError, match="turn budget exhausted"):
        await runtime.result(handle)
    assert runtime.poll(handle) is AgentRunStatus.FAILED


class _SecretSummary(BaseModel):
    """Structured-output schema for the validated-output test."""

    path: str
    found: bool


async def test_structured_output_is_validated(
    stub_embedding_service: AsyncMock,
) -> None:
    """An ``output_type`` model is the run's typed, validated output."""
    await _seed_echo_op(stub_embedding_service)

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        has_tool_return = any(
            part.part_kind == "tool-return"
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if not has_tool_return:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "call_operation_tool",
                        {
                            "connector_id": "vault-1.x",
                            "op_id": "vault.kv.read",
                            "params": {"path": "secret/foo"},
                        },
                    )
                ]
            )
        # Emit the framework's final-result tool with the structured payload.
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"path": "secret/foo", "found": True},
                )
            ]
        )

    model = FunctionModel(fn)
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="structured-reader",
        system_prompt="Return a structured summary.",
        request_limit=5,
        output_type=_SecretSummary,
    )

    handle = runtime.start(definition, _make_operator(), "read secret/foo")
    result = await runtime.result(handle)

    assert isinstance(result.output, _SecretSummary)
    assert result.output.path == "secret/foo"
    assert result.output.found is True


async def test_operator_is_threaded_into_tool_calls(
    stub_embedding_service: AsyncMock,
) -> None:
    """The operator handed to ``start`` reaches the dispatched handler."""
    await _seed_echo_op(stub_embedding_service)
    _seen_operator_subs.clear()

    model = FunctionModel(_call_op_then(TextPart("ok")))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(name="reader", system_prompt="read", request_limit=5)

    operator = _make_operator(sub="op-distinct-principal")
    handle = runtime.start(definition, operator, "read secret/foo")
    await runtime.result(handle)

    assert _seen_operator_subs == ["op-distinct-principal"]


async def test_stream_yields_final_output(
    stub_embedding_service: AsyncMock,
) -> None:
    """``stream`` yields the loop's final answer (T1 single-chunk contract)."""
    await _seed_echo_op(stub_embedding_service)

    model = FunctionModel(_call_op_then(TextPart("streamed answer")))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(name="reader", system_prompt="read", request_limit=5)

    handle = runtime.start(definition, _make_operator(), "read secret/foo")
    chunks: list[str] = []
    stream: AsyncIterator[str] = runtime.stream(handle)
    async for chunk in stream:
        chunks.append(chunk)

    assert chunks == ["streamed answer"]


async def test_default_model_factory_fail_closed_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default model factory fails closed when no API key is configured."""
    from meho_backplane.agent.run import default_model_factory
    from meho_backplane.settings import get_settings

    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(AgentRunError, match="no ANTHROPIC_API_KEY"):
            default_model_factory()
    finally:
        get_settings.cache_clear()


async def test_default_model_factory_strips_provider_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shipped default spec-form id reaches AnthropicModel as the bare id.

    ``agent_default_model`` defaults to the pydantic-ai spec form
    ``anthropic:claude-sonnet-5-5``; passed raw, the ``anthropic:`` prefix
    reaches the Messages API verbatim and 404s. The factory must strip it
    (from a consumer report).
    """
    from pydantic_ai.models.anthropic import AnthropicModel

    from meho_backplane.agent.run import default_model_factory
    from meho_backplane.settings import get_settings

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-prefix-test")
    monkeypatch.delenv("AGENT_DEFAULT_MODEL", raising=False)
    get_settings.cache_clear()
    try:
        model = default_model_factory()
        assert isinstance(model, AnthropicModel)
        assert model.model_name == "claude-sonnet-5-5"
    finally:
        get_settings.cache_clear()


async def test_default_model_factory_accepts_bare_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy-supplied bare model id passes through unchanged."""
    from pydantic_ai.models.anthropic import AnthropicModel

    from meho_backplane.agent.run import default_model_factory
    from meho_backplane.settings import get_settings

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-prefix-test")
    monkeypatch.setenv("AGENT_DEFAULT_MODEL", "claude-sonnet-4-6")
    get_settings.cache_clear()
    try:
        model = default_model_factory()
        assert isinstance(model, AnthropicModel)
        assert model.model_name == "claude-sonnet-4-6"
    finally:
        get_settings.cache_clear()


async def test_default_model_factory_pins_old_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each agent request asks for at most 4096 output tokens, not streamed.

    Since pydantic-ai 2.52, an unset ``max_tokens`` becomes the model's
    maximum (128,000 for claude-sonnet-5-5) and the request is streamed.
    The ``AGENT_MAX_OUTPUT_TOKENS`` default of 4096 keeps the request as before.
    """
    from meho_backplane.agent.run import default_model_factory
    from meho_backplane.settings import get_settings

    from ._anthropic_request_capture import capture_first_request, point_anthropic_sdk_at_nowhere

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-max-tokens-test")
    monkeypatch.delenv("AGENT_DEFAULT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_MAX_OUTPUT_TOKENS", raising=False)
    point_anthropic_sdk_at_nowhere(monkeypatch)
    get_settings.cache_clear()
    try:
        model = default_model_factory()
        body = await capture_first_request(model, monkeypatch)
    finally:
        get_settings.cache_clear()

    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 4096
    assert body.get("stream") is not True


async def test_default_model_factory_sends_configured_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed ``AGENT_MAX_OUTPUT_TOKENS`` reaches the real request."""
    from meho_backplane.agent.run import default_model_factory
    from meho_backplane.settings import get_settings

    from ._anthropic_request_capture import capture_first_request, point_anthropic_sdk_at_nowhere

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-max-tokens-test")
    monkeypatch.delenv("AGENT_DEFAULT_MODEL", raising=False)
    monkeypatch.setenv("AGENT_MAX_OUTPUT_TOKENS", "8192")
    point_anthropic_sdk_at_nowhere(monkeypatch)
    get_settings.cache_clear()
    try:
        model = default_model_factory()
        body = await capture_first_request(model, monkeypatch)
    finally:
        get_settings.cache_clear()

    assert body["max_tokens"] == 8192
    assert body.get("stream") is not True


async def test_toolset_definition_drives_resolved_call_operation(
    stub_embedding_service: AsyncMock,
) -> None:
    """A definition with a toolset spec runs the resolved ``call_operation`` end to end.

    Proves T3 (#810) integrates into the live seam: the loop registers the
    toolset-resolved tools (here just ``call_operation``) and dispatches a
    seeded op under the run's operator — the same dispatch path REST + MCP
    use (#810 ACs 1 + 2).
    """
    await _seed_echo_op(stub_embedding_service)
    _seen_operator_subs.clear()

    # The resolved meta-tool is named ``call_operation`` (matching the MCP
    # surface), not the T1 hand-wired ``call_operation_tool``; call it once
    # then finish.
    def call_op_then_done(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        has_tool_return = any(
            part.part_kind == "tool-return"
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if not has_tool_return:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "call_operation",
                        {
                            "connector_id": "vault-1.x",
                            "op_id": "vault.kv.read",
                            "params": {"path": "secret/foo"},
                        },
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("done via toolset")])

    model = FunctionModel(call_op_then_done)
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="scoped-reader",
        system_prompt="read via the scoped toolset",
        request_limit=5,
        toolset={"meta_tools": ["call_operation"], "connectors": ["vault-1.x"]},
    )

    operator = _make_operator(sub="op-toolset-principal")
    handle = runtime.start(definition, operator, "read secret/foo")
    result = await runtime.result(handle)

    assert runtime.poll(handle) is AgentRunStatus.SUCCEEDED
    assert result.output == "done via toolset"
    assert result.tool_call_count == 1
    # The operator threaded through the resolved tool to the dispatch handler.
    assert _seen_operator_subs == ["op-toolset-principal"]


async def test_toolset_omitting_call_operation_makes_it_absent_from_surface(
    stub_embedding_service: AsyncMock,
) -> None:
    """A meta-tool omitted from the toolset spec is not on the model's surface.

    The intersection means the model literally cannot see / call a tool the
    spec excluded. The ``FunctionModel`` callback inspects ``info.function_tools``
    to assert ``call_operation`` is absent when the spec lists only
    ``list_operation_groups`` (#810 AC 1: disallowed ops are absent).
    """
    await _seed_echo_op(stub_embedding_service)
    captured: dict[str, list[str]] = {}

    def inspect_surface(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        captured["tool_names"] = sorted(td.name for td in info.function_tools)
        return ModelResponse(parts=[TextPart("inspected")])

    model = FunctionModel(inspect_surface)
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="discovery-only",
        system_prompt="discover only",
        request_limit=3,
        toolset={"meta_tools": ["list_operation_groups"]},
    )

    handle = runtime.start(definition, _make_operator(), "what groups exist?")
    await runtime.result(handle)

    assert captured["tool_names"] == ["list_operation_groups"]
    assert "call_operation" not in captured["tool_names"]


async def test_read_only_identity_gets_no_tools_in_loop(
    stub_embedding_service: AsyncMock,
) -> None:
    """A read_only identity ranks below every OPERATOR-floor tool -> empty surface.

    The seam-level mirror of the unit intersection test: even with
    OPERATOR-floor meta-tools listed in the spec, a ``read_only`` operator's
    loop registers no tools (#810 AC: an op outside the identity's perms is
    not callable). ``call_operation`` carries MCP's ``READ_ONLY`` floor and
    relies on the policy gate at dispatch time.
    """
    await _seed_echo_op(stub_embedding_service)
    captured: dict[str, list[str]] = {}

    def inspect_surface(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        captured["tool_names"] = sorted(td.name for td in info.function_tools)
        return ModelResponse(parts=[TextPart("no tools for me")])

    model = FunctionModel(inspect_surface)
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="read-only-agent",
        system_prompt="read only",
        request_limit=3,
        toolset={"meta_tools": ["list_operation_groups", "search_operations"]},
    )

    read_only = _make_operator(role=TenantRole.READ_ONLY, sub="op-ro")
    handle = runtime.start(definition, read_only, "do something")
    await runtime.result(handle)

    assert captured["tool_names"] == []


# ---------------------------------------------------------------------------
# Runbook-instruction detection (#2077)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The observed repro shape: verb + runbook + slug.
        ("use runbook vcenter-9.0-snapshot-revert", "vcenter-9.0-snapshot-revert"),
        ("Use the runbook `disk-cleanup`", "disk-cleanup"),
        ("execute runbook: pf-restart", "pf-restart"),
        ("Start runbook template pf-restart", "pf-restart"),
        ("INVOKE THE RUNBOOK MEHO-EVICT", "meho-evict"),
        # Reversed English order: verb + slug + runbook.
        ("run the disk-cleanup runbook", "disk-cleanup"),
        # Instructed but unnamed -> still unexecutable; empty slug sentinel.
        ("Please follow the runbook, then report.", ""),
        ("use a runbook to remediate", ""),
        # Mentions without an execution instruction must NOT trip the guard.
        ("answer questions about runbook authoring", None),
        ("use the runbooks page to review history", None),
        ("you summarize incident reports", None),
        ("run the tests and report", None),
        ("the runbook was used yesterday", None),
        # Prohibitions: a negated instruct verb forbids execution — refusing
        # here would claim the agent "was instructed to execute a runbook",
        # the opposite of the prompt (iter-1 review, B1).
        ("never run a runbook yourself; escalate to an operator", None),
        ("do not execute runbook steps without approval", None),
        ("don't execute the runbook without operator approval", None),
        # Runbook-headed noun compounds: talking ABOUT runbook artifacts,
        # not instructing execution (iter-1 review, B1).
        ("You help operators use runbook templates effectively", None),
        ("explain how to use runbook syntax", None),
        ("help users run the runbook linter", None),
        # Third-person prose: someone ELSE acts, not this agent (iter-1
        # review, B1).
        ("we run a runbook review process every week", None),
        ("operators use the runbook to remediate", None),
        # A rejected earlier mention must not mask a real later instruction
        # (finditer scan, iter-1 review, B1).
        (
            "help users run the runbook linter, then use runbook disk-cleanup-1",
            "disk-cleanup-1",
        ),
    ],
)
async def test_find_runbook_instruction_detects_instruct_shapes(
    text: str,
    expected: str | None,
) -> None:
    """Instruct-shaped runbook references are found; mere mentions are not."""
    assert find_runbook_instruction(text) == expected


async def test_find_runbook_instruction_scans_every_text() -> None:
    """The reference may live in the system prompt OR the run inputs."""
    assert (
        find_runbook_instruction("you are helpful", "please execute runbook disk-cleanup")
        == "disk-cleanup"
    )
    assert find_runbook_instruction("you are helpful", "list open incidents") is None


def _long_prompt(head: str, unit: str = "a") -> str:
    """*head* repeated (or kept) up to 100,000 characters, padded with *unit*."""
    return (head + unit * 100_000)[:100_000]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # One very long word, then a named hit near the end of the part
        # the check reads.
        (
            _long_prompt("a" * (_MAX_SCANNED_CHARS - 100) + "1 use runbook x-1 ", unit="b "),
            "x-1",
        ),
        # Thousands of hits in one clause, each with "we" before its verb.
        (_long_prompt("", unit="we use runbook,"), None),
        # Thousands of hits in one clause after a single "never".
        (_long_prompt("never ", unit="use runbook,"), None),
    ],
    ids=["long-word-then-hit", "many-hits-after-we", "many-hits-after-never"],
)
async def test_find_runbook_instruction_is_fast_on_a_long_prompt(
    text: str,
    expected: str | None,
) -> None:
    """A 100,000-character prompt of the slowest shapes is checked in under 50 ms.

    The check runs at the start of every agent run, so it must stay fast
    for any prompt: its time grows in line with the length it reads, and it
    reads at most ``_MAX_SCANNED_CHARS`` characters of each text. Each shape
    fills the part the check reads. The best of three runs counts, so one
    slow moment on a busy CI machine does not fail the test.
    """
    assert len(text) == 100_000
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        found = find_runbook_instruction(text)
        best = min(best, time.perf_counter() - started)
        assert found == expected
    assert best < 0.05, f"the check took {best * 1000:.1f} ms"


async def test_find_runbook_instruction_reads_only_the_start_of_each_text() -> None:
    """Only the first ``_MAX_SCANNED_CHARS`` characters of each text are checked."""
    filler = "x " * (_MAX_SCANNED_CHARS // 2)
    instruction = "use runbook disk-cleanup-1"
    assert find_runbook_instruction(instruction + " " + filler) == "disk-cleanup-1"
    assert find_runbook_instruction(filler + instruction) is None
    # The cap applies to each text on its own: a long system prompt does
    # not hide an instruction in the run input.
    assert find_runbook_instruction(filler, instruction) == "disk-cleanup-1"


@pytest.mark.parametrize(
    ("phrase", "kept"),
    [
        # The cut falls just before the "s" of "runbooks".
        ("use the runbooks page to review history", "use the runbook"),
        # The cut falls just before "templates", the word that makes it prose.
        ("explain how to use runbook templates", "explain how to use runbook "),
        # The cut falls inside the word after "runbook": "to" is not "tomorrow".
        ("you can use a runbook tomorrow", "you can use a runbook to"),
    ],
    ids=["cut-inside-runbooks", "cut-before-templates", "cut-inside-next-word"],
)
async def test_find_runbook_instruction_ignores_a_hit_that_the_cut_reaches(
    phrase: str,
    kept: str,
) -> None:
    """Cutting a long text never turns prose into a runbook instruction.

    The words after the cut can change what a hit means, so a hit that
    the cut reaches is not used. Here the cut keeps only *kept* of *phrase*.
    """
    text = "x" * (_MAX_SCANNED_CHARS - len(kept) - 1) + " " + phrase
    assert text[:_MAX_SCANNED_CHARS].endswith(" " + kept)
    assert find_runbook_instruction(phrase) is None
    assert find_runbook_instruction(text) is None


# ---------------------------------------------------------------------------
# #4232 — a wrong connector_id goes back to the model; the run goes on
# ---------------------------------------------------------------------------


def _scripted(calls: list[ToolCallPart], seen: list[Any]):
    """Build a FunctionModel callback that sends *calls* one per turn, then answers.

    Every tool-return part the model receives is appended to *seen*, so the
    test can check what the model was told after each call.
    """

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if part.part_kind == "tool-return"
        ]
        seen[:] = returns
        if len(returns) < len(calls):
            return ModelResponse(parts=[calls[len(returns)]])
        return ModelResponse(parts=[TextPart("recovered")])

    return fn


@pytest.mark.parametrize(
    ("toolset", "tool_name"),
    [
        (None, "list_operation_groups_tool"),
        ({"meta_tools": ["list_operation_groups"]}, "list_operation_groups"),
    ],
    ids=["legacy-surface", "configured-surface"],
)
async def test_unknown_connector_id_reaches_model_and_run_recovers(
    stub_embedding_service: AsyncMock,
    toolset: dict[str, Any] | None,
    tool_name: str,
) -> None:
    """A guessed connector id fails as a tool result; the right id then succeeds."""
    await _seed_echo_op(stub_embedding_service)
    seen: list[Any] = []
    calls = [
        ToolCallPart(tool_name, {"connector_id": "linux-1.x"}),
        ToolCallPart(tool_name, {"connector_id": "vault-1.x"}),
    ]
    model = FunctionModel(_scripted(calls, seen))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="guesser", system_prompt="discover", request_limit=5, toolset=toolset
    )

    handle = runtime.start(definition, _make_operator(), "list groups")
    result = await runtime.result(handle)

    assert runtime.poll(handle) is AgentRunStatus.SUCCEEDED
    assert result.output == "recovered"
    wrong, right = seen
    assert wrong.outcome == "failed"
    assert "unknown connector_id 'linux-1.x'" in wrong.content
    assert right.outcome == "success"
    assert right.content["connector_id"] == "vault-1.x"


async def test_unknown_connector_id_on_search_and_call_reaches_model(
    stub_embedding_service: AsyncMock,
) -> None:
    """``search_operations`` and ``call_operation`` also answer the model, not end the run."""
    await _seed_echo_op(stub_embedding_service)
    seen: list[Any] = []
    calls = [
        ToolCallPart("search_operations", {"connector_id": "linux-1.x", "query": "read"}),
        ToolCallPart(
            "call_operation",
            {"connector_id": "linux-1.x", "op_id": "vault.kv.read", "params": {}},
        ),
        ToolCallPart(
            "call_operation",
            {"connector_id": "vault-1.x", "op_id": "vault.kv.read", "params": {}},
        ),
    ]
    model = FunctionModel(_scripted(calls, seen))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(
        name="guesser",
        system_prompt="discover",
        request_limit=6,
        toolset={"meta_tools": ["search_operations", "call_operation"]},
    )

    handle = runtime.start(definition, _make_operator(), "read a secret")
    result = await runtime.result(handle)

    assert runtime.poll(handle) is AgentRunStatus.SUCCEEDED
    assert result.output == "recovered"
    search_wrong, call_wrong, call_right = seen
    assert search_wrong.outcome == "failed"
    assert "unknown connector_id 'linux-1.x'" in search_wrong.content
    # call_operation reports a bad connector inside its own result envelope.
    assert call_wrong.content["status"] == "error"
    assert call_right.content["status"] == "ok"


async def test_wrong_connector_ids_do_not_use_the_tool_retry_budget(
    stub_embedding_service: AsyncMock,
) -> None:
    """Several wrong ids in a row still leave the run alive; only the turn budget bounds it."""
    await _seed_echo_op(stub_embedding_service)
    seen: list[Any] = []
    calls = [
        ToolCallPart("list_operation_groups_tool", {"connector_id": f"guess{i}-1.x"})
        for i in range(3)
    ]
    model = FunctionModel(_scripted(calls, seen))
    runtime = PydanticAgentRun(model_factory=lambda: model)
    definition = AgentDefinition(name="guesser", system_prompt="discover", request_limit=5)

    handle = runtime.start(definition, _make_operator(), "list groups")
    result = await runtime.result(handle)

    assert result.output == "recovered"
    assert [part.outcome for part in seen] == ["failed", "failed", "failed"]


async def test_start_uses_the_caller_run_id_in_handle_and_errors() -> None:
    """A run started with the caller's id names that id when it fails."""

    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("model broke")

    runtime = PydanticAgentRun(model_factory=lambda: FunctionModel(fail))
    definition = AgentDefinition(name="reader", system_prompt="read", request_limit=2)
    caller_run_id = UUID("22222222-2222-2222-2222-222222222222")

    handle = runtime.start(definition, _make_operator(), "go", run_id=caller_run_id)

    assert handle.run_id == caller_run_id
    with pytest.raises(AgentRunError, match=str(caller_run_id)):
        await runtime.result(handle)
