# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for pre-policy refusal audit rows (``operations/_pre_policy_audit.py``).

Verifies that every call refused before the policy gate commits exactly ONE
synchronous ``policy_decision`` audit row (``result_status="denied"``) both
when ``AUDIT_WRAPPER_ROWS_RETIRED`` is off and when it is on, stores zero
parameter values or secrets, bounds untrusted caller text, enforces tenant
isolation, and is bounded against flooding by the dispatch rate limit.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.audit_query import AuditQueryFilters, query_audit
from meho_backplane.auth.jwt import verify_jwt
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors import registry as connector_registry
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog, EndpointDescriptor, Target
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.mcp.session_binding import issue_session_id
from meho_backplane.operations import (
    dispatch,
    register_typed_operation,
    reset_dispatcher_caches,
)
from meho_backplane.operations._pre_policy_audit import MAX_REFUSAL_TEXT_LENGTH
from meho_backplane.operations.audit_row_precheck import AuditRowProblem
from meho_backplane.operations.ingest.boot_stamp import BOOT_STAMP_OPERATOR_SUB
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    build_operator,
    isolated_registry,  # noqa: F401
    post_mcp,
    required_settings_env,  # noqa: F401
)

_CONNECTOR = "stub-1.x"
_OP_WITH_PARAM = "stub.item.create"
_OP_APPROVAL = "stub.item.delete"
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000bbbb")


class _StubConnector(Connector):
    product = "stub"
    version = "1.x"
    impl_id = "stub"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any, operator: Any = None) -> ProbeResult:
        raise NotImplementedError

    async def create_item(self, target: Any, params: dict[str, Any], operator: Any = None) -> Any:
        return {"created": True}

    async def delete_item(self, target: Any, params: dict[str, Any], operator: Any = None) -> Any:
        return {"deleted": True}


async def _create_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    return {"created": True}


async def _delete_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    return {"deleted": True}


@pytest.fixture
async def stub_ops() -> AsyncIterator[None]:
    reset_dispatcher_caches()
    service = AsyncMock()
    service.encode_one.return_value = [0.0] * EMBEDDING_DIMENSION
    service.encode.return_value = [[0.0] * EMBEDDING_DIMENSION]
    service.dimension = EMBEDDING_DIMENSION
    register_connector_v2(product="stub", version="1.x", impl_id="stub", cls=_StubConnector)
    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub",
        op_id=_OP_WITH_PARAM,
        handler=_create_handler,
        safety_level="caution",
        parameter_schema={
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
            "additionalProperties": False,
        },
        summary="Stub create",
        description="Stub create",
        when_to_use=None,
        embedding_service=service,
    )
    await register_typed_operation(
        product="stub",
        version="1.x",
        impl_id="stub",
        op_id=_OP_APPROVAL,
        handler=_delete_handler,
        safety_level="dangerous",
        requires_approval=True,
        parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
        summary="Stub delete",
        description="Stub delete",
        when_to_use=None,
        embedding_service=service,
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                product="stub",
                version="1.x",
                impl_id="stub",
                op_id="stub.ingested.read",
                source_kind="ingested",
                method="GET",
                path="/items",
                is_enabled=True,
                parameter_schema={"type": "object", "properties": {}},
                description="Ingested stub read",
            )
        )
    try:
        yield
    finally:
        connector_registry._REGISTRY_V2.pop(("stub", "1.x", "stub"), None)
        reset_dispatcher_caches()


@pytest.fixture
def mcp_client() -> Iterator[tuple[TestClient, Operator]]:
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    async def _fake_verify() -> Operator:
        return op

    app.dependency_overrides[verify_mcp_jwt_and_bind] = _fake_verify
    app.dependency_overrides[verify_jwt] = _fake_verify
    try:
        with TestClient(app) as client:
            yield client, op
    finally:
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_jwt, None)


