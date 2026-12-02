# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The start-up credential clean-up in the stores beyond run rows and approval copies.

Covers :mod:`meho_backplane.operations.stored_credential_stores` through
:func:`~meho_backplane.operations.stored_credential_values.clear_stored_credential_values`:
the audit raw copy, the events of hosted agent runs, the check answers of
runbook steps, the results runners sent, and the one audit row of a run of
the step. Each test puts an old answer in, runs the step, reads the row
back, and runs the step a second time. Every value is made up.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditLog,
    GatewayCommand,
    RunbookRun,
    RunbookRunStepState,
    RunbookTemplate,
    Tenant,
)
from meho_backplane.operations._secret_values import SECRET_VALUE_PLACEHOLDER
from meho_backplane.operations.stored_credential_stores import event_without_credential
from meho_backplane.operations.stored_credential_values import (
    CLEAR_OPERATOR_SUB,
    CLEAR_PATH,
    CLEAR_TENANT_ID,
    ClearedCount,
    clear_stored_credential_values,
)
from meho_backplane.session_store.hosted_runs import add_run_session
from meho_backplane.session_store.models import AgentSessionEvent
from meho_backplane.settings import get_settings

_MADE_UP = "madeUpValue0123456789abcdef"
_APPROLE = "vault.auth.approle.generate_secret_id"
_ROBOT = "harbor.robot.create"
_TOKEN = "vault.token.create"
_FIELDS = {_APPROLE: "secret_id", _ROBOT: "secret", _TOKEN: "client_token"}
_CONNECTORS = {_APPROLE: ("vault", "1.x"), _ROBOT: ("harbor-rest", "2.x"), _TOKEN: ("vault", "1.x")}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _handler_answer(op_id: str, value: Any = _MADE_UP) -> dict[str, Any]:
    return {"name": "made-up", "accessor": "made-up-accessor", _FIELDS[op_id]: value}


def _envelope(op_id: str, value: Any = _MADE_UP) -> dict[str, Any]:
    return {"status": "ok", "op_id": op_id, "result": _handler_answer(op_id, value)}


def _placed(answer: dict[str, Any], op_id: str) -> dict[str, Any]:
    return {**answer, _FIELDS[op_id]: SECRET_VALUE_PLACEHOLDER}


async def _tenant() -> uuid.UUID:
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="Tenant"))
        await session.commit()
    return tenant_id


async def _add(*rows: Any) -> None:
    async with get_sessionmaker()() as session:
        session.add_all(rows)
        await session.commit()


async def _get(model: Any, key: Any) -> Any:
    async with get_sessionmaker()() as session:
        return await session.get(model, key)


def _no_change(count: ClearedCount) -> bool:
    return all(changed == {} for changed in count.changed.values()) and count.failed == []


# --- audit_log.raw_payload ---------------------------------------------------


def _audit(
    op_id: str, raw: Any, method: str = "DISPATCH", connector: tuple[str, str] | None = None
) -> AuditLog:
    impl, version = connector or _CONNECTORS.get(op_id, ("made-up", "1.x"))
    return AuditLog(
        id=uuid.uuid4(),
        operator_sub="op-1",
        method=method,
        path=op_id,
        status_code=200,
        payload={
            "op_id": op_id,
            "result_status": "ok",
            "connector_impl_id": impl,
            "connector_version": version,
        },
        raw_payload=raw,
    )


async def test_the_raw_copy_of_an_audit_row_with_the_field_is_emptied() -> None:
    rows = {op_id: _audit(op_id, _handler_answer(op_id)) for op_id in _FIELDS}
    no_field = _audit(_APPROLE, {"name": "made-up"})
    other_op = _audit("vault.kv.read", {"secret_id": _MADE_UP})
    other_method = _audit(_ROBOT, {"secret": _MADE_UP}, method="INTERNAL")
    other_connector = _audit(_ROBOT, {"secret": _MADE_UP}, connector=("made-up-rest", "2.x"))
    same_joined_id = _audit(_ROBOT, {"secret": _MADE_UP}, connector=("harbor", "rest-2.x"))
    await _add(*rows.values(), no_field, other_op, other_method, other_connector, same_joined_id)

    count = await clear_stored_credential_values()

    assert count.changed["audit_log"] == {_APPROLE: 1, _ROBOT: 1, _TOKEN: 1}
    for row in rows.values():
        stored = await _get(AuditLog, row.id)
        assert stored.raw_payload is None
        assert stored.payload == row.payload
    assert (await _get(AuditLog, no_field.id)).raw_payload == {"name": "made-up"}
    assert (await _get(AuditLog, other_op.id)).raw_payload == {"secret_id": _MADE_UP}
    assert (await _get(AuditLog, other_method.id)).raw_payload == {"secret": _MADE_UP}
    assert (await _get(AuditLog, other_connector.id)).raw_payload == {"secret": _MADE_UP}
    assert (await _get(AuditLog, same_joined_id.id)).raw_payload == {"secret": _MADE_UP}
    assert _no_change(await clear_stored_credential_values())


