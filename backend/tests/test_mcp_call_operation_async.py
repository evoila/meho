# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Background calls over MCP: ``call_operation`` starts, ``check_operation_run`` reads (#3695).

``call_operation`` with ``async: true`` starts the call in the background
(the same ``operation_run`` runner as ``POST /api/v1/operations/call`` with
``async: true``) and answers at once with ``status="pending"`` and
``extras.run_id``. ``check_operation_run`` with that ``run_id`` reads the
run back. Every answer must still match the tool's declared ``outputSchema``.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane import answer_limits
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import (
    FetchMore,
    FetchMoreDrillIn,
    FetchMoreNativePagination,
    OperationResult,
    ResultHandle,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationRun, OperationRunOrigin, OperationRunStatus
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.operations.delivery_budget import measure_delivered_wire_bytes
from meho_backplane.operations.operation_run_reaper import OPERATION_RUN_REAPER_UNCERTAIN_REASON
from meho_backplane.operations.operation_run_service import (
    MAX_RUN_WAIT_SECONDS,
    OperationRunService,
)
from meho_backplane.operations.uncertain_outcome import UNCERTAIN_ADVICE
from meho_backplane.settings import get_settings
from tests._time_limits import coverage_time_limit
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    client_with_operator,  # noqa: F401 -- pytest-discovered fixture
    isolated_registry,  # noqa: F401 -- pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 -- pytest-discovered autouse fixture
)

_CONNECTOR = "topology-graph-1.x"
_OP = "topology.create_node"


def _call(
    client: TestClient,
    arguments: dict[str, Any],
    *,
    req_id: int = 1,
    tool: str = "call_operation",
) -> Any:
    return post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )


def _check(client: TestClient, run_id: object, *, req_id: int = 1, **more: Any) -> Any:
    """Read a run with ``check_operation_run``."""
    return _call(client, {"run_id": str(run_id), **more}, req_id=req_id, tool="check_operation_run")


def _structured(
    response: Any, *, is_error: bool = False, tool: str = "check_operation_run"
) -> dict[str, Any]:
    """Return the structured result and check it against the outputSchema of *tool*.

    ``is_error`` is the expected MCP ``isError`` flag. It follows the
    envelope ``status`` (#3675): a failed run answers ``status="error"``,
    so the flag is true; a pending, running or finished run keeps it false.
    """
    assert response.status_code == 200
    body = response.json()
    assert "error" not in body, body
    result = body["result"]
    assert result["isError"] is is_error, result
    structured: dict[str, Any] = json.loads(result["content"][0]["text"])
    assert structured == json.loads(result["content"][0]["text"])
    entry = mcp_registry.get_tool(tool)
    assert entry is not None
    jsonschema.validate(
        instance=structured,
        schema=entry[0].outputSchema,
        cls=jsonschema.Draft202012Validator,
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )
    return structured


def _invalid_params_reason(response: Any) -> str:
    body = response.json()
    assert body["error"]["code"] == -32602, body
    reason: str = body["error"]["data"]["reason"]
    return reason


async def _insert_run(
    *,
    status: OperationRunStatus,
    op_id: str = _OP,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    tenant_id: uuid.UUID = OPERATOR_TENANT_ID,
    identity_sub: str = "op-test",
) -> uuid.UUID:
    now = datetime.now(UTC)
    ended = status in (
        OperationRunStatus.FAILED,
        OperationRunStatus.SUCCEEDED,
        OperationRunStatus.UNCERTAIN,
    )
    async with get_sessionmaker()() as session:
        run = OperationRun(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            identity_sub=identity_sub,
            origin=OperationRunOrigin.DIRECT.value,
            connector_id=_CONNECTOR,
            op_id=op_id,
            status=status.value,
            error=error,
            result=result,
            started_at=now - timedelta(minutes=5),
            ended_at=now if ended else None,
        )
        session.add(run)
        await session.commit()
        return run.id