@pytest.fixture
async def seeded_target() -> AsyncIterator[Target]:
    target = Target(
        id=uuid.uuid4(),
        tenant_id=OPERATOR_TENANT_ID,
        name="stub-host-1",
        product="stub",
        version="1.x",
        host="10.0.0.10",
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(target)
    yield target


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(AuditLog)
            .where(AuditLog.operator_sub != BOOT_STAMP_OPERATOR_SUB)
            .order_by(AuditLog.occurred_at),
        )
        return list(result.scalars().all())


def _call_mcp_operation(
    client: TestClient,
    operator: Operator,
    *,
    connector_id: str,
    op_id: str,
    target: Any = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session_id = issue_session_id(operator)
    arguments: dict[str, Any] = {
        "connector_id": connector_id,
        "op_id": op_id,
        "params": params or {},
    }
    if target is not None:
        arguments["target"] = target
    response = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "call_operation", "arguments": arguments},
        },
        headers={"Mcp-Session-Id": str(session_id)},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _configure_cutover(monkeypatch: pytest.MonkeyPatch, retired: bool) -> None:
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true" if retired else "false")
    if retired:
        monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    get_settings.cache_clear()


@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
@pytest.mark.usefixtures("stub_ops")
async def test_each_pre_policy_refusal_writes_exactly_one_row_via_mcp(
    mcp_client: tuple[TestClient, Operator],
    seeded_target: Target,
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    """Every pre-policy refusal via MCP writes exactly one POLICY_DECISION row."""
    _configure_cutover(monkeypatch, retired)
    client, op = mcp_client

    # 1. invalid_params (with secret canary in param value — must never be stored)
    canary = "CANARY_SECRET_PARAM_9911"
    _call_mcp_operation(
        client,
        op,
        connector_id=_CONNECTOR,
        op_id=_OP_WITH_PARAM,
        target=seeded_target.name,
        params={"count": canary},
    )
    rows = await _audit_rows()
    assert len(rows) == 1, [(r.method, r.path, r.event_class) for r in rows]
    row = rows[0]
    assert row.method == "DISPATCH"
    assert row.event_class == AuditEventClass.POLICY_DECISION
    assert row.operator_sub == op.sub
    assert row.agent_session_id is not None
    assert row.payload["result_status"] == "denied"
    assert row.payload["error"]["error_code"] == "invalid_params"
    assert canary not in str(row.payload)
    assert canary not in str(row.raw_payload)


@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
@pytest.mark.parametrize(
    ("case_name", "connector_id", "op_id", "target_arg", "expected_code"),
    [
        ("unknown_op", _CONNECTOR, "stub.does.not.exist", "stub-host-1", "unknown_op"),
        ("unknown_connector", "ghost-9.9", "ghost.list", "stub-host-1", "unknown_connector"),
        ("no_target", _CONNECTOR, _OP_WITH_PARAM, "missing-target-xyz", "no_target"),
        ("target_required", _CONNECTOR, "stub.ingested.read", None, "target_required"),
    ],
)
@pytest.mark.usefixtures("stub_ops")
async def test_lookup_and_target_refusals_write_exactly_one_row(
    mcp_client: tuple[TestClient, Operator],
    seeded_target: Target,
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
    case_name: str,
    connector_id: str,
    op_id: str,
    target_arg: str | None,
    expected_code: str,
) -> None:
    _configure_cutover(monkeypatch, retired)
    client, op = mcp_client
    canary = f"CANARY_SECRET_{case_name}_7731"

    _call_mcp_operation(
        client,
        op,
        connector_id=connector_id,
        op_id=op_id,
        target=target_arg,
        params={"secret_token": canary},
    )

    rows = await _audit_rows()
    assert len(rows) == 1, (case_name, [(r.method, r.path, r.event_class) for r in rows])
    row = rows[0]
    assert row.event_class == AuditEventClass.POLICY_DECISION
    assert row.operator_sub == op.sub
    assert row.payload["result_status"] == "denied"
    assert row.payload["error"]["error_code"] == expected_code
    assert canary not in str(row.payload)
    assert canary not in str(row.raw_payload)
    if case_name == "no_target":
        assert row.payload["error"]["requested_target_name"] == "missing-target-xyz"


@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
@pytest.mark.usefixtures("stub_ops")
async def test_blocked_principal_audit_row_invalid_and_approval_store_fault(
    mcp_client: tuple[TestClient, Operator],
    seeded_target: Target,
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    _configure_cutover(monkeypatch, retired)
    client, op = mcp_client

    # 1. Blocked login via MCP
    with patch(
        "meho_backplane.operations._principal_block_gate.is_principal_blocked",
        new=AsyncMock(return_value=True),
    ):
        _call_mcp_operation(
            client,
            op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target.name,
            params={"count": 1},
        )
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].event_class == AuditEventClass.POLICY_DECISION
    assert rows[0].payload["error"]["error_code"] == "principal_blocked"

    # 2. audit_row_invalid via direct dispatch
    with patch(
        "meho_backplane.operations._dispatch.call_checks.audit_row_problem",
        return_value=AuditRowProblem(field="op_id", reason="bad characters"),
    ):
        res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={"count": 1},
        )
    assert res.extras["error_code"] == "audit_row_invalid"
    assert res.audit_id is not None
    rows = await _audit_rows()
    assert len(rows) == 2
    assert rows[1].payload["error"]["error_code"] == "audit_row_invalid"

    # 3. Approval request storage fault
    with patch(
        "meho_backplane.operations.approval_queue.create_pending_request",
        new=AsyncMock(side_effect=RuntimeError("approval queue exploded")),
    ):
        res_park = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_APPROVAL,
            target=seeded_target,
            params={},
        )
    assert res_park.status == "denied"
    assert res_park.audit_id is not None
    rows = await _audit_rows()
    assert len(rows) == 3
    assert rows[2].event_class == AuditEventClass.POLICY_DECISION
    assert rows[2].policy_decision == "deny"
    assert rows[2].policy_rule == "pre_policy:approval_queue_unavailable"
    assert rows[2].payload["error"]["error_code"] == "approval_queue_unavailable"


