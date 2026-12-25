# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests that an agent reads the result of its own approved async call via ``run_id`` (#7673).

Proves:
1. A waiting async call reports ``status="awaiting_approval"`` and
   ``extras.run_status="awaiting_approval"`` (never ``"succeeded"``).
2. After a person approves and the approved run finishes, polling the same
   ``run_id`` returns the redacted result (or stored ``handle``) without running
   the operation a second time, and writes an ``approval.result`` audit row.
3. Another caller or another tenant polling ``run_id`` is refused with
   ``unknown_run`` (-32602).
4. Pending, approved-running, rejected, expired, withdrawn, unreadable, and
   ``reveal_secret`` requests each return the right status and plain-word text.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditLog,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
)
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.operations.approval_parent_check import parent_check_value
from meho_backplane.operations.approval_queue import create_pending_request
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    client_with_operator,  # noqa: F401
    isolated_registry,  # noqa: F401
    post_mcp,
    required_settings_env,  # noqa: F401
)

_CONNECTOR = "topology-graph-1.x"
_OP = "topology.create_node"


def _call(client: TestClient, arguments: dict[str, Any], *, req_id: int = 1) -> Any:
    return post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": "call_operation", "arguments": arguments},
        },
    )


def _structured(response: Any, *, is_error: bool = False) -> dict[str, Any]:
    assert response.status_code == 200
    body = response.json()
    assert "error" not in body, body
    result = body["result"]
    assert result["isError"] is is_error, result
    structured: dict[str, Any] = json.loads(result["content"][0]["text"])
    assert structured == json.loads(result["content"][0]["text"])
    entry = mcp_registry.get_tool("call_operation")
    assert entry is not None
    jsonschema.validate(
        instance=structured,
        schema=entry[0].outputSchema,
        cls=jsonschema.Draft202012Validator,
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )
    return structured


async def _poll_until_parked(
    client: TestClient, run_id: str, *, connector_id: str = _CONNECTOR, op_id: str = _OP
) -> dict[str, Any]:
    for i in range(40):
        resp = _call(
            client,
            {"connector_id": connector_id, "op_id": op_id, "run_id": run_id},
            req_id=100 + i,
        )
        data = _structured(resp)
        if data["status"] == "awaiting_approval":
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("async call did not park for approval in time")


async def _insert_parked_run(
    *,
    request_id: uuid.UUID | None,
    tenant_id: uuid.UUID = OPERATOR_TENANT_ID,
    identity_sub: str = "op-test",
    connector_id: str = _CONNECTOR,
    op_id: str = _OP,
) -> uuid.UUID:
    now = datetime.now(UTC)
    extras: dict[str, Any] = {}
    if request_id is not None:
        extras["approval_request_id"] = str(request_id)
    parked = OperationResult(
        status="awaiting_approval",
        op_id=op_id,
        duration_ms=5.0,
        extras=extras,
    ).model_dump(mode="json")
    async with get_sessionmaker()() as session:
        run = OperationRun(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            identity_sub=identity_sub,
            origin=OperationRunOrigin.DIRECT.value,
            connector_id=connector_id,
            op_id=op_id,
            status=OperationRunStatus.SUCCEEDED.value,
            result=parked,
            started_at=now - timedelta(seconds=10),
            ended_at=now,
        )
        session.add(run)
        await session.commit()
        return run.id


async def _insert_approval_request(
    *,
    status: ApprovalRequestStatus,
    principal_sub: str = "op-test",
    tenant_id: uuid.UUID = OPERATOR_TENANT_ID,
    connector_id: str = _CONNECTOR,
    op_id: str = _OP,
    params: dict[str, Any] | None = None,
    reveal_secret: bool = False,
    resume_result: Any = None,
    resumed_at: datetime | None = None,
) -> uuid.UUID:
    req_params = params or {"node_id": "n-1"}
    owner = Operator(
        sub=principal_sub,
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        raw_jwt="test-jwt",
    )
    async with get_sessionmaker()() as session:
        req = await create_pending_request(
            session,
            operator=owner,
            connector_id=connector_id,
            op_id=op_id,
            target=None,
            params=req_params,
            params_hash="h" * 64,
        )
        req.status = status.value
        req.reveal_secret = reveal_secret
        req.resume_result = resume_result
        req.resumed_at = resumed_at
        if status != ApprovalRequestStatus.PENDING:
            req.decided_by_sub = "approver-admin"
            req.decided_at = datetime.now(UTC)
        await session.commit()
        return req.id