@pytest.mark.parametrize("client_with_operator", [TenantRole.TENANT_ADMIN], indirect=True)
async def test_async_call_returns_pending_then_the_stored_result(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """Start a real governed write in async mode, then read its result by run_id.

    The write has the approval mark, so the run ends with the stored
    waiting answer: the call waits for approval.
    """
    client, _op = client_with_operator
    base = {"connector_id": _CONNECTOR, "op_id": _OP}
    started = _structured(
        _call(
            client,
            {**base, "params": {"kind": "vault-role", "name": "async-node"}, "async": True},
        ),
        tool="call_operation",
    )
    assert started["status"] == "pending"
    assert started["audit_id"] is None
    run_id = started["extras"]["run_id"]
    assert uuid.UUID(run_id)
    assert started["extras"]["async"] is True
    assert "`check_operation_run` with this `run_id`" in started["extras"]["next_step"]

    final: dict[str, Any] = {}
    for attempt in range(100):
        final = _structured(_check(client, run_id, req_id=attempt + 2))
        if final["status"] not in ("pending", "running"):
            break
        await asyncio.sleep(0.05)

    assert final["status"] == "awaiting_approval", final
    assert uuid.UUID(final["extras"]["approval_request_id"])
    assert uuid.UUID(final["audit_id"])
    assert final["extras"]["run_id"] == run_id
    assert final["extras"]["run_status"] == "awaiting_approval"


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_running_run_reports_running_with_start_time(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    run_id = await _insert_run(status=OperationRunStatus.RUNNING)
    payload = _structured(_check(client, run_id))
    assert payload["status"] == "running"
    assert payload["extras"]["started_at"] is not None
    assert payload["duration_ms"] >= 5 * 60 * 1000 - 1000
    assert "next_step" in payload["extras"]


def _stored_ok_result_just_under_the_ceiling(limit: int) -> dict[str, Any]:
    """Return a stored ``ok`` result that fits *limit* with less than 100 bytes to spare.

    This is what the background runner stores: a result that already passed
    the wire ceiling when the call finished. The run details the poll adds
    are bigger than the room left, so the poll answer would break the limit
    if it were not checked again.
    """
    audit_id = uuid.uuid4()

    def _dump(padding: int) -> dict[str, Any]:
        return OperationResult(
            status="ok",
            op_id=_OP,
            result={"blob": "x" * padding},
            duration_ms=12.5,
            audit_id=audit_id,
        ).model_dump(mode="json")

    # Every padding byte goes on the wire twice: once in the text block and
    # once in the structured block.
    padding = (limit - measure_delivered_wire_bytes(_dump(0))) // 2
    stored = _dump(padding)
    size = measure_delivered_wire_bytes(stored)
    assert limit - 100 < size <= limit, size
    return stored


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_finished_run_near_the_ceiling_stays_within_the_limit(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """The run details the poll adds must not push the answer over the wire limit."""
    client, _op = client_with_operator
    limit = answer_limits.COMPLETE_ANSWER_WIRE_BYTES
    stored = _stored_ok_result_just_under_the_ceiling(limit)
    run_id = await _insert_run(status=OperationRunStatus.SUCCEEDED, result=stored)

    payload = _structured(_check(client, run_id))

    assert measure_delivered_wire_bytes(payload) <= limit
    assert payload["status"] == "ok"
    assert payload["audit_id"] == stored["audit_id"]
    assert payload["delivery"] == "unavailable"
    assert payload["result"] is None
    assert payload["extras"]["retry"] is False
    assert payload["extras"]["delivery_max_bytes"] == limit
    assert payload["extras"]["delivered_bytes"] > limit


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_finished_run_over_the_ceiling_keeps_its_readable_handle(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """A stored list with a readable handle: the check says ``partial`` and sends the handle."""
    client, _op = client_with_operator
    limit = answer_limits.COMPLETE_ANSWER_WIRE_BYTES
    handle = ResultHandle(
        handle_id=uuid.uuid4(),
        summary_md="500 rows",
        schema_={"type": "array"},
        total_rows=500,
        sample_rows=[{"name": "node-1"}],
        ttl_seconds=900,
        fetch_more=FetchMore(
            drill_in=FetchMoreDrillIn(
                available=True,
                rationale="Call result_query with the handle id.",
                mcp_tool="result_query",
                example_call={"tool": "result_query", "args": {"offset": 0, "limit": 50}},
            ),
            native_pagination=FetchMoreNativePagination(
                available=False, rationale="op has no pagination hint"
            ),
        ),
    )
    stored = OperationResult(
        status="ok",
        op_id=_OP,
        result={"blob": "x" * limit},
        duration_ms=12.5,
        handle=handle,
        audit_id=uuid.uuid4(),
    ).model_dump(mode="json")
    run_id = await _insert_run(status=OperationRunStatus.SUCCEEDED, result=stored)

    payload = _structured(_check(client, run_id))

    assert payload["status"] == "ok"
    assert payload["delivery"] == "partial"
    assert payload["handle"]["handle_id"] == str(handle.handle_id)
    assert payload["handle"]["total_rows"] == 500
    assert payload["audit_id"] == stored["audit_id"]
    assert payload["result"] is None
    assert payload["extras"]["retry"] is False
    assert "result_query" in payload["extras"]["remediation"]
    assert measure_delivered_wire_bytes(payload) <= limit


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_finished_run_with_room_keeps_its_result_and_run_details(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    stored = OperationResult(
        status="ok",
        op_id=_OP,
        result={"node": "small"},
        duration_ms=1.0,
        audit_id=uuid.uuid4(),
        extras={"from_call": True},
    ).model_dump(mode="json")
    run_id = await _insert_run(status=OperationRunStatus.SUCCEEDED, result=stored)

    payload = _structured(_check(client, run_id))

    assert payload["status"] == "ok"
    assert payload["result"] == {"node": "small"}
    assert payload["audit_id"] == stored["audit_id"]
    assert payload["delivery"] is None
    assert payload["extras"]["from_call"] is True
    assert payload["extras"]["run_id"] == str(run_id)
    assert payload["extras"]["run_status"] == OperationRunStatus.SUCCEEDED.value
    assert payload["extras"]["ended_at"] is not None


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_failed_run_reports_an_error(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    run_id = await _insert_run(status=OperationRunStatus.FAILED, error="worker lost its lease")
    payload = _structured(
        _check(client, run_id),
        is_error=True,
    )
    assert payload["status"] == "error"
    assert payload["extras"]["error_code"] == "run_failed"
    assert "worker lost its lease" in payload["error"]


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_uncertain_run_says_do_not_run_it_again(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """A reaped run of a change answers ``uncertain`` with the target-check advice (#5025)."""
    client, _op = client_with_operator
    run_id = await _insert_run(
        status=OperationRunStatus.UNCERTAIN, error=OPERATION_RUN_REAPER_UNCERTAIN_REASON
    )
    payload = _structured(
        _check(client, run_id),
        is_error=True,
    )
    assert payload["status"] == "error"
    assert payload["error"].startswith("run_uncertain: ")
    assert UNCERTAIN_ADVICE in payload["error"]
    assert "start it again" not in payload["error"]
    extras = payload["extras"]
    assert extras["error_code"] == "run_uncertain"
    assert extras["execution_outcome"] == "uncertain"
    assert extras["retry"] is False
    assert extras["remediation"] == UNCERTAIN_ADVICE
    assert extras["run_status"] == "uncertain"
    assert extras["ended_at"] is not None


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_unknown_or_foreign_run_is_unknown_run(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """No such run, the same login in a 2nd tenant, or another person: one answer for all."""
    client, operator = client_with_operator
    secret = {"status": "ok", "op_id": _OP, "result": {"secret": "fake-value"}}
    foreign_run = await _insert_run(
        status=OperationRunStatus.SUCCEEDED,
        tenant_id=uuid.uuid4(),
        identity_sub=operator.sub,
        result=secret,
    )
    other_person_run = await _insert_run(
        status=OperationRunStatus.SUCCEEDED,
        identity_sub="someone-else",
        result=secret,
    )

    for run_id in (uuid.uuid4(), foreign_run, other_person_run):
        response = _check(client, run_id)
        assert _invalid_params_reason(response) == "unknown_run"
        assert "fake-value" not in response.text
        assert _OP not in response.text


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"run_id": ""},
        {"run_id": None},
        {"run_id": 7},
        {"run_id": "not-a-uuid"},
        {"wait_seconds": 5},
        {"run_id": str(uuid.uuid4()), "op_id": _OP},
    ],
)
def test_bad_input_of_a_check_is_refused(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    arguments: dict[str, Any],
) -> None:
    client, _op = client_with_operator
    body = _call(client, arguments, tool="check_operation_run").json()
    assert body["error"]["code"] == -32602, body
    assert "inputSchema" in body["error"]["message"]


@pytest.mark.parametrize("client_with_operator", [TenantRole.READ_ONLY], indirect=True)
async def test_a_reader_reads_the_run_it_started(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """A Reader may start a read in the background, so it may also check it."""
    client, operator = client_with_operator
    run_id = await _insert_run(status=OperationRunStatus.RUNNING, identity_sub=operator.sub)
    assert _structured(_check(client, run_id))["status"] == "running"


async def _insert_request(*, sub: str, tenant_id: uuid.UUID = OPERATOR_TENANT_ID) -> uuid.UUID:
    """A waiting approval request of *sub* in *tenant_id*."""
    from meho_backplane.operations._validate import compute_params_hash
    from meho_backplane.operations.approval_queue import create_pending_request

    params = {"name": "node-a"}
    caller = Operator(
        sub=sub,
        name="Caller",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    async with get_sessionmaker()() as session:
        request = await create_pending_request(
            session,
            operator=caller,
            connector_id=_CONNECTOR,
            op_id=_OP,
            target=None,
            params=params,
            params_hash=compute_params_hash(params),
        )
        await session.commit()
        return request.id


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_own_approval_request_id_as_run_id_names_the_way_to_read_it(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent sent its approval request id as ``run_id`` (#7623): the answer names the read."""
    monkeypatch.setenv("MCP_OWN_REQUEST_STATUS", "false")
    get_settings.cache_clear()
    client, operator = client_with_operator
    request_id = await _insert_request(sub=operator.sub)

    response = _check(client, request_id)

    assert _invalid_params_reason(response) == "run_id_is_approval_request"
    message = response.json()["error"]["message"]
    assert "is the id of your approval request, not of an async run" in message
    assert "call `call_operation`" in message
    assert f"`approval_request_id: {request_id}`" in message


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_other_persons_or_tenants_request_id_as_run_id_is_unknown_run(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    """A request of another person, or of the same login name in a 2nd tenant, tells nothing."""
    client, operator = client_with_operator
    other_person = await _insert_request(sub="someone-else")
    other_tenant = await _insert_request(sub=operator.sub, tenant_id=uuid.uuid4())

    for request_id in (other_person, other_tenant):
        response = _check(client, request_id)
        assert _invalid_params_reason(response) == "unknown_run"
        assert "approval request" not in response.json()["error"]["message"]


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize(
    "extra",
    [
        {"run_id": str(uuid.uuid4())},
        {"wait_seconds": 5},
        {"async": True, "run_id": str(uuid.uuid4()), "wait_seconds": 5},
    ],
)
async def test_call_operation_refuses_the_check_inputs_and_names_the_tool(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    extra: dict[str, Any],
) -> None:
    """A client with an old tool list starts nothing and learns which tool to call."""
    client, _op = client_with_operator
    response = _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "params": {}, **extra})
    body = response.json()
    assert body["error"]["code"] == -32602, body
    message = body["error"]["message"]
    assert "Nothing ran." in message
    assert "`check_operation_run` with only `run_id`" in message
    assert str(extra.get("run_id", "no-id")) not in message
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(OperationRun))).scalars().all() == []


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
def test_other_unknown_inputs_get_no_pointer_to_the_check_tool(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    response = _call(client, {"connector_id": _CONNECTOR, "op_id": _OP, "made_up": 1})
    message = response.json()["error"]["message"]
    assert "inputSchema" in message
    assert "check_operation_run" not in message


def test_each_tool_declares_only_the_inputs_of_its_own_job() -> None:
    """``call_operation`` starts; ``check_operation_run`` checks. No input is on both."""
    call = mcp_registry.get_tool("call_operation")
    check = mcp_registry.get_tool("check_operation_run")
    assert call is not None
    assert check is not None
    call_schema, check_schema = call[0].inputSchema, check[0].inputSchema
    assert call_schema["properties"]["async"]["type"] == "boolean"
    assert call_schema["required"] == ["connector_id", "op_id"]
    assert set(check_schema["properties"]) == {"run_id", "wait_seconds"}
    assert not set(call_schema["properties"]) & set(check_schema["properties"])
    assert check_schema["required"] == ["run_id"]
    assert check_schema["additionalProperties"] is False
    assert check_schema["properties"]["run_id"]["format"] == "uuid"
    wait = check_schema["properties"]["wait_seconds"]
    assert wait["type"] == "integer"
    assert wait["minimum"] == 0
    assert wait["maximum"] == MAX_RUN_WAIT_SECONDS


# ---------------------------------------------------------------------------
# wait_seconds -- a check that waits for the run to end (#5264)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_with_operator", [TenantRole.TENANT_ADMIN], indirect=True)
def test_one_waiting_check_gets_the_result_of_a_run_that_ends_during_the_wait(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start a real governed write, then one check with ``wait_seconds`` gets its result.

    The write has the approval mark, so the result is the stored waiting answer.
    """
    # A large recheck interval: only the end of the local task can wake the wait.
    monkeypatch.setattr(OperationRunService, "wait_recheck_seconds", 30.0)
    client, _op = client_with_operator
    base = {"connector_id": _CONNECTOR, "op_id": _OP}
    started = _structured(
        _call(
            client, {**base, "params": {"kind": "vault-role", "name": "wait-node"}, "async": True}
        ),
        tool="call_operation",
    )
    run_id = started["extras"]["run_id"]

    before = time.monotonic()
    final = _structured(_check(client, run_id, wait_seconds=20, req_id=2))

    assert final["status"] == "awaiting_approval", final
    assert uuid.UUID(final["extras"]["approval_request_id"])
    assert uuid.UUID(final["audit_id"])
    assert final["extras"]["run_status"] == "awaiting_approval"
    assert time.monotonic() - before < coverage_time_limit(15)


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_waiting_check_answers_running_when_the_time_is_up(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(OperationRunService, "wait_recheck_seconds", 0.2)
    client, _op = client_with_operator
    run_id = await _insert_run(status=OperationRunStatus.RUNNING)

    before = time.monotonic()
    payload = _structured(_check(client, run_id, wait_seconds=1))
    assert payload["status"] == "running"
    assert "next_step" in payload["extras"]
    assert time.monotonic() - before >= 1


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize("wait_seconds", [0, None])
async def test_no_wait_answers_at_once(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    wait_seconds: int | None,
) -> None:
    """``wait_seconds`` 0 or not sent: one read, no pause, as before."""

    async def no_wait(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a check without wait_seconds must not wait")

    monkeypatch.setattr(OperationRunService, "wait_until_done", no_wait)
    client, _op = client_with_operator
    run_id = await _insert_run(status=OperationRunStatus.RUNNING)
    more = {} if wait_seconds is None else {"wait_seconds": wait_seconds}
    assert _structured(_check(client, run_id, **more))["status"] == "running"


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize("bad", [MAX_RUN_WAIT_SECONDS + 1, -1, 1.5, "10", True])
def test_bad_wait_seconds_is_refused(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    bad: Any,
) -> None:
    client, _op = client_with_operator
    response = _check(client, uuid.uuid4(), wait_seconds=bad)
    body = response.json()
    assert body["error"]["code"] == -32602, body
    assert "inputSchema" in body["error"]["message"]


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
def test_wait_seconds_above_the_limit_names_the_limit(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    refused = MAX_RUN_WAIT_SECONDS + 1
    response = _check(client, uuid.uuid4(), wait_seconds=refused)
    body = response.json()
    assert body["error"]["code"] == -32602, body
    message = body["error"]["message"]
    assert "wait_seconds" in message
    assert f"<= {MAX_RUN_WAIT_SECONDS}" in message
    assert "(maximum)" in message
    assert str(refused) not in message


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
async def test_wrong_run_is_refused_before_any_wait(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_wait(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a wrong run_id must be refused before the wait")

    monkeypatch.setattr(OperationRunService, "wait_until_done", no_wait)
    client, _op = client_with_operator
    other_person_run = await _insert_run(
        status=OperationRunStatus.RUNNING, identity_sub="someone-else"
    )
    response = _check(client, other_person_run, wait_seconds=10)
    assert _invalid_params_reason(response) == "unknown_run"