@pytest.mark.usefixtures("stub_ops")
async def test_oversize_caller_op_id_is_bounded_and_stored_as_text(
    seeded_target: Target,
) -> None:
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    long_op = "x" * 500 + "\nTAIL"
    res = await dispatch(
        operator=op,
        connector_id=_CONNECTOR,
        op_id=long_op,
        target=seeded_target,
        params={"password": "SUPER_SECRET_VALUE_42"},
    )
    assert res.status == "error"
    assert res.audit_id is not None

    rows = await _audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert len(row.path) <= MAX_REFUSAL_TEXT_LENGTH
    assert len(row.payload["error"]["requested_op_id"]) <= MAX_REFUSAL_TEXT_LENGTH
    assert long_op not in row.payload
    assert "SUPER_SECRET_VALUE_42" not in str(row.payload)
    assert "\x00" not in row.path


@pytest.mark.usefixtures("stub_ops")
async def test_target_host_invalid_never_stores_host_secret(
    mcp_client: tuple[TestClient, Operator],
) -> None:
    client, op = mcp_client
    host_canary = "secret-token-leak-9988.example.com/bad"
    _call_mcp_operation(
        client,
        op,
        connector_id=_CONNECTOR,
        op_id=_OP_WITH_PARAM,
        target={"name": "stub-host-1", "fqdn": host_canary},
        params={"count": 1},
    )
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].payload["error"]["error_code"] == "target_host_invalid"
    assert host_canary not in str(rows[0].payload)


@pytest.mark.usefixtures("stub_ops")
async def test_pre_policy_refusal_rows_are_tenant_isolated(
    seeded_target: Target,
) -> None:
    op_a = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    await dispatch(
        operator=op_a,
        connector_id=_CONNECTOR,
        op_id="stub.unknown.tenant.a",
        target=seeded_target,
        params={},
    )
    async with get_sessionmaker()() as session:
        res_a = await query_audit(
            AuditQueryFilters(), tenant_id=OPERATOR_TENANT_ID, session=session
        )
        res_b = await query_audit(AuditQueryFilters(), tenant_id=_TENANT_B, session=session)
    assert any(r.op_id == "stub.unknown.tenant.a" for r in res_a.rows)
    assert res_b.rows == []