# --- agent_session_event.data ------------------------------------------------


async def _hosted_run(tenant_id: uuid.UUID) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        add_run_session(
            session, run_id=run_id, tenant_id=tenant_id, started_by="op-1", agent_name="reader"
        )
        await session.commit()
    return run_id


def _event(run_id: uuid.UUID, tenant_id: uuid.UUID, seq: int, kind: str, data: Any) -> Any:
    return AgentSessionEvent(
        record_id=run_id,
        seq=seq,
        tenant_id=tenant_id,
        kind=kind,
        data=data,
        quarantined=True,
        redactions=0,
        created_at=datetime.now(UTC),
    )


async def test_the_answer_in_a_hosted_run_event_gets_the_mark_and_the_event_stays() -> None:
    tenant_id = await _tenant()
    run_id = await _hosted_run(tenant_id)
    as_object = {"tool_name": "call_operation", "content": _envelope(_APPROLE)}
    as_text = {"tool_name": "call_operation", "content": json.dumps(_envelope(_TOKEN))}
    call = {"tool_name": "call_operation", "args": {"op_id": _ROBOT, "params": {}}}
    other = {"tool_name": "call_operation", "content": _envelope(_ROBOT) | {"op_id": "x.y"}}
    await _add(
        _event(run_id, tenant_id, 1, "tool_call", call),
        _event(run_id, tenant_id, 2, "tool_result", as_object),
        _event(run_id, tenant_id, 3, "tool_result", as_text),
        _event(run_id, tenant_id, 4, "tool_result", other),
    )

    count = await clear_stored_credential_values()

    assert count.changed["agent_session_event"] == {_APPROLE: 1, _TOKEN: 1}
    first = (await _get(AgentSessionEvent, (run_id, 2))).data
    assert first["content"]["result"] == _placed(_handler_answer(_APPROLE), _APPROLE)
    assert first["content"]["status"] == "ok"
    second = (await _get(AgentSessionEvent, (run_id, 3))).data
    assert json.loads(second["content"])["result"] == _placed(_handler_answer(_TOKEN), _TOKEN)
    assert (await _get(AgentSessionEvent, (run_id, 1))).data == call
    assert (await _get(AgentSessionEvent, (run_id, 4))).data == other
    async with get_sessionmaker()() as session:
        events = list(await session.scalars(select(AgentSessionEvent)))
    assert [event.seq for event in events] == [1, 2, 3, 4]
    assert _MADE_UP not in json.dumps([event.data for event in events[1:3]])
    assert _no_change(await clear_stored_credential_values())


def test_an_event_that_is_not_an_answer_stays() -> None:
    assert event_without_credential(None) is None
    assert event_without_credential({"content": "plain text, not JSON"}) is None
    assert event_without_credential({"content": json.dumps(["a", "list"])}) is None
    assert event_without_credential({"content": {"op_id": 7}}) is None
    assert event_without_credential({"content": _envelope(_ROBOT, None)}) is None


# --- runbook_run_step_states -------------------------------------------------


def _steps(op_id: str) -> list[dict[str, Any]]:
    return [
        {"id": "ask", "title": "Ask", "verify": {"type": "confirm"}},
        {"id": "make", "title": "Make", "verify": {"type": "operation_call", "op_id": op_id}},
    ]


async def _runbook(tenant_id: uuid.UUID, slug: str, op_id: str) -> uuid.UUID:
    run_id = uuid.uuid4()
    await _add(
        RunbookTemplate(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            slug=slug,
            version=1,
            title="Made up",
            description="Made up",
            steps=_steps(op_id),
            created_by="op-1",
            edited_by="op-1",
        )
    )
    await _add(
        RunbookRun(
            run_id=run_id,
            tenant_id=tenant_id,
            template_slug=slug,
            template_version=1,
            assigned_to="op-1",
            target="made-up-target",
            params={},
            started_by="op-1",
        )
    )
    return run_id


def _check(op_id: str, value: Any = _MADE_UP) -> dict[str, Any]:
    return {"type": "operation_call", "matched": True, "actual": _handler_answer(op_id, value)}


