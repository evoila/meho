# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The keep time of stored run answers and approval copies.

Covers :mod:`meho_backplane.operations.stored_answer_retention`: which rows
the clean-up changes, what the stub keeps, that each state rule reads a
stub the same way as the answer it replaced, and that the audit log stays
as it is. ``tests/integration/test_stored_answer_retention_pg.py`` runs the
``check_*`` cases of this file on PostgreSQL. Every value is made up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditEventClass,
    AuditLog,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
    Tenant,
)
from meho_backplane.memory.audit import write_internal_audit_row
from meho_backplane.operations import stored_answer_retention as module
from meho_backplane.operations.approval_outcome_check import list_outcome_unknown
from meho_backplane.operations.approval_queue import ApprovalResultState, approval_result_state
from meho_backplane.operations.approval_rerun import _claim_rerun, _not_failed_state
from meho_backplane.operations.approval_restart_recovery import (
    mark_interrupted_approvals_uncertain,
)
from meho_backplane.operations.stored_answer_retention import (
    REMOVED_AT_KEY,
    REMOVED_NOTE,
    REMOVED_NOTE_KEY,
    STORED_ANSWER_PRUNE_PATH,
    answer_stub,
    remove_stored_answers_older_than,
    run_one_cleanup,
)
from meho_backplane.operations.uncertain_outcome import (
    LOGIN_ENDED_ADVICE,
    UNCERTAIN_ADVICE,
    with_uncertain_outcome,
)
from meho_backplane.runbooks.check_approval import read_linked_approval
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.approvals.in_order import _settle_approved_step, _Step

_OLD = timedelta(days=40)
_NEW = timedelta(days=2)
_CONNECTOR = "made-up-1.x"
_OP = "made.up.change"
_SUB = "requester"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _now() -> datetime:
    return datetime.now(UTC)


def _cutoff() -> datetime:
    return _now() - timedelta(days=30)


def _answer(status: str = "ok", **extras: Any) -> dict[str, Any]:
    return {
        "status": status,
        "op_id": _OP,
        "result": {"rows": [{"name": "made-up-row"}]},
        "error": "made-up error text" if status != "ok" else None,
        "duration_ms": 12.0,
        "audit_id": "11111111-2222-3333-4444-555555555555",
        "handle": {"handle_id": "made-up-handle"},
        "delivery": "complete",
        "extras": {"data_notice": "made-up notice", **extras},
    }


async def _tenant() -> uuid.UUID:
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="Tenant"))
        await session.commit()
    return tenant_id


def _operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub=_SUB,
        name="Test Principal",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT,
    )