@pytest.mark.usefixtures("stub_ops")
async def test_pre_policy_refusal_audit_is_bounded_by_dispatch_rate_limit(
    seeded_target: Target,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated pre-policy refusals from one caller cannot flood audit_log past the rate limit."""
    monkeypatch.setenv("DISPATCH_RATE_LIMIT_PER_MINUTE", "3")
    get_settings.cache_clear()
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    calls = 0

    async def _fake_rate_limit(tenant_id: uuid.UUID, principal_sub: str, limit: int) -> int | None:
        nonlocal calls
        calls += 1
        return None if calls <= limit else 45

    with patch(
        "meho_backplane.operations._pre_policy_audit.check_dispatch_rate_limit",
        side_effect=_fake_rate_limit,
    ):
        for i in range(8):
            res = await dispatch(
                operator=op,
                connector_id=_CONNECTOR,
                op_id=f"stub.flood.{i}",
                target=seeded_target,
                params={},
            )
            assert res.status == "error"
            assert res.extras["error_code"] == "unknown_op"

    rows = await _audit_rows()
    assert len(rows) == 3
    for row in rows:
        assert row.policy_decision == "deny"
        assert row.policy_rule == "pre_policy:unknown_op"


@pytest.mark.usefixtures("stub_ops")
async def test_pre_policy_refusal_binds_deny_and_rule_without_inheriting_ambient_policy(
    seeded_target: Target,
) -> None:
    """Stored columns carry deny + pre_policy:<code> even inside a parent decision scope."""
    from meho_backplane.db.models import PermissionVerdict
    from meho_backplane.operations._audit import policy_decision_var, policy_rule_var
    from meho_backplane.policy.stamp import RuleStamp

    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    parent_stamp = RuleStamp(
        source="model",
        rule_id="safe_runs",
        text="ambient parent allow",
        decided=True,
    )
    d_tok = policy_decision_var.set(PermissionVerdict.AUTO_EXECUTE.value)
    r_tok = policy_rule_var.set(parent_stamp)
    try:
        res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={},
        )
        assert res.status == "error"
        assert res.audit_id is not None
        # Parent ambient context must be restored untouched after the child refusal.
        assert policy_decision_var.get() == PermissionVerdict.AUTO_EXECUTE.value
        assert policy_rule_var.get() == parent_stamp
    finally:
        policy_decision_var.reset(d_tok)
        policy_rule_var.reset(r_tok)

    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].policy_decision == "deny"
    assert rows[0].policy_rule == "pre_policy:invalid_params"


@pytest.mark.usefixtures("stub_ops")
async def test_rate_limiter_outage_fails_closed_on_flood_audit_writes(
    mcp_client: tuple[TestClient, Operator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing dispatch rate limiter must suppress audit & wrapper rows rather than flood."""
    monkeypatch.setenv("DISPATCH_RATE_LIMIT_PER_MINUTE", "5")
    monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "false")
    get_settings.cache_clear()
    client, op = mcp_client

    with patch(
        "meho_backplane.operations._pre_policy_audit.check_dispatch_rate_limit",
        new=AsyncMock(side_effect=RuntimeError("redis down")),
    ):
        body = _call_mcp_operation(
            client,
            op,
            connector_id=_CONNECTOR,
            op_id="stub.limiter.down",
            params={},
        )
    assert body["result"]["isError"] is True
    assert await _audit_rows() == []


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
async def test_mcp_and_rest_flood_suppresses_wrapper_rows_in_both_cutover_modes(
    mcp_client: tuple[TestClient, Operator],
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    """Over-limit MCP & REST floods write zero excess legacy_request or policy_decision rows."""
    monkeypatch.setenv("DISPATCH_RATE_LIMIT_PER_MINUTE", "2")
    _configure_cutover(monkeypatch, retired)

    client, op = mcp_client
    calls = 0

    async def _fake_rate_limit(tenant_id: uuid.UUID, principal_sub: str, limit: int) -> int | None:
        nonlocal calls
        calls += 1
        return None if calls <= limit else 60

    with patch(
        "meho_backplane.operations._pre_policy_audit.check_dispatch_rate_limit",
        side_effect=_fake_rate_limit,
    ):
        for i in range(4):
            _call_mcp_operation(
                client,
                op,
                connector_id=_CONNECTOR,
                op_id=f"stub.mcp.flood.{i}",
                params={},
            )
        for i in range(4):
            client.post(
                "/api/v1/operations/call",
                json={
                    "connector_id": _CONNECTOR,
                    "op_id": f"stub.rest.flood.{i}",
                    "params": {},
                },
            )

    rows = await _audit_rows()
    assert len(rows) == 2
    assert all(r.event_class == AuditEventClass.POLICY_DECISION for r in rows)
    assert all(r.policy_rule == "pre_policy:unknown_op" for r in rows)


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize("retired", [False, True], ids=["cutover-off", "cutover-on"])
async def test_blocked_caller_flood_suppresses_wrapper_policy_decision_rows(
    mcp_client: tuple[TestClient, Operator],
    monkeypatch: pytest.MonkeyPatch,
    retired: bool,
) -> None:
    """Over-limit blocked-caller floods write zero excess policy_decision/legacy_request rows."""
    from meho_backplane.connectors.schemas import OperationResult

    monkeypatch.setenv("DISPATCH_RATE_LIMIT_PER_MINUTE", "1")
    _configure_cutover(monkeypatch, retired)

    client, op = mcp_client
    calls = 0

    async def _fake_rate_limit(tenant_id: uuid.UUID, principal_sub: str, limit: int) -> int | None:
        nonlocal calls
        calls += 1
        return None if calls <= limit else 60

    blocked_result = OperationResult(
        op_id="stub.blocked",
        duration_ms=0.0,
        status="denied",
        error="Your login is blocked.",
        extras={"error_code": "principal_blocked"},
    )
    with (
        patch(
            "meho_backplane.operations._pre_policy_audit.check_dispatch_rate_limit",
            side_effect=_fake_rate_limit,
        ),
        patch(
            "meho_backplane.operations.dispatcher.new_call_refusal",
            new=AsyncMock(return_value=blocked_result),
        ),
    ):
        for i in range(3):
            _call_mcp_operation(
                client,
                op,
                connector_id=_CONNECTOR,
                op_id=f"stub.blocked.{i}",
                params={},
            )
        for i in range(3):
            client.post(
                "/api/v1/operations/call",
                json={
                    "connector_id": _CONNECTOR,
                    "op_id": f"stub.blocked.rest.{i}",
                    "params": {},
                },
            )

    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].event_class == AuditEventClass.POLICY_DECISION
    assert rows[0].policy_decision == "deny"
    assert rows[0].policy_rule == "pre_policy:principal_blocked"


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize(
    "bad_work_ref",
    ["ticket-\x00-bad", "w" * 3000],
    ids=["nul-work-ref", "oversized-work-ref"],
)
async def test_real_invalid_work_ref_stores_sanitized_refusal_and_preserves_caller_context(
    seeded_target: Target,
    bad_work_ref: str,
) -> None:
    """Real invalid work_ref triggers audit_row_invalid, commits a storable row, keeps context."""
    from meho_backplane.operations._audit import work_ref_var
    from meho_backplane.operations.audit_row_precheck import INDEX_TEXT_MAX_BYTES

    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    token = work_ref_var.set(bad_work_ref)
    try:
        res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={"count": 1},
        )
        assert res.status == "error"
        assert res.extras["error_code"] == "audit_row_invalid"
        assert res.audit_id is not None
        # Caller ambient context must remain unmodified.
        assert work_ref_var.get() == bad_work_ref
    finally:
        work_ref_var.reset(token)

    rows = await _audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.policy_decision == "deny"
    assert row.policy_rule == "pre_policy:audit_row_invalid"
    assert row.work_ref is not None
    assert "\x00" not in row.work_ref
    assert len(row.work_ref.encode("utf-8")) <= INDEX_TEXT_MAX_BYTES


