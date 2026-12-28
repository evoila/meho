# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A ``target_required`` answer names the targets the caller can use.

The names come only from the caller's own tenant, from the operation's
product, and from what the caller may see and read. The call stays refused:
MEHO picks no target, and a wrong name still answers ``no_target``. When the
targets cannot be read, the answer has no list instead of an empty one. A
refused call makes few reads, however many targets the tenant has.

The connectors, the products and the targets here are made up.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, ServicePrincipalReadScope, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import (
    _available_targets,
    meta_tools,
    register_typed_operation,
    reset_dispatcher_caches,
)
from meho_backplane.operations._available_targets import AVAILABLE_TARGETS_MAX
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    build_operator,
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_CONNECTOR_ID = "fence-1.0"
_OP = "fence.items.list"
#: An operation that runs without a target: its handler is a plain function.
_FREE_OP = "fence.about"
_PROFILES = {"fence-only": {"tools": "operate", "connectors": ["fence-1.0"], "read_only": False}}
_OTHER_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b0")
_PERSON = build_operator(TenantRole.OPERATOR, scopes=frozenset())
_OLD_TEXT = (
    "target_required: this operation needs a target; call list_targets and pass a target name"
)
_CALL = {"connector_id": _CONNECTOR_ID, "op_id": _OP, "params": {}}

#: Every form of a missing target.
_MISSING = [None, "", {}, {"name": ""}, {"name": None}, {"fqdn": "host.example"}]

#: Every run of an operation; a refused call leaves it empty.
_RAN: list[str] = []


class _BaseConnector(Connector):
    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError


