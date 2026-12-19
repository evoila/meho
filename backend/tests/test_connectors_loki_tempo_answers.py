# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Loki and Tempo refuse broken answers, flag cut lists and keep error text out.

* A typed read whose answer has the wrong shape raises; it never reads as
  "no logs" or "no traces". The error never repeats the answer.
* A Loki log query and a Tempo search always send a ``limit`` and answer
  ``complete: false`` when the list reaches it (or, for Tempo, when not all
  search jobs finished).
* A name that would change the request path (``..``, ``a/b``) sends nothing.
* A failed probe's ``reason`` holds only the error class and failure kind.
* 403 and 500 answers end the call with an error that does not echo the body.
* A same-named target in a second tenant uses that tenant's host and token.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.url_safety import UnsafePathSegmentError
from meho_backplane.connectors.loki import LokiConnector, LokiReadOnlyError
from meho_backplane.connectors.loki.answer import (
    LokiAnswerError,
    checked_labels,
    checked_query,
    checked_series,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.tempo import TempoConnector
from meho_backplane.connectors.tempo.answer import (
    TempoAnswerError,
    checked_member_list,
    checked_search,
    checked_trace,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import reset_handler_cache
from meho_backplane.settings import get_settings

#: A made-up secret put into answers and errors. It must show up nowhere.
_SECRET = "made-up-secret-7f3c9a1e-never-shown"

#: A made-up token in a secret shape. The shared error text shows the
#: vendor's message on a 403, after it hides secret shapes like this one.
_BEARER_SECRET = "eyJmadeUp" + "$token!123" + "abcdef"

_TENANT_A = UUID("00000000-0000-0000-0000-0000000000a1")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000000b2")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env vars Settings reads (Vault client + dispatcher)."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    """Register both connectors fresh around every test."""
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(product="loki", version="3.x", impl_id="loki-api", cls=LokiConnector)
    register_connector_v2(product="tempo", version="2.x", impl_id="tempo-api", cls=TempoConnector)
    yield
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()


@pytest.fixture
def _stub_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registration without the ONNX model."""
    monkeypatch.setattr(
        "meho_backplane.operations.typed_register.encode_endpoint_text",
        AsyncMock(return_value=[0.1] * 384),
    )


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """AsyncSession against the per-worker SQLite engine."""
    async with get_sessionmaker()() as s:
        yield s


class _Target:
    """A Loki or Tempo target with the fields the connector and resolver read."""

    def __init__(
        self,
        product: str,
        *,
        host: str,
        port: int,
        tenant_id: UUID = _TENANT_A,
        secret_ref: str | None = None,
    ) -> None:
        self.product = product
        version = "3.x" if product == "loki" else "2.x"
        self.fingerprint = type("_FP", (), {"version": version})()
        self.preferred_impl_id: str | None = None
        self.id = uuid.uuid4()
        self.tenant_id = tenant_id
        self.name = f"{product}-logs"
        self.host = host
        self.port = port
        self.secret_ref = secret_ref
        self.auth_model = None
        self.verify_tls = True
        self.tls_ca_pin = None
        self.tls_server_name = None
        self.extras: dict[str, Any] = {}


_LOKI_HOST = "loki-answers.test.invalid"
_LOKI_URL = f"http://{_LOKI_HOST}:3100"
_TEMPO_HOST = "tempo-answers.test.invalid"
_TEMPO_URL = f"http://{_TEMPO_HOST}:3200"


def _loki(**kwargs: Any) -> _Target:
    return _Target("loki", host=_LOKI_HOST, port=3100, **kwargs)


def _tempo(**kwargs: Any) -> _Target:
    return _Target("tempo", host=_TEMPO_HOST, port=3200, **kwargs)


def _operator(tenant_id: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=f"op-{tenant_id}",
        name="Answers Operator",
        email=None,
        raw_jwt="op.answers.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


def _streams(lines: int) -> dict[str, Any]:
    """A Loki log answer with *lines* lines in one stream."""
    values = [[str(1720000000000000000 + i), f"line {i}"] for i in range(lines)]
    return {
        "status": "success",
        "data": {"resultType": "streams", "result": [{"stream": {"app": "api"}, "values": values}]},
    }


# ---------------------------------------------------------------------------
# Loki answer checks
# ---------------------------------------------------------------------------

_BAD_LOKI_QUERY_ANSWERS = [
    pytest.param(None, id="null"),
    pytest.param([], id="list"),
    pytest.param("ok", id="text"),
    pytest.param({}, id="empty-object"),
    pytest.param({"status": "error", "error": _SECRET}, id="status-error"),
    pytest.param({"message": _SECRET}, id="other-service"),
    pytest.param({"status": "success"}, id="no-data"),
    pytest.param({"status": "success", "data": []}, id="data-list"),
    pytest.param({"status": "success", "data": {"result": []}}, id="no-result-type"),
    pytest.param(
        {"status": "success", "data": {"resultType": ["streams"], "result": []}},
        id="result-type-list",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "streams", "result": None}},
        id="result-null",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "streams", "result": [_SECRET]}},
        id="stream-not-object",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "streams", "result": [{"stream": {}}]}},
        id="stream-without-values",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "streams", "result": [{"values": "x"}]}},
        id="values-text",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "scalar", "result": [1]}},
        id="scalar-one-item",
    ),
    pytest.param(
        {"status": "success", "data": {"resultType": "histogram", "result": []}},
        id="unknown-result-type",
    ),
]


@pytest.mark.parametrize("payload", _BAD_LOKI_QUERY_ANSWERS)
def test_loki_query_answer_in_wrong_shape_raises(payload: Any) -> None:
    """A query answer in the wrong shape raises, and the error does not repeat it."""
    with pytest.raises(LokiAnswerError) as caught:
        checked_query(payload, "query_range", 100)
    assert _SECRET not in str(caught.value)


@pytest.mark.parametrize(
    ("lines", "complete"), [(0, True), (1, True), (99, True), (100, False), (150, False)]
)
def test_loki_log_query_is_complete_only_below_the_limit(lines: int, complete: bool) -> None:
    """A log answer that reaches the limit may be cut, so it is not complete."""
    assert checked_query(_streams(lines), "query_range", 100)["complete"] is complete


def test_loki_lines_of_all_streams_count_toward_the_limit() -> None:
    """Two streams of 60 lines each reach a limit of 100."""
    one = _streams(60)["data"]["result"][0]
    payload = {"status": "success", "data": {"resultType": "streams", "result": [one, one]}}
    assert checked_query(payload, "query_range", 100)["complete"] is False


@pytest.mark.parametrize(
    "data",
    [
        {"resultType": "vector", "result": []},
        {"resultType": "matrix", "result": [{"metric": {}, "values": [[1, "2"]]}]},
        {"resultType": "scalar", "result": [1720000000, "3"]},
    ],
)
def test_loki_metric_answer_is_complete(data: dict[str, Any]) -> None:
    """A metric answer is not cut by the line limit, so it is complete."""
    payload = {"status": "success", "data": data}
    assert checked_query(payload, "query", 1) == {**payload, "complete": True}


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "success", "data": ["app", "namespace"]},
        {"status": "success", "data": []},
        {"status": "success", "data": None},
        # Loki leaves 'data' out when there are no labels.
        {"status": "success"},
    ],
)
def test_loki_labels_good_answers_pass(payload: dict[str, Any]) -> None:
    assert checked_labels(payload, "labels") is payload


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "error", "data": ["app"]},
        {"status": "success", "data": "app"},
        {"status": "success", "data": [1, 2]},
        {"status": "success", "data": {"app": _SECRET}},
        [_SECRET],
    ],
)
def test_loki_labels_wrong_shape_raises(payload: Any) -> None:
    with pytest.raises(LokiAnswerError) as caught:
        checked_labels(payload, "labels")
    assert _SECRET not in str(caught.value)


def test_loki_series_checks_label_sets() -> None:
    good = {"status": "success", "data": [{"app": "api"}]}
    assert checked_series(good, "series") is good
    assert checked_series({"status": "success"}, "series") == {"status": "success"}
    with pytest.raises(LokiAnswerError):
        checked_series({"status": "success", "data": ["app"]}, "series")


# ---------------------------------------------------------------------------
# Tempo answer checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param({}, id="empty-object"),
        pytest.param({"message": _SECRET}, id="other-service"),
        pytest.param({"traces": []}, id="no-metrics"),
        pytest.param({"traces": "x", "metrics": {}}, id="traces-text"),
        pytest.param({"traces": [_SECRET], "metrics": {}}, id="trace-not-object"),
        pytest.param({"traces": [], "metrics": [_SECRET]}, id="metrics-list"),
    ],
)
def test_tempo_search_answer_in_wrong_shape_raises(payload: Any) -> None:
    with pytest.raises(TempoAnswerError) as caught:
        checked_search(payload, 20)
    assert _SECRET not in str(caught.value)


@pytest.mark.parametrize(
    ("traces", "metrics", "complete"),
    [
        # Tempo leaves an empty list out of the answer.
        (None, {"inspectedTraces": 0}, True),
        (3, {"completedJobs": 4, "totalJobs": 4}, True),
        (20, {"completedJobs": 4, "totalJobs": 4}, False),
        (3, {"completedJobs": 2, "totalJobs": 4}, False),
        # A zero count is left out of the answer too.
        (0, {"totalJobs": 4}, False),
        (3, {"completedJobs": "4", "totalJobs": 4}, False),
        (3, {"completedJobs": True, "totalJobs": True}, False),
        # A negative count is not a real count.
        (3, {"completedJobs": -1, "totalJobs": -1}, False),
        (3, {"completedJobs": 0, "totalJobs": -4}, False),
    ],
)
def test_tempo_search_complete_flag(
    traces: int | None, metrics: dict[str, Any], complete: bool
) -> None:
    payload: dict[str, Any] = {"metrics": metrics}
    if traces is not None:
        payload["traces"] = [{"traceID": f"{i:x}"} for i in range(traces)]
    assert checked_search(payload, 20)["complete"] is complete


def test_tempo_trace_answer_checks() -> None:
    assert checked_trace({"batches": []}) == {"batches": []}
    assert checked_trace({"resourceSpans": [{}]}) == {"resourceSpans": [{}]}
    for payload in ({}, {"batches": "x"}, {"batches": [_SECRET]}, [], {"message": _SECRET}):
        with pytest.raises(TempoAnswerError) as caught:
            checked_trace(payload)
        assert _SECRET not in str(caught.value)


@pytest.mark.parametrize(
    ("member", "good", "bad"),
    [
        ("scopes", [{"name": "resource", "tags": ["service.name"]}], ["service.name"]),
        ("tagValues", [{"type": "string", "value": "api"}], "api"),
        ("series", [{"labels": [], "samples": []}], {"a": 1}),
    ],
)
def test_tempo_member_list_checks(member: str, good: list[Any], bad: Any) -> None:
    assert checked_member_list({member: good}, "read", member, dict) == {member: good}
    # Tempo leaves an empty list out but still sends its metrics object.
    assert checked_member_list({"metrics": {}}, "read", member, dict) == {"metrics": {}}
    assert checked_member_list({member: None, "metrics": {}}, "read", member, dict)
    for payload in (
        {member: bad},
        {member: bad, "metrics": {}},
        [member],
        {},
        {"message": _SECRET},
        {member: None},
        {"metrics": [_SECRET]},
        {member: good, "metrics": _SECRET},
    ):
        with pytest.raises(TempoAnswerError) as caught:
            checked_member_list(payload, "read", member, dict)
        assert _SECRET not in str(caught.value)


# ---------------------------------------------------------------------------
# Handlers: limit sent, flag set, broken answer refused, path names checked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loki_query_range_sends_default_limit_and_flags_a_full_page() -> None:
    """No caller limit: Loki's default 100 is sent, and 100 lines read as not complete."""
    connector = LokiConnector()
    try:
        async with respx.mock(base_url=_LOKI_URL) as mock:
            route = mock.get("/loki/api/v1/query_range").respond(200, json=_streams(100))
            answer = await connector.query_range(_operator(), _loki(), {"query": '{app="api"}'})
    finally:
        await connector.aclose()
    assert route.calls[0].request.url.params["limit"] == "100"
    assert answer["complete"] is False


@pytest.mark.asyncio
async def test_loki_query_sends_the_caller_limit() -> None:
    connector = LokiConnector()
    try:
        async with respx.mock(base_url=_LOKI_URL) as mock:
            route = mock.get("/loki/api/v1/query").respond(200, json=_streams(4))
            answer = await connector.query(_operator(), _loki(), {"query": "{a=1}", "limit": 5})
    finally:
        await connector.aclose()
    assert route.calls[0].request.url.params["limit"] == "5"
    assert answer["complete"] is True


@pytest.mark.asyncio
async def test_tempo_search_sends_default_limit_and_flags_a_full_page() -> None:
    connector = TempoConnector()
    traces = [{"traceID": f"{i:x}"} for i in range(20)]
    try:
        async with respx.mock(base_url=_TEMPO_URL) as mock:
            route = mock.get("/api/search").respond(
                200, json={"traces": traces, "metrics": {"completedJobs": 1, "totalJobs": 1}}
            )
            answer = await connector.search(_operator(), _tempo(), {"q": "{ }"})
    finally:
        await connector.aclose()
    assert route.calls[0].request.url.params["limit"] == "20"
    assert answer["complete"] is False


@pytest.mark.parametrize(
    ("handler", "path", "payload"),
    [
        ("query_range", "/loki/api/v1/query_range", {"status": "error", "error": _SECRET}),
        ("labels", "/loki/api/v1/labels", {"status": "success", "data": {"x": _SECRET}}),
        ("series", "/loki/api/v1/series", {"message": _SECRET}),
    ],
)
@pytest.mark.asyncio
async def test_loki_handler_refuses_broken_answer(
    handler: str, path: str, payload: dict[str, Any]
) -> None:
    connector = LokiConnector()
    params = {"query": "{a=1}", "match": ["{a=1}"]}
    if handler == "labels":
        params = {}
    try:
        async with respx.mock(base_url=_LOKI_URL) as mock:
            mock.get(path).respond(200, json=payload)
            with pytest.raises(LokiAnswerError) as caught:
                await getattr(connector, handler)(_operator(), _loki(), params)
    finally:
        await connector.aclose()
    assert _SECRET not in str(caught.value)


@pytest.mark.parametrize(
    ("handler", "path", "params"),
    [
        ("search", "/api/search", {"q": "{ }"}),
        ("trace", "/api/traces/abc123", {"trace_id": "abc123"}),
    ],
)
@pytest.mark.asyncio
async def test_tempo_handler_refuses_an_empty_object(
    handler: str, path: str, params: dict[str, Any]
) -> None:
    """``{}`` is not a search answer and not a trace: it must not read as "none"."""
    connector = TempoConnector()
    try:
        async with respx.mock(base_url=_TEMPO_URL) as mock:
            mock.get(path).respond(200, json={})
            with pytest.raises(TempoAnswerError):
                await getattr(connector, handler)(_operator(), _tempo(), params)
    finally:
        await connector.aclose()


#: Path values that could change the path. Each is refused before a request.
_UNSAFE_PATH_VALUES = [
    pytest.param("..", id="dot-dot"),
    pytest.param(".", id="dot"),
    pytest.param("a/b", id="slash"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("a%2fb", id="encoded-slash"),
    pytest.param("%2e%2e", id="encoded-dot-dot"),
    pytest.param("a?x=1", id="query"),
    pytest.param("a#x", id="fragment"),
    pytest.param("a\nb", id="newline"),
    pytest.param("a\x00b", id="nul"),
    pytest.param("", id="empty"),
    pytest.param(7, id="not-text"),
    pytest.param(None, id="null"),
]


@pytest.mark.parametrize("name", _UNSAFE_PATH_VALUES)
@pytest.mark.asyncio
async def test_loki_label_name_that_changes_the_path_sends_nothing(name: Any) -> None:
    connector = LokiConnector()
    try:
        async with respx.mock(base_url=_LOKI_URL, assert_all_called=False) as mock:
            catch_all = mock.route().respond(200, json={"status": "success", "data": []})
            with pytest.raises(UnsafePathSegmentError):
                await connector.label_values(_operator(), _loki(), {"name": name})
    finally:
        await connector.aclose()
    assert not catch_all.called


@pytest.mark.parametrize("name", ["push", "delete"])
@pytest.mark.asyncio
async def test_loki_label_name_of_a_write_path_sends_nothing(name: str) -> None:
    connector = LokiConnector()
    try:
        async with respx.mock(base_url=_LOKI_URL, assert_all_called=False) as mock:
            catch_all = mock.route().respond(200, json={"status": "success", "data": []})
            with pytest.raises(LokiReadOnlyError):
                await connector.label_values(_operator(), _loki(), {"name": name})
    finally:
        await connector.aclose()
    assert not catch_all.called


@pytest.mark.parametrize("value", _UNSAFE_PATH_VALUES)
@pytest.mark.parametrize(("handler", "key"), [("search_tag_values", "tag"), ("trace", "trace_id")])
@pytest.mark.asyncio
async def test_tempo_path_value_that_changes_the_path_sends_nothing(
    handler: str, key: str, value: Any
) -> None:
    connector = TempoConnector()
    try:
        async with respx.mock(base_url=_TEMPO_URL, assert_all_called=False) as mock:
            catch_all = mock.route().respond(200, json={})
            with pytest.raises(UnsafePathSegmentError):
                await getattr(connector, handler)(_operator(), _tempo(), {key: value})
    finally:
        await connector.aclose()
    assert not catch_all.called


# ---------------------------------------------------------------------------
# Probe reason and error answers keep the error text out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("connector_cls", [LokiConnector, TempoConnector])
@pytest.mark.parametrize(
    "side_effect",
    [
        httpx.ConnectError(f"connect failed {_SECRET}"),
        httpx.ReadTimeout(f"read timed out {_SECRET}"),
    ],
)
@pytest.mark.asyncio
async def test_probe_reason_holds_no_error_text(
    connector_cls: type[LokiConnector] | type[TempoConnector], side_effect: Exception
) -> None:
    connector = connector_cls()
    target = _loki() if connector_cls is LokiConnector else _tempo()
    base = _LOKI_URL if connector_cls is LokiConnector else _TEMPO_URL
    try:
        async with respx.mock(base_url=base) as mock:
            mock.get("/ready").mock(side_effect=side_effect)
            result = await connector.probe(target)
    finally:
        await connector.aclose()
    assert result.ok is False
    assert result.reason is not None
    assert _SECRET not in result.reason
    assert result.reason.startswith(type(side_effect).__name__)


@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize(
    ("connector_id", "op_id", "path", "params", "target"),
    [
        (
            "loki-api-3.x",
            "loki.query_range",
            "/loki/api/v1/query_range",
            {"query": "{a=1}"},
            "loki",
        ),
        ("tempo-api-2.x", "tempo.search", "/api/search", {"q": "{ }"}, "tempo"),
    ],
)
@pytest.mark.asyncio
async def test_error_answer_ends_the_call_without_its_body(
    _stub_embedding: None,
    session: AsyncSession,
    status: int,
    connector_id: str,
    op_id: str,
    path: str,
    params: dict[str, Any],
    target: str,
) -> None:
    """A 403 or 500 ends the call with an error; a token in the body is not shown."""
    await LokiConnector.register_operations()
    await TempoConnector.register_operations()
    base = _LOKI_URL if target == "loki" else _TEMPO_URL
    async with respx.mock(base_url=base, assert_all_called=False) as mock:
        mock.get(path).respond(status, text=f"denied; header was Bearer {_BEARER_SECRET}")
        result = await dispatch(
            operator=_operator(),
            connector_id=connector_id,
            op_id=op_id,
            target=_loki() if target == "loki" else _tempo(),
            params=params,
        )
    assert result.status == "error"
    assert _BEARER_SECRET not in (result.error or "")
    assert _BEARER_SECRET not in repr(result.model_dump())


@pytest.mark.parametrize("op_id", ["loki.query_range", "loki.series"])
@pytest.mark.asyncio
async def test_broken_answer_through_dispatch_is_an_error(
    _stub_embedding: None, session: AsyncSession, op_id: str
) -> None:
    """Through the full call path a broken 200 answer is an error, not "no logs"."""
    await LokiConnector.register_operations()
    path = "/loki/api/v1/" + op_id.split(".", 1)[1]
    async with respx.mock(base_url=_LOKI_URL, assert_all_called=False) as mock:
        mock.get(path).respond(200, json={"status": "error", "error": _SECRET})
        result = await dispatch(
            operator=_operator(),
            connector_id="loki-api-3.x",
            op_id=op_id,
            target=_loki(),
            params={"query": "{a=1}"} if op_id == "loki.query_range" else {"match": ["{a=1}"]},
        )
    assert result.status == "error"
    assert _SECRET not in (result.error or "")
    assert result.result is None or _SECRET not in repr(result.result)


# ---------------------------------------------------------------------------
# Second tenant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("product", ["loki", "tempo"])
@pytest.mark.asyncio
async def test_same_named_target_in_second_tenant_uses_its_own_host_and_token(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    """Two tenants each have a target with the same name: each call stays in its tenant."""
    tokens = {_TENANT_A: "token-tenant-a", _TENANT_B: "token-tenant-b"}

    async def _secret(target: Any, operator: Operator) -> dict[str, Any]:
        assert target.tenant_id == operator.tenant_id
        return {"token": tokens[target.tenant_id]}

    monkeypatch.setattr(
        f"meho_backplane.connectors.{product}.connector.load_vault_secret_data", _secret
    )
    port = 3100 if product == "loki" else 3200
    hosts = {_TENANT_A: f"{product}-a.test.invalid", _TENANT_B: f"{product}-b.test.invalid"}
    connector = LokiConnector() if product == "loki" else TempoConnector()
    path = "/loki/api/v1/labels" if product == "loki" else "/api/v2/search/tags"
    answer = {"status": "success", "data": []} if product == "loki" else {"scopes": []}
    try:
        async with respx.mock(assert_all_called=True) as mock:
            routes = {
                tenant: mock.get(f"http://{host}:{port}{path}").respond(200, json=answer)
                for tenant, host in hosts.items()
            }
            for tenant, host in hosts.items():
                target = _Target(
                    product, host=host, port=port, tenant_id=tenant, secret_ref="targets/x"
                )
                handler = connector.labels if product == "loki" else connector.search_tags
                await handler(_operator(tenant), target, {})
    finally:
        await connector.aclose()
    for tenant, route in routes.items():
        assert route.call_count == 1
        assert route.calls[0].request.headers["authorization"] == f"Bearer {tokens[tenant]}"