@pytest.mark.usefixtures("stub_ops")
async def test_approval_storage_failure_with_rate_limit_one_still_commits_refusal_row(
    seeded_target: Target,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approval storage failure does not double-consume DISPATCH_RATE_LIMIT_PER_MINUTE=1."""
    monkeypatch.setenv("DISPATCH_RATE_LIMIT_PER_MINUTE", "1")
    get_settings.cache_clear()
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    calls = 0

    async def _strict_limit(tenant_id: uuid.UUID, principal_sub: str, limit: int) -> int | None:
        nonlocal calls
        calls += 1
        return None if calls <= limit else 60

    with (
        patch(
            "meho_backplane.operations.dispatch_limits.check_dispatch_rate_limit",
            side_effect=_strict_limit,
        ),
        patch(
            "meho_backplane.operations._dispatch.call_checks.check_dispatch_rate_limit",
            side_effect=_strict_limit,
        ),
        patch(
            "meho_backplane.operations._pre_policy_audit.check_dispatch_rate_limit",
            side_effect=_strict_limit,
        ),
        patch(
            "meho_backplane.operations.approval_queue.create_pending_request",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
    ):
        res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_APPROVAL,
            target=seeded_target,
            params={},
        )

    assert res.status == "denied"
    assert res.extras["reason_code"] == "approval_queue_unavailable"
    assert res.audit_id is not None
    assert calls == 1
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].policy_rule == "pre_policy:approval_queue_unavailable"


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize(
    ("conn_id", "op_id", "expected_code"),
    [
        (_CONNECTOR, "stub.bad\x00op", "unknown_op"),
        ("stub\x00conn-1.x", _OP_WITH_PARAM, "unknown_connector"),
    ],
    ids=["nul-op-id", "nul-connector-id"],
)
async def test_nul_identifiers_rejected_before_sql_lookup_and_audited(
    seeded_target: Target,
    conn_id: str,
    op_id: str,
    expected_code: str,
) -> None:
    """NUL-containing op_id/connector_id never reaches SQL descriptor lookup."""
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    with patch(
        "meho_backplane.operations._dispatch.find_operation.lookup_descriptor",
        new=AsyncMock(side_effect=AssertionError("SQL lookup must not run for NUL identifier")),
    ):
        res = await dispatch(
            operator=op,
            connector_id=conn_id,
            op_id=op_id,
            target=seeded_target,
            params={},
        )

    assert res.status == "error"
    assert res.extras["error_code"] == expected_code
    assert res.audit_id is not None
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].policy_decision == "deny"
    assert rows[0].policy_rule == f"pre_policy:{expected_code}"
    assert "\x00" not in rows[0].path
    assert "\x00" not in str(rows[0].payload)


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize(
    "separator",
    [" ", "\t", "\n", "\r\n", "\x00", "\x1b"],
    ids=["space", "tab", "newline", "crlf", "nul", "esc"],
)
async def test_secret_in_identifier_fields_is_redacted_in_refusal_audit_row(
    seeded_target: Target,
    separator: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Bearer/token secrets (including tab/newline/NUL/ESC) never leak in rows or logs."""
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    secret_token = "tok_canary_" + "identifier_secret_88776655443322"  # gitleaks:allow -- synthetic
    bearer = f"Bearer{separator}{secret_token}"

    res = await dispatch(
        operator=op,
        connector_id=f"bad-{bearer}-1.x",
        op_id=f"op.{bearer}",
        target=None,
        params={},
    )
    assert res.audit_id is not None

    # Also test target_raw with secret in target name via MCP call_operation
    from meho_backplane.operations.meta_tools import call_operation

    res_target = await call_operation(
        op,
        {
            "connector_id": _CONNECTOR,
            "op_id": _OP_WITH_PARAM,
            "target": f"tgt-{bearer}",
            "params": {"count": 1},
        },
    )
    assert res_target.get("audit_id") is not None

    rows = await _audit_rows()
    assert len(rows) == 2
    for row in rows:
        serialized = f"{row.path} {row.payload}"
        assert secret_token not in serialized
    captured = capfd.readouterr()
    assert secret_token not in captured.out
    assert secret_token not in captured.err


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize("approved", [False, True], ids=["direct", "approved-resume"])
async def test_malformed_operator_sub_uses_model_copy_and_commits_refusal_row(
    seeded_target: Target,
    approved: bool,
) -> None:
    """Real Pydantic Operator with NUL or oversized sub commits sanitized refusal row."""
    op = build_operator(TenantRole.OPERATOR, scopes=frozenset()).model_copy(
        update={"sub": "op\x00approver-" + ("x" * 3000)}
    )
    res = await dispatch(
        operator=op,
        connector_id=_CONNECTOR,
        op_id=_OP_WITH_PARAM,
        target=seeded_target,
        params={"count": 1},
        _approved=approved,
    )
    assert res.status == "error"
    assert res.extras["error_code"] == "audit_row_invalid"
    assert res.audit_id is not None

    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].policy_decision == "deny"
    assert rows[0].policy_rule == "pre_policy:audit_row_invalid"
    assert rows[0].operator_sub.startswith("invalid-id:sha256:")
    assert "\x00" not in rows[0].operator_sub