async def _run(
    tenant_id: uuid.UUID,
    answer: Any,
    *,
    age: timedelta,
    status: OperationRunStatus = OperationRunStatus.SUCCEEDED,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    ended = _now() - age if status != OperationRunStatus.RUNNING else None
    async with get_sessionmaker()() as session:
        session.add(
            OperationRun(
                id=run_id,
                tenant_id=tenant_id,
                identity_sub=_SUB,
                origin=OperationRunOrigin.DIRECT.value,
                connector_id=_CONNECTOR,
                op_id=_OP,
                status=status.value,
                result=answer,
                ended_at=ended,
            )
        )
        await session.commit()
    return run_id


async def _approval(
    tenant_id: uuid.UUID,
    answer: Any,
    *,
    age: timedelta,
    status: ApprovalRequestStatus = ApprovalRequestStatus.APPROVED,
    rerun_age: timedelta | None = None,
) -> uuid.UUID:
    request_id = uuid.uuid4()
    started = _now() - age
    async with get_sessionmaker()() as session:
        session.add(
            ApprovalRequest(
                id=request_id,
                tenant_id=tenant_id,
                run_id=None,
                principal_sub=_SUB,
                connector_id=_CONNECTOR,
                op_id=_OP,
                params_hash="0" * 64,
                params={},
                proposed_effect={"op_id": _OP, "connector_id": _CONNECTOR},
                status=status.value,
                resume_result=answer,
                decided_at=started if status == ApprovalRequestStatus.APPROVED else None,
                resumed_at=started if status == ApprovalRequestStatus.APPROVED else None,
                rerun_started_at=_now() - rerun_age if rerun_age is not None else None,
                expires_at=_now() + timedelta(days=1),
            )
        )
        await session.commit()
    return request_id


async def _run_answer(run_id: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session:
        row = await session.get(OperationRun, run_id)
        assert row is not None
        return row.result


async def _approval_row(request_id: uuid.UUID) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        return row


def _is_stub(answer: Any) -> bool:
    return isinstance(answer, dict) and REMOVED_AT_KEY in (answer.get("extras") or {})


# --------------------------------------------------------------------------
# Cases shared with the PostgreSQL file
# --------------------------------------------------------------------------


async def check_old_answers_go_and_the_rest_stays() -> None:
    tenant_id = await _tenant()
    old_run = await _run(tenant_id, _answer(), age=_OLD)
    new_run = await _run(tenant_id, _answer(), age=_NEW)
    running = await _run(tenant_id, None, age=_OLD, status=OperationRunStatus.RUNNING)
    old_copy = await _approval(tenant_id, _answer(), age=_OLD)
    new_copy = await _approval(tenant_id, _answer(), age=_NEW)
    rerun_lately = await _approval(tenant_id, _answer(), age=_OLD, rerun_age=_NEW)
    waiting = await _approval(tenant_id, None, age=_OLD, status=ApprovalRequestStatus.PENDING)

    result = await remove_stored_answers_older_than(_cutoff())

    assert (result.runs, result.approval_copies, result.stopped_early) == (1, 1, False)
    assert _is_stub(await _run_answer(old_run))
    assert _is_stub((await _approval_row(old_copy)).resume_result)
    assert await _run_answer(new_run) == _answer()
    assert await _run_answer(running) is None
    assert (await _approval_row(new_copy)).resume_result == _answer()
    assert (await _approval_row(rerun_lately)).resume_result == _answer()
    pending = await _approval_row(waiting)
    assert pending.resume_result is None
    assert pending.status == ApprovalRequestStatus.PENDING.value


async def check_a_second_run_changes_nothing() -> None:
    tenant_id = await _tenant()
    run_id = await _run(tenant_id, _answer(), age=_OLD)
    copy_id = await _approval(tenant_id, _answer(), age=_OLD)
    await remove_stored_answers_older_than(_cutoff())
    first = (await _run_answer(run_id), (await _approval_row(copy_id)).resume_result)

    again = await remove_stored_answers_older_than(_cutoff())

    assert (again.runs, again.approval_copies) == (0, 0)
    assert (await _run_answer(run_id), (await _approval_row(copy_id)).resume_result) == first


async def check_the_audit_log_is_not_changed() -> None:
    tenant_id = await _tenant()
    audit_id = await write_internal_audit_row(
        event_class=AuditEventClass.OPERATION_EXECUTION,
        operator_sub=_SUB,
        tenant_id=tenant_id,
        method="INTERNAL",
        path="made.up.call",
        status_code=200,
        duration_ms=1.0,
        payload={"op_id": _OP, "status": "ok"},
    )
    await _run(tenant_id, _answer(), age=_OLD)
    await _approval(tenant_id, _answer(), age=_OLD)

    async def rows() -> list[tuple[Any, ...]]:
        async with get_sessionmaker()() as session:
            found = await session.execute(
                select(
                    AuditLog.id,
                    AuditLog.operator_sub,
                    AuditLog.tenant_id,
                    AuditLog.path,
                    AuditLog.status_code,
                    AuditLog.occurred_at,
                    AuditLog.payload,
                ).where(AuditLog.path != STORED_ANSWER_PRUNE_PATH)
            )
            return sorted((tuple(row) for row in found), key=lambda row: str(row[0]))

    before = await rows()
    assert any(row[0] == audit_id for row in before)

    await run_one_cleanup()

    assert await rows() == before
    async with get_sessionmaker()() as session:
        [own] = (
            await session.execute(
                select(AuditLog.payload).where(AuditLog.path == STORED_ANSWER_PRUNE_PATH)
            )
        ).scalars()
    assert own["runs_cleaned"] >= 1
    assert own["approval_copies_cleaned"] >= 1
    assert own["retention_days"] == 30


async def check_state_rules_read_the_stub_like_the_answer() -> None:
    tenant_id = await _tenant()
    ran_ok = await _approval(tenant_id, _answer(), age=_OLD)
    failed = await _approval(tenant_id, _answer("error", error_code="made_up"), age=_OLD)
    uncertain = await _approval(
        tenant_id, _answer("error", execution_outcome="uncertain"), age=_OLD
    )
    await remove_stored_answers_older_than(_cutoff())

    # The approval state.
    assert approval_result_state(await _approval_row(ran_ok)) == ApprovalResultState.EXECUTED
    assert approval_result_state(await _approval_row(failed)) == ApprovalResultState.FAILED
    assert approval_result_state(await _approval_row(uncertain)) == (ApprovalResultState.UNCERTAIN)

    # The restart recovery takes none of them.
    async with get_sessionmaker()() as session:
        assert await mark_interrupted_approvals_uncertain(session, tenant_id=tenant_id) == []
        await session.rollback()

    # The "outcome unknown" list holds the uncertain one only.
    async with get_sessionmaker()() as session:
        listed = await list_outcome_unknown(session, tenant_id=tenant_id)
    assert [row.id for row in listed] == [uncertain]

    # A failed request can still be run again.
    failed_row = await _approval_row(failed)
    assert _not_failed_state(failed_row) is None
    assert await _claim_rerun(_operator(tenant_id), failed_row) is not None


async def check_a_runbook_check_step_reads_the_stub() -> None:
    tenant_id = await _tenant()
    request_id = await _approval(tenant_id, _answer(), age=_OLD)
    await remove_stored_answers_older_than(_cutoff())

    linked = await read_linked_approval(
        _operator(tenant_id), request_id, op_id=_OP, connector_id=_CONNECTOR
    )

    assert linked is not None
    assert linked.result is not None
    assert linked.result["status"] == "ok"
    assert linked.result["extras"][REMOVED_NOTE_KEY] == REMOVED_NOTE


async def check_a_step_that_waits_again_keeps_its_request() -> None:
    tenant_id = await _tenant()
    next_request = str(uuid.uuid4())
    request_id = await _approval(
        tenant_id, _answer("awaiting_approval", approval_request_id=next_request), age=_OLD
    )
    await remove_stored_answers_older_than(_cutoff())

    step = _Step(step=1, row=await _approval_row(request_id))
    _settle_approved_step(step)

    assert step.outcome == "stopped"
    assert str(step.step_request_id) == next_request


# --------------------------------------------------------------------------
# SQLite runs of the shared cases
# --------------------------------------------------------------------------


async def test_old_answers_go_and_the_rest_stays() -> None:
    await check_old_answers_go_and_the_rest_stays()


async def test_a_second_run_changes_nothing() -> None:
    await check_a_second_run_changes_nothing()


async def test_the_audit_log_is_not_changed() -> None:
    await check_the_audit_log_is_not_changed()


async def test_state_rules_read_the_stub_like_the_answer() -> None:
    await check_state_rules_read_the_stub_like_the_answer()


async def test_a_runbook_check_step_reads_the_stub() -> None:
    await check_a_runbook_check_step_reads_the_stub()


async def test_a_step_that_waits_again_keeps_its_request() -> None:
    await check_a_step_that_waits_again_keeps_its_request()


# --------------------------------------------------------------------------
# The stub, the setting and the batches
# --------------------------------------------------------------------------


def test_the_stub_keeps_only_the_state_fields() -> None:
    removed_at = datetime(2026, 1, 2, tzinfo=UTC)
    stub = answer_stub(
        _answer("error", execution_outcome="failed", error_code="made_up", other="x"),
        removed_at,
    )
    assert stub == {
        "status": "error",
        "op_id": _OP,
        "duration_ms": 12.0,
        "audit_id": "11111111-2222-3333-4444-555555555555",
        "extras": {
            "execution_outcome": "failed",
            "error_code": "made_up",
            REMOVED_AT_KEY: removed_at.isoformat(),
            REMOVED_NOTE_KEY: REMOVED_NOTE,
        },
    }


def test_the_stub_of_an_uncertain_answer_keeps_the_fixed_advice() -> None:
    answer = _answer(
        "error",
        execution_outcome="uncertain",
        error_code="made_up",
        retry=True,
        remediation="made-up text of the answer",
    )
    stub = answer_stub(answer, _now())
    assert stub["extras"]["retry"] is False
    assert stub["extras"]["remediation"] == UNCERTAIN_ADVICE
    assert "made-up" not in str(stub)


def test_the_stub_of_an_uncertain_login_end_keeps_the_login_advice() -> None:
    answer = _answer(
        "error",
        execution_outcome="uncertain",
        error_code="connector_auth_failed",
        retry=False,
        remediation=f"made-up text of the answer. {LOGIN_ENDED_ADVICE}",
    )
    stub = answer_stub(answer, _now())
    assert stub["extras"]["retry"] is False
    assert stub["extras"]["remediation"] == LOGIN_ENDED_ADVICE
    assert "made-up" not in str(stub)


@pytest.mark.parametrize(
    ("status", "outcome"), [("error", "failed"), ("error", None), ("ok", "uncertain")]
)
def test_the_stub_of_a_certain_answer_drops_retry_and_advice(
    status: str, outcome: str | None
) -> None:
    extras: dict[str, Any] = {"retry": False, "remediation": "made-up advice"}
    if outcome is not None:
        extras["execution_outcome"] = outcome
    stub = answer_stub(_answer(status, **extras), _now())
    assert "retry" not in stub["extras"]
    assert "remediation" not in stub["extras"]


async def test_an_old_uncertain_request_still_says_do_not_run_it_again_over_mcp() -> None:
    from meho_backplane.mcp.tools._call_operation_status import _approved_answer

    tenant_id = await _tenant()
    stored = with_uncertain_outcome(
        OperationResult(status="error", op_id=_OP, error="read timeout", duration_ms=5.0)
    ).model_dump(mode="json")
    request_id = await _approval(tenant_id, stored, age=_OLD)

    await remove_stored_answers_older_than(_cutoff())

    row = await _approval_row(request_id)
    assert _is_stub(row.resume_result)
    answer = _approved_answer(row)
    assert answer["status"] == "error"
    assert answer["extras"]["result_state"] == ApprovalResultState.UNCERTAIN.value
    assert answer["extras"]["retry"] is False
    assert answer["extras"]["remediation"] == UNCERTAIN_ADVICE
    assert answer["extras"][REMOVED_NOTE_KEY] == REMOVED_NOTE


def test_the_stub_keeps_the_next_request_only_while_it_waits() -> None:
    removed_at = _now()
    waits = answer_stub(_answer("awaiting_approval", approval_request_id="r-1"), removed_at)
    ran = answer_stub(_answer("ok", approval_request_id="r-1"), removed_at)
    assert waits["extras"]["approval_request_id"] == "r-1"
    assert "approval_request_id" not in ran["extras"]


@pytest.mark.parametrize(
    ("code", "kept"), [(3, {"exit_code": 3}), (0, {"exit_code": 0}), (True, None)]
)
def test_the_stub_keeps_the_exit_code_of_a_script(code: Any, kept: Any) -> None:
    from meho_backplane.operations.approval_outcome import resume_outcome_from_envelope

    answer = {**_answer(), "result": {"exit_code": code, "stdout": "made-up output"}}
    stub = answer_stub(answer, _now())
    assert stub.get("result") == kept
    # The run summary of the approval card reads the same exit code from both.
    before = resume_outcome_from_envelope(answer).exit_code
    assert resume_outcome_from_envelope(stub).exit_code == before


async def test_a_mcp_status_read_shows_the_note() -> None:
    from meho_backplane.mcp.tools._call_operation_status import _stored_result_answer

    stub = answer_stub(_answer(), _now())
    answer = _stored_result_answer(stub, {"approval_status": "approved"})
    assert answer["status"] == "ok"
    assert answer["result"] is None
    assert answer["extras"][REMOVED_NOTE_KEY] == REMOVED_NOTE


async def test_zero_days_keeps_every_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPERATION_RESULT_RETENTION_DAYS", "0")
    get_settings.cache_clear()
    tenant_id = await _tenant()
    run_id = await _run(tenant_id, _answer(), age=timedelta(days=4000))

    assert await run_one_cleanup() is None

    assert await _run_answer(run_id) == _answer()
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog.id).where(AuditLog.path == STORED_ANSWER_PRUNE_PATH)
        )
        assert found.first() is None