async def test_the_check_answer_of_a_runbook_step_gets_the_mark() -> None:
    tenant_id = await _tenant()
    run_id = await _runbook(tenant_id, "make-secret", _APPROLE)
    other_run = await _runbook(tenant_id, "read-only", "vault.kv.read")
    attempts = [
        {"at": None, "passed": False, "verify_response": _check(_APPROLE)},
        {"at": "2026-12-01T00:00:00+00:00", "passed": True, "verify_response": _check(_APPROLE)},
        {"at": "2026-12-01T00:00:01+00:00", "passed": False, "reason": "made-up"},
    ]
    confirm = {"type": "confirm", "response": "yes", "secret_id": _MADE_UP}
    await _add(
        RunbookRunStepState(
            run_id=run_id,
            step_id="make",
            state="verified",
            verify_response=_check(_APPROLE),
            attempts=attempts,
        ),
        RunbookRunStepState(
            run_id=run_id, step_id="ask", state="verified", verify_response=confirm
        ),
        RunbookRunStepState(
            run_id=other_run, step_id="make", state="verified", verify_response=_check(_APPROLE)
        ),
    )

    count = await clear_stored_credential_values()

    assert count.changed["runbook_run_step_states"] == {_APPROLE: 1}
    step = await _get(RunbookRunStepState, (run_id, "make"))
    placed = _placed(_handler_answer(_APPROLE), _APPROLE)
    assert step.verify_response == {"type": "operation_call", "matched": True, "actual": placed}
    assert [a["verify_response"]["actual"] for a in step.attempts[:2]] == [placed, placed]
    assert step.attempts[2] == attempts[2]
    assert [a["at"] for a in step.attempts] == [a["at"] for a in attempts]
    assert (await _get(RunbookRunStepState, (run_id, "ask"))).verify_response == confirm
    kept = await _get(RunbookRunStepState, (other_run, "make"))
    assert kept.verify_response == _check(_APPROLE)
    assert _no_change(await clear_stored_credential_values())


async def test_a_step_with_an_empty_check_answer_stays() -> None:
    tenant_id = await _tenant()
    run_id = await _runbook(tenant_id, "make-token", _TOKEN)
    await _add(RunbookRunStepState(run_id=run_id, step_id="make", state="pending"))

    count = await clear_stored_credential_values()

    assert count.changed["runbook_run_step_states"] == {}
    step = await _get(RunbookRunStepState, (run_id, "make"))
    assert step.verify_response is None
    assert step.attempts is None


# --- gateway_command.result --------------------------------------------------


def _command(tenant_id: uuid.UUID, op_id: str, result: Any) -> GatewayCommand:
    return GatewayCommand(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        runner_id="runner-1",
        op_id=op_id,
        params={},
        status="succeeded",
        result=result,
        enqueued_by_sub="op-1",
        params_hash="0" * 64,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        safety_level="caution",
    )


async def test_the_answer_a_runner_sent_gets_the_mark() -> None:
    tenant_id = await _tenant()
    robot = _command(tenant_id, _ROBOT, _handler_answer(_ROBOT))
    empty = _command(tenant_id, _ROBOT, None)
    other = _command(tenant_id, "vault.kv.read", {"secret": _MADE_UP})
    await _add(robot, empty, other)

    count = await clear_stored_credential_values()

    assert count.changed["gateway_command"] == {_ROBOT: 1}
    assert (await _get(GatewayCommand, robot.id)).result == _placed(_handler_answer(_ROBOT), _ROBOT)
    assert (await _get(GatewayCommand, empty.id)).result is None
    assert (await _get(GatewayCommand, other.id)).result == {"secret": _MADE_UP}
    assert _no_change(await clear_stored_credential_values())


# --- the audit row of the step -----------------------------------------------


async def _step_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            select(AuditLog).where(AuditLog.path == CLEAR_PATH).order_by(AuditLog.occurred_at)
        )
        return list(rows)


async def test_a_run_that_changes_a_row_writes_one_audit_row_with_counts_and_no_value() -> None:
    tenant_id = await _tenant()
    await _add(_command(tenant_id, _TOKEN, _handler_answer(_TOKEN)), _audit(_ROBOT, {"secret": 1}))

    await clear_stored_credential_values()
    await clear_stored_credential_values()

    [row] = await _step_rows()
    assert row.method == "INTERNAL"
    assert row.operator_sub == CLEAR_OPERATOR_SUB
    assert row.tenant_id == CLEAR_TENANT_ID
    assert row.status_code == 200
    assert row.raw_payload is None
    assert _MADE_UP not in json.dumps(row.payload)
    assert row.payload["changed"]["gateway_command"] == {_TOKEN: 1}
    assert row.payload["changed"]["audit_log"] == {_ROBOT: 1}
    assert row.payload["failed"] == []