@pytest.mark.parametrize("client_with_operator", [TenantRole.TENANT_ADMIN], indirect=True)
async def test_async_parked_run_reads_approved_result_and_never_says_succeeded_while_waiting(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """Full lifecycle: async start -> waiting -> approved with output -> poll run_id."""
    client, _op = client_with_operator
    start = _structured(
        _call(
            client,
            {
                "connector_id": _CONNECTOR,
                "op_id": _OP,
                "async": True,
                "params": {
                    "kind": "service",
                    "name": "svc-approved-result",
                },
            },
            req_id=1,
        )
    )
    assert start["status"] == "pending"
    run_id = start["extras"]["run_id"]

    # Step 1: while waiting, run_status is awaiting_approval (never succeeded)
    waiting = await _poll_until_parked(client, run_id)
    assert waiting["status"] == "awaiting_approval"
    assert waiting["extras"]["run_status"] == "awaiting_approval"
    req_id = uuid.UUID(waiting["extras"]["approval_request_id"])

    # Step 2: simulate approval + completed run result stored on ApprovalRequest
    approved_envelope = OperationResult(
        status="ok",
        op_id=_OP,
        result={"stdout": ["line-1", "line-2"], "exit_code": 0},
        duration_ms=42.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, req_id)
        assert row is not None
        row.status = ApprovalRequestStatus.APPROVED.value
        row.decided_by_sub = "approver-admin"
        row.decided_at = datetime.now(UTC)
        row.resumed_at = datetime.now(UTC)
        row.resume_result = approved_envelope
        await session.commit()

    # Step 3: caller polls the same run_id -> receives approved result + handle support
    done = _structured(
        _call(
            client,
            {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": run_id},
            req_id=2,
        )
    )
    assert done["status"] == "ok"
    assert done["result"] == {"stdout": ["line-1", "line-2"], "exit_code": 0}
    assert done["extras"]["run_id"] == run_id
    assert done["extras"]["run_status"] == "succeeded"
    assert done["extras"]["approval_request_id"] == str(req_id)
    assert done["extras"]["result_state"] == "executed"

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == "approval.result")))
            .scalars()
            .all()
        )
        assert len(rows) >= 1


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_approved_run_preserves_result_handle_on_poll(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """Large approved outputs stored as a handle come back with their handle."""
    client, op = client_with_operator
    handle_id = str(uuid.uuid4())
    handle_payload = {
        "handle_id": handle_id,
        "summary_md": "500 rows",
        "schema_": {"stdout": "string"},
        "total_rows": 500,
        "ttl_seconds": 900,
    }
    envelope = OperationResult(
        status="ok",
        op_id=_OP,
        result=None,
        handle=handle_payload,
        duration_ms=10.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")
    req_id = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        resume_result=envelope,
        resumed_at=datetime.now(UTC),
    )
    run_id = await _insert_parked_run(
        request_id=req_id, tenant_id=op.tenant_id, identity_sub=op.sub
    )

    data = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(run_id)})
    )
    assert data["status"] == "ok"
    assert data["handle"]["handle_id"] == handle_id
    assert data["handle"]["total_rows"] == 500
    assert data["extras"]["run_status"] == "succeeded"