@pytest.mark.usefixtures("stub_ops")
async def test_invalid_principal_and_actor_ids_never_collide_with_valid_or_each_other(
    seeded_target: Target,
) -> None:
    """NUL-suffixed or distinct oversized principal/actor IDs keep distinct non-spoofing markers."""
    from meho_backplane.operations.secondary_target_policy import act_binding

    base_op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    # 1. Principal sub: 'alice\x00' must not collapse to 'alice'; oversized subs must differ.
    op_nul = base_op.model_copy(update={"sub": "alice\x00"})
    op_long_a = base_op.model_copy(update={"sub": ("a" * 3000) + "-1"})
    op_long_b = base_op.model_copy(update={"sub": ("a" * 3000) + "-2"})
    for bad_op in (op_nul, op_long_a, op_long_b):
        res = await dispatch(
            operator=bad_op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={"count": 1},
        )
        assert res.extras["error_code"] == "audit_row_invalid"
        assert res.audit_id is not None

    rows = await _audit_rows()
    assert len(rows) == 3
    subs = [r.operator_sub for r in rows]
    assert all(s.startswith("invalid-id:sha256:") for s in subs)
    assert "alice" not in subs
    assert len(set(subs)) == 3

    # 2. Actor sub: 'bob\x00' must NOT collapse to 'bob', and two oversized actors must differ.
    actor_ids: list[str | None] = []
    for bad_actor in ("bob\x00", ("b" * 3000) + "-1", ("b" * 3000) + "-2"):
        with act_binding(bad_actor):
            res = await dispatch(
                operator=base_op,
                connector_id=_CONNECTOR,
                op_id=_OP_WITH_PARAM,
                target=seeded_target,
                params={"count": 1},
            )
            assert res.extras["error_code"] == "audit_row_invalid"
            assert res.audit_id is not None

    all_rows = await _audit_rows()
    assert len(all_rows) == 6
    actor_ids = [r.actor_sub for r in all_rows[3:]]
    assert all(isinstance(a, str) and a.startswith("invalid-id:sha256:") for a in actor_ids)
    assert "bob" not in actor_ids
    assert len(set(actor_ids)) == 3


