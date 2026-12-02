# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The start-up step that replaces a stored credential field with the placeholder.

Covers :mod:`meho_backplane.operations.stored_credential_values` and its
call in :mod:`meho_backplane.main`. Every value is made up.
"""

from __future__ import annotations

import inspect
import io
import json
import logging
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

import meho_backplane.main as main_module
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
    Tenant,
)
from meho_backplane.logging import configure_logging
from meho_backplane.operations import stored_credential_values as module
from meho_backplane.operations._secret_values import SECRET_VALUE_PLACEHOLDER
from meho_backplane.operations.stored_credential_values import (
    CREDENTIAL_CONNECTORS,
    answer_without_credential,
    clear_stored_credential_values,
)
from meho_backplane.settings import get_settings

_MADE_UP = "madeUpValue0123456789abcdef"
_APPROLE = "vault.auth.approle.generate_secret_id"
_ROBOT = "harbor.robot.create"
_UPGRADE_NOTE = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "upgrade-rows"
    / "v0.50.0"
    / "stored-answers-current-form.md"
)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _answer(op_id: str, result: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "op_id": op_id,
        "result": result,
        "error": None,
        "duration_ms": 3.0,
        "audit_id": "11111111-2222-3333-4444-555555555555",
        "handle": None,
        "extras": {"execution_outcome": "applied"},
    }


def _approle_answer(value: Any = _MADE_UP) -> dict[str, Any]:
    return _answer(
        _APPROLE,
        {
            "role_name": "ci",
            "mount": "approle",
            "secret_id": value,
            "secret_id_accessor": "made-up-accessor",
            "secret_id_ttl": 600,
        },
    )


def _robot_answer() -> dict[str, Any]:
    return _answer(_ROBOT, {"id": 7, "name": "robot$proj+ci", "secret": _MADE_UP})


async def _tenant() -> uuid.UUID:
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="Tenant"))
        await session.commit()
    return tenant_id


def _connector(op_id: str) -> str:
    return CREDENTIAL_CONNECTORS.get(op_id, "made-up-1.x")


def _run_values(
    tenant_id: uuid.UUID, op_id: str, answer: Any, connector_id: str | None = None
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "identity_sub": "op-1",
        "origin": OperationRunOrigin.APPROVAL_RESUME.value,
        "connector_id": connector_id or _connector(op_id),
        "op_id": op_id,
        "status": OperationRunStatus.SUCCEEDED.value,
        "result": answer,
    }


async def _run(
    tenant_id: uuid.UUID, op_id: str, answer: Any, connector_id: str | None = None
) -> uuid.UUID:
    values = _run_values(tenant_id, op_id, answer, connector_id)
    async with get_sessionmaker()() as session:
        session.add(OperationRun(**values))
        await session.commit()
    run_id: uuid.UUID = values["id"]
    return run_id


async def _approval(
    tenant_id: uuid.UUID, op_id: str, answer: Any, connector_id: str | None = None
) -> uuid.UUID:
    request_id = uuid.uuid4()
    connector_id = connector_id or _connector(op_id)
    async with get_sessionmaker()() as session:
        session.add(
            ApprovalRequest(
                id=request_id,
                tenant_id=tenant_id,
                run_id=None,
                principal_sub="requester",
                connector_id=connector_id,
                op_id=op_id,
                params_hash="0" * 64,
                params=None,
                proposed_effect={"op_id": op_id, "connector_id": connector_id},
                status=ApprovalRequestStatus.APPROVED.value,
                resume_result=answer,
            )
        )
        await session.commit()
    return request_id


async def _run_result(run_id: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session:
        row = await session.get(OperationRun, run_id)
        assert row is not None
        return row.result


async def _approval_copy(request_id: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        return row.resume_result


def _cleared(answer: dict[str, Any], field: str) -> dict[str, Any]:
    return {**answer, "result": {**answer["result"], field: SECRET_VALUE_PLACEHOLDER}}


async def test_the_field_is_replaced_and_every_other_field_stays() -> None:
    tenant_id = await _tenant()
    approle_run = await _run(tenant_id, _APPROLE, _approle_answer())
    robot_run = await _run(tenant_id, _ROBOT, _robot_answer())
    approle_copy = await _approval(tenant_id, _APPROLE, _approle_answer())
    robot_copy = await _approval(tenant_id, _ROBOT, _robot_answer())

    with capture_logs() as logs:
        count = await clear_stored_credential_values()

    assert count.runs == {_APPROLE: 1, _ROBOT: 1}
    assert count.approval_copies == {_APPROLE: 1, _ROBOT: 1}
    assert await _run_result(approle_run) == _cleared(_approle_answer(), "secret_id")
    assert await _run_result(robot_run) == _cleared(_robot_answer(), "secret")
    assert await _approval_copy(approle_copy) == _cleared(_approle_answer(), "secret_id")
    assert await _approval_copy(robot_copy) == _cleared(_robot_answer(), "secret")
    for row in (approle_run, robot_run):
        assert _MADE_UP not in json.dumps(await _run_result(row))
    [line] = [log for log in logs if log["event"] == "stored_credential_values_cleared"]
    assert line["runs_changed"] == {_APPROLE: 1, _ROBOT: 1}
    assert line["approval_copies_changed"] == {_APPROLE: 1, _ROBOT: 1}
    assert _MADE_UP not in json.dumps(logs, default=str)


async def test_rows_of_other_operations_and_other_shapes_stay() -> None:
    tenant_id = await _tenant()
    other = _answer("vault.kv.read", {"secret_id": _MADE_UP})
    other_run = await _run(tenant_id, "vault.kv.read", other)
    other_copy = await _approval(tenant_id, "vault.kv.read", other)
    shapes: list[Any] = [
        None,
        {"status": "error", "op_id": _APPROLE, "result": None, "error": "made-up failure"},
        _answer(_APPROLE, ["not", "a", "dict"]),
        _answer(_APPROLE, {"role_name": "ci"}),
        _approle_answer(None),
        _approle_answer(SECRET_VALUE_PLACEHOLDER),
    ]
    shape_runs = [await _run(tenant_id, _APPROLE, shape) for shape in shapes]

    count = await clear_stored_credential_values()

    assert count.runs == {}
    assert count.approval_copies == {}
    assert await _run_result(other_run) == other
    assert await _approval_copy(other_copy) == other
    for run_id, shape in zip(shape_runs, shapes, strict=True):
        assert await _run_result(run_id) == shape


async def test_a_row_of_another_connector_with_the_same_op_id_stays() -> None:
    tenant_id = await _tenant()
    runs = [
        await _run(tenant_id, _APPROLE, _approle_answer(), "made-up-1.x"),
        await _run(tenant_id, _ROBOT, _robot_answer(), "made-up-1.x"),
    ]
    copies = [
        await _approval(tenant_id, _APPROLE, _approle_answer(), "made-up-1.x"),
        await _approval(tenant_id, _ROBOT, _robot_answer(), "made-up-1.x"),
    ]

    count = await clear_stored_credential_values()

    assert count.runs == {}
    assert count.approval_copies == {}
    assert [await _run_result(run_id) for run_id in runs] == [_approle_answer(), _robot_answer()]
    assert [await _approval_copy(copy) for copy in copies] == [_approle_answer(), _robot_answer()]


def _value_parts() -> set[str]:
    """Every 8-character piece of the made-up value."""
    return {_MADE_UP[i : i + 8] for i in range(len(_MADE_UP) - 7)}


async def test_a_failed_write_puts_no_part_of_the_value_in_the_log_or_the_error() -> None:
    tenant_id = await _tenant()
    run_ids = [
        await _run(tenant_id, _APPROLE, _approle_answer()),
        await _run(tenant_id, _ROBOT, _robot_answer()),
    ]
    async with get_sessionmaker()() as session:
        await session.execute(
            text(
                "CREATE TRIGGER made_up_write_failure BEFORE UPDATE ON operation_run "
                "BEGIN SELECT RAISE(ABORT, 'made-up write failure'); END"
            )
        )
        await session.commit()

    with pytest.raises(IntegrityError) as raised:
        await clear_stored_credential_values()
    error_text = f"{raised.value!s} {raised.value!r}"

    buf = io.StringIO()
    structlog.reset_defaults()
    configure_logging(level=logging.INFO)
    current = structlog.get_config()
    structlog.configure(
        processors=current["processors"],
        wrapper_class=current["wrapper_class"],
        logger_factory=structlog.PrintLoggerFactory(file=buf),
        cache_logger_on_first_use=False,
    )
    try:
        await main_module._clear_stored_credential_values()
    finally:
        structlog.reset_defaults()
    log = buf.getvalue()

    event = "stored_credential_values_clear_failed"
    [line] = [json.loads(row) for row in log.splitlines() if event in row]
    assert line["error_type"] == "IntegrityError"
    assert "exception" not in line
    for part in _value_parts():
        assert part not in log
        assert part not in error_text
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(OperationRun.error, OperationRun.result).where(OperationRun.id.in_(run_ids))
            )
        ).all()
    assert sorted(json.dumps(row.result) for row in rows) == sorted(
        json.dumps(answer) for answer in (_approle_answer(), _robot_answer())
    )
    assert [row.error for row in rows] == [None, None]


def _note_queries() -> list[str]:
    """The two count queries of the upgrade note, as written there."""
    found = re.findall(r"`(SELECT op_id, count\(\*\) FROM \w+ .*?;)`", _UPGRADE_NOTE.read_text())
    assert [query.split()[4] for query in found] == ["operation_run", "approval_request"]
    return found


async def _note_counts() -> list[dict[str, int]]:
    async with get_sessionmaker()() as session:
        return [
            {row[0]: row[1] for row in (await session.execute(text(query))).all()}
            for query in _note_queries()
        ]


async def test_the_count_queries_of_the_upgrade_note_count_the_rows_with_a_value() -> None:
    tenant_id = await _tenant()
    await _run(tenant_id, _APPROLE, _approle_answer())
    await _approval(tenant_id, _ROBOT, _robot_answer())
    for answer in (
        _approle_answer(None),
        _approle_answer(SECRET_VALUE_PLACEHOLDER),
        _answer(_APPROLE, ["not", "a", "dict"]),
        None,
    ):
        await _run(tenant_id, _APPROLE, answer)
        await _approval(tenant_id, _APPROLE, answer)
    await _run(tenant_id, _ROBOT, _robot_answer(), "made-up-1.x")
    await _approval(tenant_id, _APPROLE, _approle_answer(), "made-up-1.x")
    await _run(tenant_id, "vault.kv.read", _answer("vault.kv.read", {"secret_id": _MADE_UP}))

    assert await _note_counts() == [{_APPROLE: 1}, {_ROBOT: 1}]
    await clear_stored_credential_values()
    assert await _note_counts() == [{}, {}]


async def test_a_second_run_changes_nothing() -> None:
    tenant_id = await _tenant()
    run_id = await _run(tenant_id, _APPROLE, _approle_answer())

    first = await clear_stored_credential_values()
    second = await clear_stored_credential_values()

    assert first.runs == {_APPROLE: 1}
    assert second.runs == {}
    assert second.approval_copies == {}
    assert await _run_result(run_id) == _cleared(_approle_answer(), "secret_id")


async def test_a_row_that_changed_after_the_read_keeps_the_newer_answer() -> None:
    tenant_id = await _tenant()
    run_id = await _run(tenant_id, _APPROLE, _approle_answer())
    newer = _approle_answer("madeUpNewerValue")
    changed: dict[str, int] = {}

    async with get_sessionmaker()() as session:
        rows = await module._read_batch(session, OperationRun, OperationRun.result, None, 10)
        assert [row[0] for row in rows] == [run_id]
        async with get_sessionmaker()() as other:
            await other.execute(
                update(OperationRun).where(OperationRun.id == run_id).values(result=newer)
            )
            await other.commit()
        await module._write_batch(session, OperationRun, OperationRun.result, rows, changed)
        await session.commit()

    assert changed == {}
    assert await _run_result(run_id) == newer


async def test_ten_thousand_rows_are_read_in_batches() -> None:
    tenant_id = await _tenant()
    total = 10_000
    async with get_sessionmaker()() as session:
        await session.execute(
            insert(OperationRun),
            [_run_values(tenant_id, _APPROLE, _approle_answer()) for _ in range(total)],
        )
        await session.commit()
    sizes: list[int] = []
    read_batch = module._read_batch

    async def counting_read(*args: Any) -> list[tuple[uuid.UUID, str, Any]]:
        rows = await read_batch(*args)
        sizes.append(len(rows))
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "_read_batch", counting_read)
        count = await clear_stored_credential_values(batch_size=1_000)

    assert count.runs == {_APPROLE: total}
    assert max(sizes) == 1_000
    assert sum(sizes) == total
    async with get_sessionmaker()() as session:
        stored = (await session.execute(select(OperationRun.result))).scalars().all()
    assert len(stored) == total
    assert all(_MADE_UP not in json.dumps(answer) for answer in stored)


def test_the_answer_helper_leaves_unknown_operations() -> None:
    assert answer_without_credential(_approle_answer(), "vault.kv.read") is None
    assert answer_without_credential("not a dict", _APPROLE) is None
    cleared = answer_without_credential(_robot_answer(), _ROBOT)
    assert cleared is not None
    assert cleared["result"] == {
        "id": 7,
        "name": "robot$proj+ci",
        "secret": SECRET_VALUE_PLACEHOLDER,
    }
    assert cleared["extras"] == {"execution_outcome": "applied"}


async def test_the_start_runs_the_step_and_goes_on_when_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def failing_step() -> None:
        calls.append("step")
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(main_module, "clear_stored_credential_values", failing_step)

    await main_module._clear_stored_credential_values()

    assert calls == ["step"]
    assert "await _clear_stored_credential_values()" in inspect.getsource(
        main_module._run_lifespan_startup
    )
