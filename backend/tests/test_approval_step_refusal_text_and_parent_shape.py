# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A refused step says that only the remaining steps did not run; a bad parent never runs.

A step of a multi-step operation that waits for approval stores its parent
operation and a check value over it. When the step is refused before it
runs (``approval_resume_params_unavailable``):

* the reason says that this step and the steps after it did not run, and
  asks to check the earlier steps before the operation starts again; the
  console says the same; a single call keeps its own reason;
* a parent with no text ``op_id`` or no ``params`` map is refused through
  the same audited refusal, also when its check value matches, and the run
  ends as failed instead of staying started;
* a request that keeps a check value but lost its parent is refused on its
  run and on a re-run;
* the agent's own waiter refuses a store copy with no parent for a row that
  names one;
* the log line of a refusal holds no stored parent value.

Each test runs the real path (dispatch, wait, approve, run) against a
stand-in operation with made-up values.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from meho_backplane.broadcast import reset_broadcast_client_for_testing
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._errors.approval import (
    PARAMS_UNAVAILABLE_REASON,
    STEP_PARAMS_UNAVAILABLE_REASON,
    result_resume_params_unavailable,
)
from meho_backplane.operations.approval_parent_check import parent_check_value
from meho_backplane.operations.approval_queue import (
    approval_result_state,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.approval_rerun import (
    RerunNeedsNewApprovalError,
    RerunRefusal,
    rerun_failed_request,
)
from meho_backplane.settings import get_settings

from . import _approval_secret_dispatch_helpers as d
from . import _composite_wait_audit_helpers as h

pytestmark = pytest.mark.asyncio

_PARENT: dict[str, Any] = {"vm": "vm-1", "size": 2}
_SECRET_PARENT: dict[str, Any] = {"vm": "vm-1", "admin_password": "made-up-pw-value"}
_UNAVAILABLE = "approval_resume_params_unavailable"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BROADCAST_REDIS_URL", "redis://broadcast.test:6379")
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()
    reset_dispatcher_caches()
    clear_registry()
    d.received.clear()
    yield
    d.received.clear()
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()


@pytest.fixture
async def ops() -> AsyncIterator[AsyncSession]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = h.EMBEDDING
    embedding.encode.return_value = [h.EMBEDDING]
    embedding.dimension = 384
    await h.register_child(embedding)
    await d.register_note_op(embedding)
    async with get_sessionmaker()() as session:
        await h.register_composite(
            session,
            d.PARENT_OP_ID,
            "parent_with_secret_composite",
            module="tests._approval_secret_dispatch_helpers",
        )
        yield session


async def _step_waits(parent_params: dict[str, Any]) -> ApprovalRequest:
    """Run the parent operation until its step waits; return the approved step request."""
    result = await dispatch(
        operator=h.operator(),
        connector_id=h.CONNECTOR_ID,
        op_id=d.PARENT_OP_ID,
        target=None,
        params=parent_params,
    )
    assert result.status == "awaiting_approval", result.error
    return await h.approve(UUID(result.extras["approval_request_id"]))


async def _set_row(request_id: UUID, **values: Any) -> ApprovalRequest:
    async with get_sessionmaker()() as s:
        await s.execute(
            update(ApprovalRequest).where(ApprovalRequest.id == request_id).values(**values)
        )
        await s.commit()
    return await h.request(request_id)


async def _run(request: ApprovalRequest) -> OperationResult:
    result: OperationResult = await resume_dispatch_after_approval(
        operator=h.operator(sub="op-approver"), request=request, params=None
    )
    return result


async def _assert_refused(result: OperationResult, request_id: UUID) -> None:
    assert result.status == "denied", result
    assert (result.extras or {})["error_code"] == _UNAVAILABLE
    assert len(d.received) == 1, "the parent operation never runs again"
    assert approval_result_state(await h.request(request_id)) == "failed"
    refusals = [
        row
        for row in await h.rows("approval.resume")
        if row.payload.get("result_status") == _UNAVAILABLE
    ]
    assert len(refusals) == 1
    assert result.audit_id == refusals[0].id


async def _damaged_parent(request: ApprovalRequest, parent: dict[str, Any]) -> ApprovalRequest:
    """Store *parent* with a check value that matches it."""
    return await _set_row(
        request.id, resume_parent=parent, resume_parent_params_hash=parent_check_value(parent)
    )


# ---------------------------------------------------------------------------
# The text of a refused step
# ---------------------------------------------------------------------------


async def test_a_refused_step_says_the_remaining_steps_did_not_run(ops: AsyncSession) -> None:
    from meho_backplane.ui.routes.approvals.render import _project_run

    request = await _step_waits(_PARENT)
    request = await _set_row(request.id, resume_parent_params_hash=None)

    result = await _run(request)

    await _assert_refused(result, request.id)
    assert (result.extras or {})["reason"] == STEP_PARAMS_UNAVAILABLE_REASON
    assert "This step and the steps after it did not run" in (result.error or "")
    assert "The operation did not run" not in (result.error or "")
    outcome = _project_run(await h.request(request.id))["outcome"]
    assert outcome["refused_message"] == STEP_PARAMS_UNAVAILABLE_REASON


def test_a_single_call_keeps_its_own_reason() -> None:
    result = result_resume_params_unavailable("widget.read", approval_request_id=uuid.uuid4())

    assert (result.extras or {})["reason"] == PARAMS_UNAVAILABLE_REASON
    assert (result.extras or {})["error_code"] == _UNAVAILABLE


# ---------------------------------------------------------------------------
# A parent that MEHO cannot run with
# ---------------------------------------------------------------------------


async def test_a_parent_whose_op_id_was_swapped_never_runs(ops: AsyncSession) -> None:
    request = await _step_waits(_PARENT)
    assert request.resume_parent is not None
    request = await _set_row(
        request.id, resume_parent={**request.resume_parent, "op_id": "widget.other.parent"}
    )

    await _assert_refused(await _run(request), request.id)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"op_id": None}, id="no-op-id"),
        pytest.param({"op_id": {"name": d.PARENT_OP_ID}}, id="op-id-a-map"),
        pytest.param({"op_id": 7}, id="op-id-a-number"),
        pytest.param({"op_id": ""}, id="op-id-empty"),
        pytest.param({"op_id": "   "}, id="op-id-blank"),
        pytest.param({"params": None}, id="no-params"),
        pytest.param({"params": ["vm-1"]}, id="params-a-list"),
    ],
)
async def test_a_parent_of_the_wrong_shape_is_refused_and_ended_even_with_a_matching_value(
    ops: AsyncSession, change: dict[str, Any]
) -> None:
    request = await _step_waits(_PARENT)
    assert request.resume_parent is not None
    parent = {**request.resume_parent, **change}
    parent = {key: value for key, value in parent.items() if change.get(key, "") is not None}
    request = await _damaged_parent(request, parent)

    await _assert_refused(await _run(request), request.id)