@pytest.mark.usefixtures("stub_ops")
async def test_unpaired_surrogate_identities_commit_refusal_rows_without_raising(
    seeded_target: Target,
) -> None:
    """Unpaired surrogates in principal sub, client_id, or actor_sub never crash refusal audit."""
    from meho_backplane.operations.secondary_target_policy import act_binding

    base_op = build_operator(TenantRole.OPERATOR, scopes=frozenset())

    op_surr_sub = base_op.model_copy(update={"sub": "alice-\ud800"})
    res1 = await dispatch(
        operator=op_surr_sub,
        connector_id=_CONNECTOR,
        op_id=_OP_WITH_PARAM,
        target=seeded_target,
        params={"count": 1},
    )
    assert res1.extras["error_code"] == "audit_row_invalid"
    assert res1.audit_id is not None

    op_surr_client = base_op.model_copy(update={"client_id": "cli-\ud800"})
    res2 = await dispatch(
        operator=op_surr_client,
        connector_id=_CONNECTOR,
        op_id="stub.does.not.exist",
        target=seeded_target,
        params={},
    )
    assert res2.extras["error_code"] == "unknown_op"
    assert res2.audit_id is not None

    with act_binding("actor-\ud800"):
        res3 = await dispatch(
            operator=base_op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={"count": 1},
        )
    assert res3.extras["error_code"] == "audit_row_invalid"
    assert res3.audit_id is not None

    rows = await _audit_rows()
    assert len(rows) == 3
    assert rows[0].operator_sub.startswith("invalid-id:sha256:")
    assert rows[2].actor_sub is not None and rows[2].actor_sub.startswith("invalid-id:sha256:")


