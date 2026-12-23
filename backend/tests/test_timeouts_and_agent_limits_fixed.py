# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Six timeouts and five limits of MEHO's own agents are fixed in the code.

Older releases read them from install variables. An install can still set
them, also to a value that once stopped the start. Then every value stays
as it is in the code, and the start writes one warning for each variable.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx
from fastapi import HTTPException
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage

from meho_backplane.agent import AgentDefinition, ChildRunResult, limits, make_invoke_agent_tool
from meho_backplane.agent import run as run_module
from meho_backplane.agent import toolset as toolset_module
from meho_backplane.agent.invoke import agent_invoke_depth_var
from meho_backplane.agent.meta_tool import MetaToolSpec
from meho_backplane.agent.run import PydanticAgentRun
from meho_backplane.api.v1 import feed
from meho_backplane.auth import corpus as corpus_module
from meho_backplane.auth import jwt as jwt_module
from meho_backplane.auth import vault as vault_module
from meho_backplane.auth.jwt import clear_jwks_cache, verify_jwt
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.secret import handoff as handoff_module
from meho_backplane.operations.budget_enforcement import EnforcementContext
from meho_backplane.removed_variables import check_removed_variables
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import flow as flow_module

from ._oidc_jwt_helpers import (
    DISCOVERY_URL,
    JWKS_URL,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_TENANT_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_TENANTS = pytest.mark.parametrize("tenant", [_TENANT_A, _TENANT_B], ids=["tenant-a", "tenant-b"])

#: Each old variable, set to a value that would show if MEHO still read it.
_VARIABLES = {
    "KEYCLOAK_JWKS_CACHE_TTL_SECONDS": "1",
    "KEYCLOAK_JWT_LEEWAY_SECONDS": "0",
    "FEED_STREAM_MAX_SECONDS": "1",
    "VAULT_TIMEOUT_SECONDS": "1",
    "CORPUS_TIMEOUT_SECONDS": "1",
    "CORPUS_ANSWER_TIMEOUT_SECONDS": "1",
    "AGENT_APPROVAL_WAIT_TIMEOUT_SECONDS": "1",
    "AGENT_BUDGET_DEGRADE_THRESHOLD": "0.1",
    "AGENT_INVOKE_MAX_DEPTH": "10",
    "AGENT_MAX_OUTPUT_TOKENS": "100",
    "AGENT_SYNC_TIMEOUT_SECONDS": "1",
}


@pytest.fixture(autouse=True)
def _old_variables_still_set(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("CORPUS_ALLOWED_HOSTS", "corpus.test")
    for name, value in _VARIABLES.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    clear_jwks_cache()
    flow_module.clear_discovery_cache()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()
    flow_module.clear_discovery_cache()


def _operator(tenant: uuid.UUID = _TENANT_A, *, token_exp: int | None = None) -> Operator:
    return Operator(
        sub="op-1",
        name="Alice",
        email=None,
        raw_jwt="raw.jwt.token",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
        token_exp=token_exp,
    )


def test_the_values_are_the_old_defaults() -> None:
    assert (jwt_module.JWKS_CACHE_TTL_SECONDS, jwt_module.JWT_LEEWAY_SECONDS) == (300, 30)
    assert feed._STREAM_MAX_SECONDS == 3600
    assert vault_module.VAULT_CALL_TIMEOUT_SECONDS == 10.0
    assert corpus_module.CORPUS_CALL_TIMEOUT_SECONDS == 10.0
    assert corpus_module.CORPUS_ANSWER_CALL_TIMEOUT_SECONDS == 60.0
    assert limits.APPROVAL_WAIT_TIMEOUT_SECONDS == 1800.0
    assert limits.BUDGET_DEGRADE_THRESHOLD == 0.8
    assert limits.INVOKE_MAX_DEPTH == 4
    assert limits.MAX_OUTPUT_TOKENS == 4096
    assert limits.SYNC_TIMEOUT_SECONDS == 30.0


@pytest.mark.parametrize("value", ["", " ", "0", "-1", "not a number", "1e999"])
def test_a_bad_old_value_does_not_stop_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Each variable is named once in a warning, and the settings load."""
    for name in _VARIABLES:
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    get_settings()
    assert [name for name in check_removed_variables() if name in _VARIABLES] == list(_VARIABLES)


# ---------------------------------------------------------------------------
# Login: clock difference and key cache
# ---------------------------------------------------------------------------


@_TENANTS
@pytest.mark.parametrize(
    "claims",
    [{"exp": -20}, {"nbf": 20}],
    ids=["ended 20 s ago", "starts in 20 s"],
)
async def test_a_token_inside_the_clock_difference_is_accepted(
    tenant: uuid.UUID, claims: dict[str, int]
) -> None:
    key = make_rsa_keypair("kid-1")
    times = {name: int(time.time()) + offset for name, offset in claims.items()}
    token = mint_token(key, tenant_id=str(tenant), extra_claims=times)
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        operator = await verify_jwt(f"Bearer {token}", None)
    assert operator.tenant_id == tenant


@_TENANTS
@pytest.mark.parametrize(
    "claims",
    [{"exp": -60}, {"nbf": 60}],
    ids=["ended 60 s ago", "starts in 60 s"],
)
async def test_a_token_outside_the_clock_difference_is_refused(
    monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID, claims: dict[str, int]
) -> None:
    """A large old value gives no more time either."""
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "86400")
    get_settings.cache_clear()
    key = make_rsa_keypair("kid-1")
    times = {name: int(time.time()) + offset for name, offset in claims.items()}
    token = mint_token(key, tenant_id=str(tenant), extra_claims=times)
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        with pytest.raises(HTTPException) as refused:
            await verify_jwt(f"Bearer {token}", None)
    assert refused.value.status_code == 401


@pytest.mark.parametrize(("age", "calls"), [(290.0, 1), (301.0, 2)])
async def test_the_signing_keys_are_kept_for_300_seconds(
    monkeypatch: pytest.MonkeyPatch, age: float, calls: int
) -> None:
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(make_rsa_keypair("kid-1")))
        await jwt_module._fetch_jwks()
        monkeypatch.setattr(jwt_module, "_jwks_fetched_at", time.monotonic() - age)
        await jwt_module._fetch_jwks()
        assert router.get(JWKS_URL).call_count == calls


@pytest.mark.parametrize(("age", "calls"), [(290.0, 1), (301.0, 2)])
async def test_the_console_keeps_the_login_addresses_for_300_seconds(
    monkeypatch: pytest.MonkeyPatch, age: float, calls: int
) -> None:
    document = {
        "issuer": "https://keycloak.test/realms/meho",
        "authorization_endpoint": "https://keycloak.test/auth",
        "token_endpoint": "https://keycloak.test/token",
        "end_session_endpoint": "https://keycloak.test/logout",
    }
    with respx.mock as router:
        route = router.get(DISCOVERY_URL).mock(return_value=httpx.Response(200, json=document))
        await flow_module.resolve_oidc_endpoints()
        monkeypatch.setattr(flow_module, "_discovery_fetched_at", time.monotonic() - age)
        await flow_module.resolve_oidc_endpoints()
        assert route.call_count == calls


# ---------------------------------------------------------------------------
# Feed, Vault and the docs add-on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token_life", "stream_life"),
    [(None, 3600), (7200, 3600), (100, 130)],
    ids=["no end in the token", "long token", "short token plus 30 s"],
)
def test_a_feed_stream_ends_after_one_hour_or_with_its_token(
    token_life: int | None, stream_life: int
) -> None:
    token_exp = None if token_life is None else int(time.time()) + token_life
    left = feed.token_liveness(_operator(token_exp=token_exp)).ends_at - time.monotonic()
    assert left == pytest.approx(stream_life, abs=3)


def test_a_vault_call_may_take_10_seconds() -> None:
    client = vault_module._build_client(get_settings())
    assert client.adapter._kwargs["timeout"] == 10.0


async def test_a_call_to_another_secret_store_may_take_10_seconds() -> None:
    store = handoff_module._RemoteStore(
        label="store", host="store.test", url="https://store.test", verify=True
    )
    async with handoff_module._build_store_client(store) as client:
        assert client.timeout == httpx.Timeout(10.0)


async def test_docs_calls_have_10_seconds_and_an_answer_60(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Timeout] = []

    async def _dial(*args: Any, timeout: httpx.Timeout, **kwargs: Any) -> httpx.Response:
        seen.append(timeout)
        raise corpus_module.CorpusUnavailable("stopped by the test")

    monkeypatch.setattr(corpus_module, "_dial_corpus", _dial)
    monkeypatch.setattr(corpus_module, "_screen_corpus_dial", _nothing)
    base = "https://corpus.test"
    for call in (
        corpus_module.search_corpus(_operator(), "q", corpus_url=f"{base}/search"),
        corpus_module.corpus_status(_operator(), corpus_url=f"{base}/search"),
        corpus_module.ask_corpus(_operator(), "q", answer_url=f"{base}/ask"),
    ):
        with pytest.raises(corpus_module.CorpusUnavailable):
            await call
    assert seen == [httpx.Timeout(10.0), httpx.Timeout(10.0), httpx.Timeout(60.0)]


async def _nothing(*args: Any, **kwargs: Any) -> None:
    return None


# ---------------------------------------------------------------------------
# MEHO's own agents
# ---------------------------------------------------------------------------


@_TENANTS
async def test_a_fifth_level_of_agents_is_refused(tenant: uuid.UUID) -> None:
    started: list[uuid.UUID] = []

    async def _resolver(operator: Operator, name: str) -> AgentDefinition:
        return AgentDefinition(name=name, system_prompt="x", request_limit=3)

    async def _child(*, operator: Operator, **_: Any) -> ChildRunResult:
        started.append(operator.tenant_id)
        return ChildRunResult(output="ok")

    call = cast(Any, make_invoke_agent_tool(resolver=_resolver, child_runner=_child).function)
    ctx = SimpleNamespace(deps=_operator(tenant), usage=RunUsage())

    async def _from_level(level: int) -> Any:
        token = agent_invoke_depth_var.set(level)
        try:
            return await call(ctx, agent_name="child", inputs="go")
        finally:
            agent_invoke_depth_var.reset(token)

    await _from_level(3)
    assert started == [tenant]
    with pytest.raises(ModelRetry, match="maximum invocation depth"):
        await _from_level(4)
    assert started == [tenant]


def test_the_budget_step_comes_at_80_percent() -> None:
    assert EnforcementContext.from_settings(get_settings()).degrade_threshold == 0.8


def _record_waits(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[float]:
    waits: list[float] = []

    async def _resume(*, timeout_seconds: float, **_: Any) -> dict[str, Any]:
        waits.append(timeout_seconds)
        return {"status": "denied"}

    monkeypatch.setattr(module, "resume_or_surface_awaiting_approval", _resume)
    return waits


async def _awaiting(operator: Operator, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"status": "awaiting_approval"}


async def test_an_agent_with_a_tool_list_waits_1800_seconds_for_an_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _record_waits(monkeypatch, toolset_module)

    async def _run_only(*args: Any, run: Any) -> dict[str, Any]:
        result: dict[str, Any] = await run()
        return result

    monkeypatch.setattr(toolset_module, "recorded_meta_tool", _run_only)
    meta = MetaToolSpec(
        name="call_operation",
        handler=_awaiting,
        description="d",
        parameter_schema={"type": "object"},
        required_role=TenantRole.OPERATOR,
    )
    tool = toolset_module._make_meta_tool(meta, allowed_connectors=None)
    await cast(Any, tool.function)(SimpleNamespace(deps=_operator()), connector_id="c", op_id="o")
    assert waits == [1800.0]


async def test_an_agent_with_no_tool_list_waits_1800_seconds_for_an_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _record_waits(monkeypatch, run_module)
    monkeypatch.setattr(run_module, "call_operation", _awaiting)

    def _model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            arguments = {"connector_id": "c", "op_id": "o"}
            return ModelResponse(parts=[ToolCallPart("call_operation_tool", arguments)])
        return ModelResponse(parts=[TextPart("done")])

    runtime = PydanticAgentRun(model_factory=lambda: FunctionModel(_model))
    definition = AgentDefinition(name="a", system_prompt="x", request_limit=3)
    await runtime.result(runtime.start(definition, _operator(), "go"))
    assert waits == [1800.0]
