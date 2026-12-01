# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A background run of a credential operation keeps its answer values once.

Covers :mod:`meho_backplane.operations.run_secret_result` and its use in
:class:`~meho_backplane.operations.operation_run_service.OperationRunService`
and the operation-run reaper. The dispatch is replaced by a stand-in that
answers with a made-up value, so no connector runs.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import meho_backplane.operations.approval_queue as approval_queue
import meho_backplane.operations.meta_tools as meta_tools
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationRun, OperationRunOrigin, OperationRunStatus, Tenant
from meho_backplane.operations import operation_run_reaper, run_secret_result
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.operations.run_secret_result import (
    SECRET_VALUE_WITHHELD,
    OperationRunSecretResult,
)
from meho_backplane.settings import get_settings

_MADE_UP = "s.madeUpTokenValue0123456789"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _tenant() -> uuid.UUID:
    async with get_sessionmaker()() as session:
        existing = await session.scalar(select(Tenant.id).where(Tenant.slug == "example-tenant"))
        if existing is not None:
            return existing
        tenant_id = uuid.uuid4()
        session.add(Tenant(id=tenant_id, slug="example-tenant", name="Example"))
        await session.commit()
        return tenant_id


def _operator(tenant_id: uuid.UUID, sub: str = "op-1") -> Operator:
    return Operator(
        sub=sub, raw_jwt="fake.jwt", tenant_id=tenant_id, tenant_role=TenantRole.OPERATOR
    )