@pytest.mark.parametrize(
    ("req_status", "expected_code"),
    [
        (ApprovalRequestStatus.REJECTED, "approval_request_rejected"),
        (ApprovalRequestStatus.EXPIRED, "approval_request_expired"),
        (ApprovalRequestStatus.WITHDRAWN, "approval_request_withdrawn"),
    ],
)
@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_rejected_expired_withdrawn_states_return_plain_denied_via_run_id(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    req_status: ApprovalRequestStatus,
    expected_code: str,
) -> None:
    client, op = client_with_operator
    req_id = await _insert_approval_request(
        status=req_status, principal_sub=op.sub, tenant_id=op.tenant_id
    )
    run_id = await _insert_parked_run(
        request_id=req_id, tenant_id=op.tenant_id, identity_sub=op.sub
    )

    data = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(run_id)}),
        is_error=True,
    )
    assert data["status"] == "denied"
    assert data["extras"]["error_code"] == expected_code
    assert data["extras"]["run_status"] == "denied"
    assert data["extras"]["run_status"] != "succeeded"


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_approved_still_running_and_unreadable_result_states_via_run_id(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator

    # Approved, still running (no resume_result yet)
    running_req = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        resume_result=None,
    )
    running_run = await _insert_parked_run(
        request_id=running_req, tenant_id=op.tenant_id, identity_sub=op.sub
    )
    running = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(running_run)})
    )
    assert running["status"] == "pending"
    assert running["extras"]["run_status"] == "running"

    # Approved with corrupt resume_result -> fails closed as uncertain error
    bad_req = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        resume_result={"not": "an operation result"},
        resumed_at=datetime.now(UTC),
    )
    bad_run = await _insert_parked_run(
        request_id=bad_req, tenant_id=op.tenant_id, identity_sub=op.sub
    )
    bad = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(bad_run)}),
        is_error=True,
    )
    assert bad["status"] == "error"
    assert bad["extras"]["error_code"] == "approval_result_unreadable"
    assert bad["extras"]["run_status"] == "uncertain"
    assert bad["extras"]["retry"] is False


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_other_caller_and_other_tenant_cannot_read_approved_run_via_run_id(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator
    secret_marker = "CANARY_OTHER_CALLER_OUTPUT_991"
    envelope = OperationResult(
        status="ok",
        op_id=_OP,
        result={"output": secret_marker},
        duration_ms=5.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")

    # Another caller in the same tenant
    other_caller_req = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub="other-agent-sub",
        tenant_id=op.tenant_id,
        resume_result=envelope,
        resumed_at=datetime.now(UTC),
    )
    other_caller_run = await _insert_parked_run(
        request_id=other_caller_req,
        tenant_id=op.tenant_id,
        identity_sub="other-agent-sub",
    )
    resp_other_caller = _call(
        client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(other_caller_run)}
    )
    assert resp_other_caller.json()["error"]["code"] == -32602
    assert resp_other_caller.json()["error"]["data"]["reason"] == "unknown_run"
    assert secret_marker not in resp_other_caller.text

    # Another tenant with the same sub
    other_tenant = uuid.uuid4()
    other_tenant_req = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=other_tenant,
        resume_result=envelope,
        resumed_at=datetime.now(UTC),
    )
    other_tenant_run = await _insert_parked_run(
        request_id=other_tenant_req,
        tenant_id=other_tenant,
        identity_sub=op.sub,
    )
    resp_other_tenant = _call(
        client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(other_tenant_run)}
    )
    assert resp_other_tenant.json()["error"]["code"] == -32602
    assert resp_other_tenant.json()["error"]["data"]["reason"] == "unknown_run"
    assert secret_marker not in resp_other_tenant.text


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_reveal_secret_request_refused_and_missing_request_id_never_says_succeeded(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator
    canary_secret = "SUPER_SECRET_VALUE_773"
    envelope = OperationResult(
        status="ok",
        op_id=_OP,
        result={"value": canary_secret},
        duration_ms=5.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")

    reveal_req = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        params={"path": "tenants/a/db", "reveal_secret": True},
        reveal_secret=True,
        resume_result=envelope,
        resumed_at=datetime.now(UTC),
    )
    reveal_run = await _insert_parked_run(
        request_id=reveal_req, tenant_id=op.tenant_id, identity_sub=op.sub
    )
    resp = _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(reveal_run)})
    data = _structured(resp, is_error=True)
    assert data["status"] == "denied"
    assert data["extras"]["run_status"] == "denied"
    assert canary_secret not in resp.text

    # Parked run missing or malformed approval_request_id fails closed as unreadable/uncertain
    no_req_run = await _insert_parked_run(
        request_id=None, tenant_id=op.tenant_id, identity_sub=op.sub
    )
    no_req_data = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(no_req_run)}),
        is_error=True,
    )
    assert no_req_data["status"] == "error"
    assert no_req_data["extras"]["error_code"] == "approval_result_unreadable"
    assert no_req_data["extras"]["result_state"] == "uncertain"
    assert no_req_data["extras"]["retry"] is False
    assert no_req_data["extras"]["run_status"] == OperationRunStatus.UNCERTAIN

    # Malformed (non-UUID) approval_request_id also fails closed and writes an audit row
    now = datetime.now(UTC)
    bad_req_run_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            OperationRun(
                id=bad_req_run_id,
                tenant_id=op.tenant_id,
                identity_sub=op.sub,
                origin=OperationRunOrigin.DIRECT.value,
                connector_id=_CONNECTOR,
                op_id=_OP,
                status=OperationRunStatus.SUCCEEDED.value,
                result=OperationResult(
                    status="awaiting_approval",
                    op_id=_OP,
                    duration_ms=5.0,
                    extras={"approval_request_id": "not-a-valid-uuid"},
                ).model_dump(mode="json"),
                started_at=now - timedelta(seconds=10),
                ended_at=now,
            )
        )
        await session.commit()
    bad_req_data = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "run_id": str(bad_req_run_id)}),
        is_error=True,
    )
    assert bad_req_data["status"] == "error"
    assert bad_req_data["extras"]["error_code"] == "approval_result_unreadable"
    assert bad_req_data["extras"]["result_state"] == "uncertain"
    assert bad_req_data["extras"]["retry"] is False
    assert bad_req_data["extras"]["run_status"] == OperationRunStatus.UNCERTAIN
    async with get_sessionmaker()() as session:
        unreadable_audits = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.tenant_id == op.tenant_id,
                        AuditLog.path == "approval.status",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert any(
        a.payload.get("outcome") == "approval_result_unreadable"
        and a.payload.get("run_id") == str(bad_req_run_id)
        for a in unreadable_audits
    )


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_composite_step_approval_resolves_via_parent_run_id_and_rejects_mismatch(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """Multi-step composite run_id polling matches parked child step via resume_parent."""
    client, op = client_with_operator
    parent_op = "topology.deploy_stack"
    step_op = "topology.deploy_stack.step_create"
    resume_parent = {"op_id": parent_op, "params": {"stack": "edge-01"}}
    parent_hash = parent_check_value(resume_parent)
    assert parent_hash is not None

    # 1. Valid parked step bound to parent composite: pending -> approved result
    step_req_id = await _insert_approval_request(
        status=ApprovalRequestStatus.PENDING,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step_op,
    )
    async with get_sessionmaker()() as session:
        req = await session.get(ApprovalRequest, step_req_id)
        assert req is not None
        req.resume_parent = resume_parent
        req.resume_parent_params_hash = parent_hash
        await session.commit()

    run_id = await _insert_parked_run(
        request_id=step_req_id,
        tenant_id=op.tenant_id,
        identity_sub=op.sub,
        connector_id=_CONNECTOR,
        op_id=parent_op,
    )
    pending = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)})
    )
    assert pending["status"] == "awaiting_approval"
    assert pending["extras"]["run_status"] == "awaiting_approval"

    # Now approve and store the parent composite result
    composite_envelope = OperationResult(
        status="ok",
        op_id=parent_op,
        result={"stack": "edge-01", "deployed": True},
        duration_ms=42.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")
    async with get_sessionmaker()() as session:
        req = await session.get(ApprovalRequest, step_req_id)
        assert req is not None
        req.status = ApprovalRequestStatus.APPROVED.value
        req.resumed_at = datetime.now(UTC)
        req.resume_result = composite_envelope
        await session.commit()

    done = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)})
    )
    assert done["status"] == "ok"
    assert done["result"] == {"stack": "edge-01", "deployed": True}
    assert done["extras"]["run_status"] == OperationRunStatus.SUCCEEDED
    assert done["extras"]["result_state"] == "executed"

    # 2. Tampered step without resume_parent_params_hash fails closed (request_wrong_operation)
    tampered_req_id = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step_op,
        resume_result=composite_envelope,
        resumed_at=datetime.now(UTC),
    )
    async with get_sessionmaker()() as session:
        tampered = await session.get(ApprovalRequest, tampered_req_id)
        assert tampered is not None
        tampered.resume_parent = resume_parent
        tampered.resume_parent_params_hash = None
        await session.commit()
    tampered_run_id = await _insert_parked_run(
        request_id=tampered_req_id,
        tenant_id=op.tenant_id,
        identity_sub=op.sub,
        connector_id=_CONNECTOR,
        op_id=parent_op,
    )
    tampered_resp = _structured(
        _call(
            client,
            {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(tampered_run_id)},
        ),
        is_error=True,
    )
    assert tampered_resp["status"] == "denied"
    assert tampered_resp["extras"]["error_code"] == "request_wrong_operation"
    assert tampered_resp["extras"]["run_status"] == "denied"

    # 3. Step belonging to a DIFFERENT parent composite fails closed (request_wrong_operation)
    other_parent = {"op_id": "topology.other_stack", "params": {"stack": "other"}}
    other_req_id = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step_op,
        resume_result=composite_envelope,
        resumed_at=datetime.now(UTC),
    )
    async with get_sessionmaker()() as session:
        other_req = await session.get(ApprovalRequest, other_req_id)
        assert other_req is not None
        other_req.resume_parent = other_parent
        other_req.resume_parent_params_hash = parent_check_value(other_parent)
        await session.commit()
    other_run_id = await _insert_parked_run(
        request_id=other_req_id,
        tenant_id=op.tenant_id,
        identity_sub=op.sub,
        connector_id=_CONNECTOR,
        op_id=parent_op,
    )
    other_resp = _structured(
        _call(
            client,
            {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(other_run_id)},
        ),
        is_error=True,
    )
    assert other_resp["status"] == "denied"
    assert other_resp["extras"]["error_code"] == "request_wrong_operation"
    assert other_resp["extras"]["run_status"] == "denied"


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_chained_two_step_approval_follows_to_completion_rejection_and_rejects_cycles(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """Polling run_id follows A -> B across chained approvals and fails closed on cycles."""
    client, op = client_with_operator
    parent_op = "topology.deploy_stack"
    step1_op = "topology.deploy_stack.step_one"
    step2_op = "topology.deploy_stack.step_two"
    resume_parent = {"op_id": parent_op, "params": {"stack": "edge-02"}}
    parent_hash = parent_check_value(resume_parent)
    assert parent_hash is not None

    req_b_id = await _insert_approval_request(
        status=ApprovalRequestStatus.PENDING,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step2_op,
    )
    req_a_id = await _insert_approval_request(
        status=ApprovalRequestStatus.APPROVED,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step1_op,
        resumed_at=datetime.now(UTC),
        resume_result=OperationResult(
            status="awaiting_approval",
            op_id=parent_op,
            duration_ms=5.0,
            extras={"approval_request_id": str(req_b_id)},
        ).model_dump(mode="json"),
    )
    async with get_sessionmaker()() as session:
        for rid in (req_a_id, req_b_id):
            row = await session.get(ApprovalRequest, rid)
            assert row is not None
            row.resume_parent = resume_parent
            row.resume_parent_params_hash = parent_hash
        await session.commit()

    run_id = await _insert_parked_run(
        request_id=req_a_id,
        tenant_id=op.tenant_id,
        identity_sub=op.sub,
        connector_id=_CONNECTOR,
        op_id=parent_op,
    )

    # 1. A is approved and parked at B (pending): poll returns B's awaiting_approval
    waiting_b = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)})
    )
    assert waiting_b["status"] == "awaiting_approval"
    assert waiting_b["extras"]["run_status"] == "awaiting_approval"
    assert waiting_b["extras"]["approval_request_id"] == str(req_b_id)

    # 2. B is approved and completes: poll returns final ok result
    final_envelope = OperationResult(
        status="ok",
        op_id=parent_op,
        result={"stack": "edge-02", "stage": "complete"},
        duration_ms=25.0,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")
    async with get_sessionmaker()() as session:
        row_b = await session.get(ApprovalRequest, req_b_id)
        assert row_b is not None
        row_b.status = ApprovalRequestStatus.APPROVED.value
        row_b.resumed_at = datetime.now(UTC)
        row_b.resume_result = final_envelope
        await session.commit()

    done = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)})
    )
    assert done["status"] == "ok"
    assert done["result"] == {"stack": "edge-02", "stage": "complete"}
    assert done["extras"]["run_status"] == OperationRunStatus.SUCCEEDED
    assert done["extras"]["approval_request_id"] == str(req_b_id)

    # 3. B rejected / expired / withdrawn after A ran: must not say "Nothing ran" or invite retry
    for terminal_status, expected_code in (
        (ApprovalRequestStatus.REJECTED, "approval_request_rejected"),
        (ApprovalRequestStatus.EXPIRED, "approval_request_expired"),
        (ApprovalRequestStatus.WITHDRAWN, "approval_request_withdrawn"),
    ):
        async with get_sessionmaker()() as session:
            row_b = await session.get(ApprovalRequest, req_b_id)
            assert row_b is not None
            row_b.status = terminal_status.value
            row_b.resumed_at = None
            row_b.resume_result = None
            await session.commit()

        denied_later = _structured(
            _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)}),
            is_error=True,
        )
        assert denied_later["status"] == "denied"
        assert denied_later["extras"]["run_status"] == "denied"
        assert denied_later["extras"]["error_code"] == expected_code
        assert denied_later["extras"]["retry"] is False
        assert "Nothing ran." not in denied_later["error"]
        assert "Ask again" not in denied_later["error"]
        assert "earlier steps" in denied_later["error"]

    # 4. Cycle (A -> B -> A): fails closed as approval_result_unreadable / uncertain
    async with get_sessionmaker()() as session:
        row_b = await session.get(ApprovalRequest, req_b_id)
        assert row_b is not None
        row_b.status = ApprovalRequestStatus.APPROVED.value
        row_b.resumed_at = datetime.now(UTC)
        row_b.resume_result = OperationResult(
            status="awaiting_approval",
            op_id=parent_op,
            duration_ms=5.0,
            extras={"approval_request_id": str(req_a_id)},
        ).model_dump(mode="json")
        await session.commit()

    cycled = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)}),
        is_error=True,
    )
    assert cycled["status"] == "error"
    assert cycled["extras"]["error_code"] == "approval_result_unreadable"
    assert cycled["extras"]["result_state"] == "uncertain"
    assert cycled["extras"]["retry"] is False
    assert cycled["extras"]["run_status"] == OperationRunStatus.UNCERTAIN

    # 5. Missing next approval_request_id in approved awaiting_approval resume_result fails closed
    async with get_sessionmaker()() as session:
        row_b = await session.get(ApprovalRequest, req_b_id)
        assert row_b is not None
        row_b.resume_result = OperationResult(
            status="awaiting_approval",
            op_id=parent_op,
            duration_ms=5.0,
            extras={},
        ).model_dump(mode="json")
        await session.commit()

    missing_next = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)}),
        is_error=True,
    )
    assert missing_next["status"] == "error"
    assert missing_next["extras"]["error_code"] == "approval_result_unreadable"
    assert missing_next["extras"]["result_state"] == "uncertain"
    assert missing_next["extras"]["retry"] is False
    assert missing_next["extras"]["run_status"] == OperationRunStatus.UNCERTAIN


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize(
    ("terminal_status", "expected_code"),
    [
        (ApprovalRequestStatus.REJECTED, "approval_request_rejected"),
        (ApprovalRequestStatus.EXPIRED, "approval_request_expired"),
        (ApprovalRequestStatus.WITHDRAWN, "approval_request_withdrawn"),
    ],
)
async def test_first_composite_step_denial_warns_prior_steps_and_sets_retry_false(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    terminal_status: ApprovalRequestStatus,
    expected_code: str,
) -> None:
    """Denying a composite's first waiting step warns about earlier steps and sets retry=False."""
    client, op = client_with_operator
    parent_op = "topology.deploy_stack"
    step_op = "topology.deploy_stack.step_credential"
    resume_parent = {"op_id": parent_op, "params": {"stack": "edge-02"}}
    parent_hash = parent_check_value(resume_parent)
    assert parent_hash is not None

    first_req_id = await _insert_approval_request(
        status=terminal_status,
        principal_sub=op.sub,
        tenant_id=op.tenant_id,
        connector_id=_CONNECTOR,
        op_id=step_op,
    )
    async with get_sessionmaker()() as session:
        req = await session.get(ApprovalRequest, first_req_id)
        assert req is not None
        req.resume_parent = resume_parent
        req.resume_parent_params_hash = parent_hash
        await session.commit()

    run_id = await _insert_parked_run(
        request_id=first_req_id,
        tenant_id=op.tenant_id,
        identity_sub=op.sub,
        connector_id=_CONNECTOR,
        op_id=parent_op,
    )
    resp = _structured(
        _call(client, {"connector_id": _CONNECTOR, "op_id": parent_op, "run_id": str(run_id)}),
        is_error=True,
    )
    assert resp["status"] == "denied"
    assert resp["extras"]["run_status"] == "denied"
    assert resp["extras"]["error_code"] == expected_code
    assert resp["extras"]["retry"] is False
    assert "Nothing ran." not in resp["error"]
    assert "Ask again" not in resp["error"]
    assert "earlier steps" in resp["error"]