async def test_the_setting_sets_the_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPERATION_RESULT_RETENTION_DAYS", "50")
    get_settings.cache_clear()
    tenant_id = await _tenant()
    kept = await _run(tenant_id, _answer(), age=_OLD)
    gone = await _run(tenant_id, _answer(), age=timedelta(days=60))

    await run_one_cleanup()

    assert await _run_answer(kept) == _answer()
    assert _is_stub(await _run_answer(gone))


async def test_rows_without_an_answer_object_are_skipped() -> None:
    tenant_id = await _tenant()
    no_answer = await _run(tenant_id, None, age=_OLD, status=OperationRunStatus.FAILED)
    a_list = await _run(tenant_id, ["made-up"], age=_OLD)

    result = await remove_stored_answers_older_than(_cutoff())

    assert result.runs == 0
    assert await _run_answer(no_answer) is None
    assert await _run_answer(a_list) == ["made-up"]


async def test_many_rows_go_in_several_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "BATCH_SIZE", 2)
    tenant_id = await _tenant()
    runs = [await _run(tenant_id, _answer(), age=_OLD + timedelta(hours=i)) for i in range(5)]

    result = await remove_stored_answers_older_than(_cutoff())

    assert result.runs == 5
    for run_id in runs:
        assert _is_stub(await _run_answer(run_id))