class _FenceConnector(_BaseConnector):
    product = "fence"
    version = "1.0"
    impl_id = "fence"

    async def list_items(
        self, operator: Operator, target: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        _RAN.append(target.name)
        return {"items": []}


class _TwinConnector(_FenceConnector):
    """Another connector of the same product that can run the operation too."""

    impl_id = "fence-twin"


class _GateConnector(_BaseConnector):
    """The same product, but without the operation's handler."""

    product = "fence"
    version = "1.0"
    impl_id = "fence-gate"


async def _about(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    _RAN.append("about")
    return {"about": "fence"}


@pytest.fixture(autouse=True)
async def _operation(required_settings_env: None, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(_PROFILES))
    get_settings.cache_clear()
    reset_dispatcher_caches()
    _RAN.clear()
    register_connector_v2(product="fence", version="1.0", impl_id="fence", cls=_FenceConnector)
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    for op_id, handler in ((_OP, _FenceConnector.list_items), (_FREE_OP, _about)):
        await register_typed_operation(
            product="fence",
            version="1.0",
            impl_id="fence",
            op_id=op_id,
            handler=handler,
            summary="List items.",
            description="Lists the items.",
            parameter_schema={"type": "object"},
            safety_level="safe",
            requires_approval=False,
            when_to_use=None,
            embedding_service=embedding,
        )
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


async def _seed(*names: str, tenant_id: uuid.UUID = OPERATOR_TENANT_ID, **fields: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        if await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[-8:]}", name="t"))
        for name in names:
            session.add(
                TargetORM(
                    **{
                        "tenant_id": tenant_id,
                        "name": name,
                        "aliases": [],
                        "product": "fence",
                        "host": "fence.example.test",
                        "auth_model": "shared_service_account",
                        **fields,
                    }
                )
            )


async def _answers(operator: Operator = _PERSON, **arguments: Any) -> list[dict[str, Any]]:
    """The answers of the call and the preview, without a target if none is given."""
    answers = [
        await tool(operator, {**_CALL, **arguments}) for tool in (call_operation, preview_operation)
    ]
    assert _RAN == []
    return answers


def _mcp_answer(client: TestClient, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The answer of one ``tools/call``. No name of the second tenant is anywhere in it."""
    response = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    body = response.json()
    assert "error" not in body, body
    assert "foreign" not in response.text
    answer: dict[str, Any] = json.loads(body["result"]["content"][0]["text"])
    return answer


def _assert_names(answer: dict[str, Any], names: list[str]) -> None:
    assert answer["status"] == "error"
    assert answer["extras"]["error_code"] == "target_required"
    assert answer["extras"]["op_id"] == _OP
    assert answer["extras"]["available_targets"] == names
    if not names:
        assert answer["error"] == _OLD_TEXT


async def test_only_live_targets_of_the_own_tenant_and_product_are_named() -> None:
    await _seed("fence-b", "fence-a")
    await _seed("gone", deleted_at=datetime.now(UTC))
    await _seed("vault-a", product="vault")
    await _seed("foreign-secret-name", tenant_id=_OTHER_TENANT_ID)

    for answer in await _answers():
        _assert_names(answer, ["fence-a", "fence-b"])
        assert answer["extras"]["available_targets_incomplete"] is False
        assert answer["error"] == (
            "target_required: this operation needs a target; call again with `target` "
            'set to one of these names: "fence-a", "fence-b".'
        )
        assert "foreign" not in json.dumps(answer)


async def test_a_caller_of_the_second_tenant_gets_only_its_own_names() -> None:
    await _seed("fence-a")
    await _seed("foreign-a", tenant_id=_OTHER_TENANT_ID)
    foreigner = _PERSON.model_copy(update={"tenant_id": _OTHER_TENANT_ID})

    for answer in await _answers(foreigner):
        _assert_names(answer, ["foreign-a"])
        assert "fence-a" not in json.dumps(answer)


async def test_no_own_target_keeps_the_old_text_and_never_names_a_foreign_one() -> None:
    await _seed("foreign-a", tenant_id=_OTHER_TENANT_ID)

    for answer in await _answers():
        _assert_names(answer, [])
        assert "foreign" not in json.dumps(answer)


@pytest.mark.parametrize(
    ("count", "incomplete"), [(AVAILABLE_TARGETS_MAX, False), (AVAILABLE_TARGETS_MAX + 1, True)]
)
async def test_a_cut_list_says_that_more_exist(count: int, incomplete: bool) -> None:
    names = [f"fence-{i:02d}" for i in range(count)]
    await _seed(*names)

    for answer in await _answers():
        _assert_names(answer, names[:AVAILABLE_TARGETS_MAX])
        assert answer["extras"]["available_targets_incomplete"] is incomplete
        assert ("There can be more: call list_targets" in answer["error"]) is incomplete


async def test_a_target_outside_the_agents_connector_list_is_not_named() -> None:
    await _seed("fence-a")
    with connector_limit(frozenset({"other-1.0"})):
        for answer in await _answers():
            _assert_names(answer, [])
            assert "fence-a" not in json.dumps(answer)


@pytest.mark.parametrize("target", _MISSING)
async def test_a_target_that_cannot_run_the_operation_is_not_named(target: Any) -> None:
    """Neither one with another connector nor one with a version out of range."""
    register_connector_v2(product="fence", version="1.0", impl_id="fence-gate", cls=_GateConnector)
    await _seed("fence-a", preferred_impl_id="fence")
    await _seed("gate-a", preferred_impl_id="fence-gate")

    for answer in await _answers(target=target):
        _assert_names(answer, ["fence-a"])
        assert "gate-a" not in json.dumps(answer)


async def test_a_target_with_a_version_outside_the_range_is_not_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_FenceConnector, "supported_version_range", ">=1.0,<2.0")
    # The entry for every version, which the resolver picks for version 9.
    register_connector_v2(product="fence", version="", impl_id="", cls=_FenceConnector)
    await _seed("fence-a", version="1.5")
    await _seed("too-new", version="9.0")

    # MEHO refuses the call on it, so naming it would only cost one more call.
    refused = await call_operation(_PERSON, {**_CALL, "target": "too-new"})
    assert refused["extras"]["error_code"] == "no_connector", refused
    for answer in await _answers():
        _assert_names(answer, ["fence-a"])


@pytest.mark.parametrize("target", _MISSING)
async def test_a_target_outside_the_mcp_profile_is_not_named(target: Any) -> None:
    register_connector_v2(product="fence", version="1.0", impl_id="fence-twin", cls=_TwinConnector)
    await _seed("fence-a", preferred_impl_id="fence")
    await _seed("twin-a", preferred_impl_id="fence-twin")
    limited = _PERSON.model_copy(update={"mcp_tool_profile": "fence-only"})
    unknown = _PERSON.model_copy(update={"mcp_tool_profile": "no-such-profile"})

    for answer in await _answers(target=target):
        _assert_names(answer, ["fence-a", "twin-a"])
    for answer in await _answers(limited, target=target):
        _assert_names(answer, ["fence-a"])
        assert "twin-a" not in json.dumps(answer)
    for answer in await _answers(unknown, target=target):
        _assert_names(answer, [])


async def test_more_hidden_targets_cost_no_more_reads_of_the_database() -> None:
    register_connector_v2(product="fence", version="1.0", impl_id="fence-twin", cls=_TwinConnector)
    limited = _PERSON.model_copy(update={"mcp_tool_profile": "fence-only"})
    statements: list[str] = []

    def _count(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    async def _reads_of_a_preview() -> int:
        statements.clear()
        event.listen(Engine, "before_cursor_execute", _count)
        try:
            _assert_names(await preview_operation(limited, _CALL), [])
        finally:
            event.remove(Engine, "before_cursor_execute", _count)
        return len(statements)

    await _seed("twin-00", preferred_impl_id="fence-twin")
    few = await _reads_of_a_preview()
    await _seed(*(f"twin-{i:02d}" for i in range(1, 40)), preferred_impl_id="fence-twin")
    assert few > 0
    assert await _reads_of_a_preview() == few


@pytest.mark.parametrize(("hidden", "names"), [(4, ["zone-a"]), (6, [])])
async def test_a_read_that_stops_early_says_that_there_can_be_more(
    monkeypatch: pytest.MonkeyPatch, hidden: int, names: list[str]
) -> None:
    """Three reads of two rows: ``zone-b`` is never read."""
    monkeypatch.setattr(_available_targets, "_READ_ROWS", 2)
    monkeypatch.setattr(_available_targets, "_MAX_READS", 3)
    register_connector_v2(product="fence", version="1.0", impl_id="fence-gate", cls=_GateConnector)
    await _seed(*(f"hidden-{i}" for i in range(hidden)), preferred_impl_id="fence-gate")
    await _seed("zone-a", preferred_impl_id="fence")
    await _seed("zone-aa", preferred_impl_id="fence-gate")
    await _seed("zone-b", preferred_impl_id="fence")

    for answer in await _answers():
        _assert_names(answer, names)
        assert answer["extras"]["available_targets_incomplete"] is True


async def test_a_service_login_gets_only_names_in_its_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The usable targets come after more hidden rows than one read takes."""
    monkeypatch.setattr(_available_targets, "_READ_ROWS", 2)
    scope_reads: list[str] = []

    def _count(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.startswith("SELECT service_principal_read_scope"):
            scope_reads.append(statement)

    await _seed(*(f"hidden-{i}" for i in range(5)), "zone-a", "zone-b")
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=OPERATOR_TENANT_ID,
                principal_sub="svc-scoped",
                entries=[{"target_name_pattern": "zone-*"}],
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )
    service = _PERSON.model_copy(
        update={"sub": "svc-scoped", "principal_kind": PrincipalKind.SERVICE}
    )

    event.listen(Engine, "before_cursor_execute", _count)
    try:
        answers = await _answers(service)
    finally:
        event.remove(Engine, "before_cursor_execute", _count)
    for answer in answers:
        _assert_names(answer, ["zone-a", "zone-b"])
        assert "hidden" not in json.dumps(answer)
    assert len(scope_reads) == len(answers), "the scope is read once per answer"


@pytest.mark.parametrize(
    ("broken", "target"),
    [("get_sessionmaker", None), ("get_sessionmaker", ""), ("lookup_descriptor", "")],
)
async def test_a_failed_read_keeps_the_refusal_and_shows_no_empty_list(
    monkeypatch: pytest.MonkeyPatch, broken: str, target: Any
) -> None:
    await _seed("fence-a")

    def _broken(**_: Any) -> Any:
        raise ConnectionRefusedError("db password hunter2-made-up")

    monkeypatch.setattr(_available_targets, broken, _broken)
    with capture_logs() as logs:
        answers = await _answers(target=target)
    for answer in answers:
        assert answer["status"] == "error"
        assert answer["error"] == _OLD_TEXT
        assert answer["extras"] == {"error_code": "target_required", "op_id": _OP}
        assert "hunter2" not in json.dumps(answer)
    failed = [log for log in logs if log["event"].startswith("available_targets_")]
    assert [log["error_type"] for log in failed] == ["ConnectionRefusedError"] * len(answers)
    assert "hunter2" not in repr(logs)
    assert not any(log.get("exc_info") for log in failed)


async def test_a_name_with_quotes_and_a_line_break_stays_on_one_line() -> None:
    odd = 'fence "a"\nnew line'
    await _seed(odd)

    for answer in await _answers():
        _assert_names(answer, [odd])
        assert "\n" not in answer["error"]
        assert json.dumps(odd) in answer["error"]


async def test_the_audit_row_of_the_refusal_holds_no_names() -> None:
    await _seed("fence-a")
    await _answers()

    async with get_sessionmaker()() as session:
        rows = list((await session.execute(select(AuditLog))).scalars().all())
    refused = [row for row in rows if row.path == _OP]
    assert len(refused) == 1
    assert refused[0].payload["error"]["error_code"] == "target_required"
    assert "fence-a" not in json.dumps(refused[0].payload)


@pytest.mark.parametrize("target", _MISSING)
async def test_every_form_of_a_missing_target_names_the_targets(target: Any) -> None:
    await _seed("fence-a")
    await _seed("foreign-a", tenant_id=_OTHER_TENANT_ID)

    for tool in (call_operation, preview_operation):
        answer = await tool(_PERSON, {**_CALL, "target": target})
        _assert_names(answer, ["fence-a"])
        assert "foreign" not in json.dumps(answer)
    assert _RAN == []


async def test_a_wrong_name_an_id_and_a_foreign_name_still_answer_no_target() -> None:
    await _seed("fence-a")
    await _seed("foreign-a", tenant_id=_OTHER_TENANT_ID)
    async with get_sessionmaker()() as session:
        own_id = await session.scalar(select(TargetORM.id).where(TargetORM.name == "fence-a"))

    for wrong in ("nope", str(own_id), "foreign-a"):
        for tool in (call_operation, preview_operation):
            answer = await tool(_PERSON, {**_CALL, "target": wrong})
            assert answer["status"] == "error"
            assert answer["extras"]["error_code"] == "no_target"
            assert answer["extras"]["matches"] == []
            assert "available_targets" not in answer["extras"]
    assert _RAN == []


async def test_an_operation_without_a_target_runs_and_names_none() -> None:
    await _seed("fence-a")
    answer = await call_operation(_PERSON, {**_CALL, "op_id": _FREE_OP, "target": None})
    assert answer["status"] == "ok", answer
    assert _RAN == ["about"]


@pytest.mark.parametrize("target", [form for form in _MISSING if form is not None])
async def test_an_empty_target_of_an_operation_that_needs_none_gets_no_names(target: Any) -> None:
    await _seed("fence-a")
    for answer in await _answers(op_id=_FREE_OP, target=target):
        assert answer["status"] == "error"
        assert answer["error"] == (
            "target_required: the `target` you sent has no name, and this operation "
            "does not need a target; call again without `target`, or with a target name"
        )
        assert answer["extras"] == {"error_code": "target_required", "op_id": _FREE_OP}


async def test_an_empty_target_of_an_unknown_operation_gets_no_names() -> None:
    await _seed("fence-a")
    for answer in await _answers(op_id="fence.no.such", target=""):
        assert answer["error"] == _OLD_TEXT
        assert "available_targets" not in answer["extras"]


async def test_a_named_target_runs() -> None:
    """The name from the answer works as the ``target`` of the next call."""
    await _seed("fence-a")
    refused = await call_operation(_PERSON, _CALL)
    answer = await call_operation(
        _PERSON, {**_CALL, "target": refused["extras"]["available_targets"][0]}
    )
    assert answer["status"] == "ok", answer
    assert _RAN == ["fence-a"]


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize("arguments", [{}, {"target": None}, {"target": ""}, {"target": {}}])
@pytest.mark.parametrize("tool", ["call_operation", "preview_operation"])
async def test_the_mcp_answer_names_the_targets_of_the_callers_tenant(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    tool: str,
    arguments: dict[str, Any],
) -> None:
    client, _operator = client_with_operator
    await _seed("fence-a")
    await _seed("foreign-a", tenant_id=_OTHER_TENANT_ID)

    answer = _mcp_answer(client, tool, {**_CALL, **arguments})
    _assert_names(answer, ["fence-a"])


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize(
    ("target", "code", "received"),
    [
        ({"name": 123}, "target_invalid_type", "integer"),
        ({"name": 0}, "target_invalid_type", "integer"),
        ({"name": True}, "target_invalid_type", "boolean"),
        ({"name": False}, "target_invalid_type", "boolean"),
        ({"name": ["fence-a"]}, "target_invalid_type", "array"),
        ({"name": []}, "target_invalid_type", "array"),
        ({"name": {"name": "fence-a"}}, "target_invalid_type", "object"),
        ({"name": "fence-a", "fqdn": 123}, "target_host_invalid", None),
        ({"name": "fence-a", "fqdn": ""}, "target_host_invalid", None),
    ],
)
@pytest.mark.parametrize("tool", ["call_operation", "preview_operation"])
async def test_a_wrong_type_inside_the_target_is_refused_over_mcp(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    tool: str,
    target: dict[str, Any],
    code: str,
    received: str | None,
) -> None:
    """The input schema does not check inside ``target``, so the server does."""
    client, _operator = client_with_operator
    await _seed("fence-a")

    answer = _mcp_answer(client, tool, {**_CALL, "target": target})
    assert answer["status"] == "error"
    assert answer["extras"]["error_code"] == code
    assert answer["extras"].get("received_type") == received
    assert "available_targets" not in answer["extras"]
    assert _RAN == []


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_a_host_for_one_call_still_reaches_the_connector_over_mcp(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _operator = client_with_operator
    await _seed("fence-a")
    apply = meta_tools.apply_target_fqdn_override
    hosts: list[Any] = []

    def _seen(resolved_target: Any, target_arg: Any) -> None:
        apply(resolved_target, target_arg)
        hosts.append((resolved_target.name, resolved_target.fqdn))

    monkeypatch.setattr(meta_tools, "apply_target_fqdn_override", _seen)
    answer = _mcp_answer(
        client,
        "call_operation",
        {**_CALL, "target": {"name": "fence-a", "fqdn": "other.example.test"}},
    )
    assert answer["status"] == "ok", answer
    assert _RAN == ["fence-a"]
    assert hosts == [("fence-a", "other.example.test")]