@pytest.mark.parametrize(
    "parent",
    [
        pytest.param([], id="a-list"),
        pytest.param("bad", id="a-text"),
        pytest.param(7, id="a-number"),
    ],
)
async def test_a_parent_that_is_not_a_map_is_refused_and_ended(
    ops: AsyncSession, parent: Any
) -> None:
    request = await _step_waits(_PARENT)
    request = await _damaged_parent(request, parent)

    result = await _run(request)

    assert result.status == "denied", result
    assert (result.extras or {})["error_code"] == "target_not_recorded"
    assert len(d.received) == 1, "the parent operation never runs again"
    assert approval_result_state(await h.request(request.id)) != "started"


async def test_a_check_value_with_no_parent_is_refused_on_the_run_and_on_a_re_run(
    ops: AsyncSession,
) -> None:
    request = await _step_waits(_PARENT)
    request = await _set_row(request.id, resume_parent=None)
    await _assert_refused(await _run(request), request.id)

    with pytest.raises(RerunNeedsNewApprovalError) as refused:
        await rerun_failed_request(operator=h.operator(), request_id=request.id)

    assert refused.value.reason is RerunRefusal.MULTI_STEP_RUN
    assert len(d.received) == 1, "the re-run sends nothing"


async def test_a_refusal_log_line_holds_no_stored_parent_value(ops: AsyncSession) -> None:
    request = await _step_waits(_PARENT)
    assert request.resume_parent is not None
    request = await _set_row(
        request.id,
        resume_parent={**request.resume_parent, "op_id": {"made-up-key": "made-up-secret-42"}},
    )

    with capture_logs() as logs:
        await _assert_refused(await _run(request), request.id)

    mismatch = [entry for entry in logs if entry["event"] == "approval_parent_does_not_match"]
    assert len(mismatch) == 1
    assert "made-up-secret-42" not in repr(logs)


# ---------------------------------------------------------------------------
# The agent's own waiter
# ---------------------------------------------------------------------------


async def _agent_resume(request: ApprovalRequest) -> dict[str, Any]:
    from meho_backplane.agent.approval_wait import _resume_approved_or_already_resumed

    return await _resume_approved_or_already_resumed(
        operator=h.operator(),
        call_arguments={
            "connector_id": h.CONNECTOR_ID,
            "op_id": d.PARENT_OP_ID,
            "params": {},
            "target": None,
        },
        awaiting_envelope={"op_id": request.op_id, "extras": {}},
        approval_request_id=request.id,
    )


async def test_the_agent_waiter_refuses_a_store_copy_with_no_parent_for_a_row_that_names_one(
    ops: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import meho_backplane.operations.approval_handoff as handoff_module

    request = await _step_waits(_SECRET_PARENT)
    assert request.resume_parent == {"op_id": d.PARENT_OP_ID, "target": None}
    request = await _set_row(request.id, resume_parent_params_hash=None)
    real_consume = handoff_module.consume

    async def _consume(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = dict(await real_consume(*args, **kwargs))
        del payload["resume_parent"]
        return payload

    monkeypatch.setattr(handoff_module, "consume", _consume)

    envelope = await _agent_resume(request)

    assert envelope["status"] == "denied", envelope
    assert envelope["extras"]["error_code"] == _UNAVAILABLE
    assert envelope["extras"]["reason"] == STEP_PARAMS_UNAVAILABLE_REASON
    assert len(d.received) == 1, "nothing runs"
    assert approval_result_state(await h.request(request.id)) == "failed"