async def test_a_run_stops_after_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "BATCH_SIZE", 1)
    monkeypatch.setattr(module, "MAX_RUN_SECONDS", -1.0)
    tenant_id = await _tenant()
    for i in range(3):
        await _run(tenant_id, _answer(), age=_OLD + timedelta(hours=i))
    await _approval(tenant_id, _answer(), age=_OLD)

    result = await remove_stored_answers_older_than(_cutoff())

    assert (result.runs, result.approval_copies, result.stopped_early) == (1, 0, True)


async def test_no_approval_copies_start_when_the_runs_used_up_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "MAX_RUN_SECONDS", -1.0)
    tenant_id = await _tenant()
    run_id = await _run(tenant_id, _answer(), age=_OLD)
    copy_id = await _approval(tenant_id, _answer(), age=_OLD)

    result = await remove_stored_answers_older_than(_cutoff())

    assert (result.runs, result.approval_copies, result.stopped_early) == (1, 0, True)
    assert _is_stub(await _run_answer(run_id))
    assert (await _approval_row(copy_id)).resume_result == _answer()


@pytest.mark.parametrize("status", ["ok", "error", "awaiting_approval"])
def test_the_console_result_view_shows_the_note(status: str) -> None:
    from meho_backplane.ui.templating import get_templates

    stub = answer_stub(
        _answer(status, error_code="made_up", approval_request_id=str(uuid.uuid4())), _now()
    )
    html = (
        get_templates()
        .env.get_template("operations/_result.html")
        .render(envelope=stub, error_message=None, connector_id=_CONNECTOR, op_id=_OP, chain=None)
    )
    assert 'data-run-result="removed"' in html
    assert REMOVED_NOTE in html
    assert "made-up-row" not in html