@pytest.mark.usefixtures("stub_ops")
@pytest.mark.parametrize(
    "bad_target", ["bad\x00target", "bad\ud800target"], ids=["nul", "surrogate"]
)
async def test_malformed_target_name_rejected_before_sql_lookup_and_audited(
    bad_target: str,
) -> None:
    """Target names with NUL or unpaired surrogates never hit SQL and still commit a refusal row."""
    from meho_backplane.operations.meta_tools import call_operation

    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    with patch(
        "meho_backplane.operations.meta_tools.resolve_target",
        new=AsyncMock(side_effect=AssertionError("SQL resolve_target must not run")),
    ):
        res = await call_operation(
            op,
            {
                "connector_id": _CONNECTOR,
                "op_id": _OP_WITH_PARAM,
                "target": bad_target,
                "params": {"count": 1},
            },
        )
    assert res["status"] == "error"
    assert res["extras"]["error_code"] == "no_target"
    assert res.get("audit_id") is not None
    rows = await _audit_rows()
    assert len(rows) == 1
    assert rows[0].policy_decision == "deny"
    assert rows[0].policy_rule == "pre_policy:no_target"


@pytest.mark.usefixtures("stub_ops")
async def test_nested_child_refusal_does_not_overwrite_parent_request_receipt(
    seeded_target: Target,
) -> None:
    """A refused child dispatch inside a composite call never hijacks the parent receipt."""
    from meho_backplane.audit_cutover import (
        classified_record_id,
        close_classified_record_scope,
        open_classified_record_scope,
    )
    from meho_backplane.operations.composite import composite_depth_var

    op = build_operator(TenantRole.OPERATOR, scopes=frozenset())
    scope_token = open_classified_record_scope()
    try:
        # Nested child call refused before policy gate
        depth_token = composite_depth_var.set(1)
        try:
            child_res = await dispatch(
                operator=op,
                connector_id=_CONNECTOR,
                op_id="stub.does.not.exist",
                target=seeded_target,
                params={},
            )
        finally:
            composite_depth_var.reset(depth_token)
        assert child_res.audit_id is not None

        # Parent call executes and commits its own audit row
        parent_res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR,
            op_id=_OP_WITH_PARAM,
            target=seeded_target,
            params={"count": 1},
            _approved=True,
        )
        assert parent_res.status == "ok"
        assert parent_res.audit_id is not None
        assert classified_record_id(op.sub) == parent_res.audit_id
    finally:
        close_classified_record_scope(scope_token)