def _answer(op_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {"status": "ok", "op_id": op_id, "result": result, "duration_ms": 3.0, "extras": {}}


async def _resume_run(
    monkeypatch: pytest.MonkeyPatch, op_id: str, result: dict[str, Any]
) -> tuple[OperationRunService, Operator, uuid.UUID]:
    """Run an approved request of *op_id* in the background; return its run."""

    async def fake_resume(*, operator: Operator, request: object, params: object) -> object:
        return SimpleNamespace(model_dump=lambda mode="json": _answer(op_id, result))

    monkeypatch.setattr(approval_queue, "resume_dispatch_after_approval", fake_resume)
    operator = _operator(await _tenant())
    request = SimpleNamespace(id=uuid.uuid4(), params={}, connector_id="vault-1.15", op_id=op_id)
    service = OperationRunService()
    run_id = await service.submit_approval_resume(operator, request, params=None)  # type: ignore[arg-type]
    await service._store[run_id].task
    return service, operator, run_id


async def _stored(run_id: uuid.UUID) -> tuple[OperationRun, OperationRunSecretResult | None]:
    async with get_sessionmaker()() as session:
        row = await session.get(OperationRun, run_id)
        kept = await session.get(OperationRunSecretResult, run_id)
        assert row is not None
        return row, kept


@pytest.mark.asyncio
async def test_new_token_from_approved_background_run_is_not_on_the_run_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _service, _, run_id = await _resume_run(
        monkeypatch, "vault.token.create", {"auth": {"client_token": _MADE_UP}}
    )

    row, kept = await _stored(run_id)
    assert row.status == OperationRunStatus.SUCCEEDED.value
    assert _MADE_UP not in json.dumps(row.result)
    assert _MADE_UP[2:12] not in json.dumps(row.result)
    assert row.result is not None
    assert row.result["status"] == "ok"
    assert row.result["result"] is None
    assert row.result["extras"][SECRET_VALUE_WITHHELD] is True
    assert kept is not None
    assert _MADE_UP.encode() not in kept.ciphertext


@pytest.mark.asyncio
async def test_starter_reads_the_value_once_then_gets_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, operator, run_id = await _resume_run(
        monkeypatch, "vault.token.create", {"auth": {"client_token": _MADE_UP}}
    )
    other = _operator(operator.tenant_id, sub="op-2")

    row = await service.poll(operator, run_id)
    assert await service.read_result(other, row) is None
    first = await service.read_result(operator, row)
    second = await service.read_result(operator, await service.poll(operator, run_id))

    assert first is not None
    assert first["result"] == {"auth": {"client_token": _MADE_UP}}
    assert SECRET_VALUE_WITHHELD not in first["extras"]
    assert second is not None
    assert _MADE_UP not in json.dumps(second)
    assert second["extras"][SECRET_VALUE_WITHHELD] is True
    _row, kept = await _stored(run_id)
    assert kept is None


@pytest.mark.asyncio
async def test_run_of_a_plain_operation_keeps_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, operator, run_id = await _resume_run(monkeypatch, "vm.create", {"vm_id": "vm-99"})

    row, kept = await _stored(run_id)
    assert row.result == _answer("vm.create", {"vm_id": "vm-99"})
    assert kept is None
    assert await service.read_result(operator, row) == row.result
    assert await service.read_result(operator, row) == row.result


@pytest.mark.asyncio
async def test_direct_background_read_of_a_secret_keeps_the_value_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_call(operator: Operator, arguments: dict[str, Any]) -> dict[str, Any]:
        return _answer("vault.kv.read", {"data": {"password": _MADE_UP}})

    monkeypatch.setattr(meta_tools, "call_operation", fake_call)
    operator = _operator(await _tenant())
    service = OperationRunService()
    run_id = await service.submit_call(
        operator, {"connector_id": "vault-1.15", "op_id": "vault.kv.read", "params": {}}
    )
    await service._store[run_id].task

    row, kept = await _stored(run_id)
    assert _MADE_UP not in json.dumps(row.result)
    assert kept is not None
    first = await service.read_result(operator, row)
    assert first is not None
    assert first["result"] == {"data": {"password": _MADE_UP}}


@pytest.mark.asyncio
async def test_error_answer_of_a_credential_run_is_stored_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_resume(*, operator: Operator, request: object, params: object) -> object:
        return {"status": "error", "op_id": "vault.token.create", "error": "denied by Vault"}

    monkeypatch.setattr(approval_queue, "resume_dispatch_after_approval", fake_resume)
    operator = _operator(await _tenant())
    request = SimpleNamespace(
        id=uuid.uuid4(), params={}, connector_id="vault-1.15", op_id="vault.token.create"
    )
    service = OperationRunService()
    run_id = await service.submit_approval_resume(operator, request, params=None)  # type: ignore[arg-type]
    await service._store[run_id].task

    row, kept = await _stored(run_id)
    assert row.result == {
        "status": "error",
        "op_id": "vault.token.create",
        "error": "denied by Vault",
    }
    assert kept is None


@pytest.mark.asyncio
async def test_without_the_key_no_value_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    service, operator, run_id = await _resume_run(
        monkeypatch, "vault.token.create", {"auth": {"client_token": _MADE_UP}}
    )

    row, kept = await _stored(run_id)
    assert kept is None
    assert _MADE_UP not in json.dumps(row.result)
    assert row.result is not None
    assert "APPROVAL_HANDOFF_ENCRYPTION_KEY" in row.result["extras"]["secret_value_note"]
    assert await service.read_result(operator, row) == row.result


@pytest.mark.asyncio
async def test_value_ends_after_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    service, operator, run_id = await _resume_run(
        monkeypatch, "vault.token.create", {"auth": {"client_token": _MADE_UP}}
    )
    later = datetime.now(UTC) + timedelta(days=1)

    async with get_sessionmaker()() as session:
        await run_secret_result.clear_expired(session, now=later)
        await session.commit()

    _row, kept = await _stored(run_id)
    assert kept is None
    shown = await service.read_result(operator, await service.poll(operator, run_id))
    assert shown is not None
    assert _MADE_UP not in json.dumps(shown)


@pytest.mark.asyncio
async def test_take_once_after_the_time_limit_gives_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _service, _, run_id = await _resume_run(
        monkeypatch, "vault.token.create", {"auth": {"client_token": _MADE_UP}}
    )
    row, _kept = await _stored(run_id)
    later = datetime.now(UTC) + timedelta(days=1)

    async with get_sessionmaker()() as session:
        assert await run_secret_result.take_once(session, row, now=later) is None
        await session.commit()

    _row, kept = await _stored(run_id)
    assert kept is None


async def _old_row(tenant_id: uuid.UUID, op_id: str, result: dict[str, Any]) -> uuid.UUID:
    async with get_sessionmaker()() as session:
        run = OperationRun(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            identity_sub="op-1",
            origin=OperationRunOrigin.APPROVAL_RESUME.value,
            connector_id="vault-1.15",
            op_id=op_id,
            status=OperationRunStatus.SUCCEEDED.value,
            result=result,
        )
        session.add(run)
        await session.commit()
        return run.id


@pytest.mark.asyncio
async def test_sweep_clears_values_stored_earlier_and_keeps_rows() -> None:
    tenant_id = await _tenant()
    token_run = await _old_row(
        tenant_id, "vault.token.create", _answer("vault.token.create", {"token": _MADE_UP})
    )
    plain_answer = _answer("vm.list", {"vms": ["a"]})
    plain_run = await _old_row(tenant_id, "vm.list", plain_answer)

    assert await run_secret_result.withhold_stored_values() == 1
    assert await run_secret_result.withhold_stored_values() == 0

    token_row, _ = await _stored(token_run)
    plain_row, _ = await _stored(plain_run)
    assert token_row.result is not None
    assert _MADE_UP not in json.dumps(token_row.result)
    assert token_row.result["status"] == "ok"
    assert token_row.result["extras"][SECRET_VALUE_WITHHELD] is True
    assert plain_row.result == plain_answer


@pytest.mark.asyncio
async def test_reaper_tick_runs_the_sweep_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(operation_run_reaper, "_SECRET_SWEEP", operation_run_reaper._SecretSweep())
    calls: list[str] = []

    async def fake_withhold() -> int:
        calls.append("withhold")
        return 0

    monkeypatch.setattr(operation_run_reaper, "withhold_stored_values", fake_withhold)

    await operation_run_reaper._run_one_tick()
    await operation_run_reaper._run_one_tick()

    assert calls == ["withhold"]
