# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stored answer of a background run keeps no secret value.

Covers :mod:`meho_backplane.operations.run_secret_result`, its use in
:class:`~meho_backplane.operations.operation_run_service.OperationRunService`,
the REST and MCP reads of a run, and the start-up step in
:mod:`meho_backplane.main`. The dispatch is replaced by a stand-in that
answers with a made-up value, so no connector runs.
"""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import meho_backplane.main as main_module
import meho_backplane.operations.approval_queue as approval_queue
import meho_backplane.operations.meta_tools as meta_tools
from meho_backplane.api.v1.operation_runs import router as operation_runs_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    EndpointDescriptor,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
)
from meho_backplane.mcp.tools import _call_operation_async
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations import operation_run_service as service_module
from meho_backplane.operations import run_secret_result
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.operations.run_secret_result import (
    NOT_KEPT_NOTE,
    SECRET_VALUE_WITHHELD,
)
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._oidc_jwt_helpers import ISSUER as _ISSUER

_MADE_UP = "madeUpValue0123456789abcdef"
_TENANT = uuid.UUID(DEFAULT_TENANT_ID)
_SUB = "op-1"
_CONNECTOR = "vault-1.15"
#: One signing key for the module: the JWKS cache keeps the first key it sees.
_KEY = make_rsa_keypair("kid-run-secret")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "30")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _one_service(monkeypatch: pytest.MonkeyPatch) -> OperationRunService:
    """One run service for the test, also for the MCP read of a run."""
    service = OperationRunService()
    monkeypatch.setattr(service_module, "_service", service)
    return service


def _operator() -> Operator:
    return Operator(
        sub=_SUB, raw_jwt="fake.jwt", tenant_id=_TENANT, tenant_role=TenantRole.OPERATOR
    )


def _answer(op_id: str, result: Any, **extra: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "op_id": op_id,
        "result": result,
        "error": None,
        "duration_ms": 3.0,
        "audit_id": "11111111-2222-3333-4444-555555555555",
        "handle": None,
        "extras": {},
        **extra,
    }


def _assert_withheld(stored: Any, op_id: str | None = None) -> None:
    assert isinstance(stored, dict)
    assert _MADE_UP not in json.dumps(stored)
    assert stored["status"] == "ok"
    assert stored["result"] is None
    assert stored["handle"] is None
    assert stored["extras"] == {SECRET_VALUE_WITHHELD: True, "secret_value_note": NOT_KEPT_NOTE}
    if op_id is not None:
        assert stored["op_id"] == op_id
        assert stored["audit_id"] == "11111111-2222-3333-4444-555555555555"
        assert stored["duration_ms"] == 3.0


async def _row(run_id: uuid.UUID) -> OperationRun:
    async with get_sessionmaker()() as session:
        row = await session.get(OperationRun, run_id)
        assert row is not None
        return row


async def _resume_run(
    monkeypatch: pytest.MonkeyPatch, service: OperationRunService, answer: dict[str, Any]
) -> uuid.UUID:
    """Run an approved request in the background; return its run id."""

    async def fake_resume(*, operator: Operator, request: object, params: object) -> object:
        return SimpleNamespace(model_dump=lambda mode="json": answer)

    monkeypatch.setattr(approval_queue, "resume_dispatch_after_approval", fake_resume)
    request = SimpleNamespace(
        id=uuid.uuid4(), params={}, connector_id=_CONNECTOR, op_id=answer["op_id"]
    )
    run_id = await service.submit_approval_resume(_operator(), request, params=None)  # type: ignore[arg-type]
    await service._store[run_id].task
    return run_id


async def _direct_run(
    monkeypatch: pytest.MonkeyPatch, service: OperationRunService, answer: dict[str, Any]
) -> uuid.UUID:
    """Run a direct ``async: true`` call in the background; return its run id."""

    async def fake_call(operator: Operator, arguments: dict[str, Any]) -> dict[str, Any]:
        return answer

    monkeypatch.setattr(meta_tools, "call_operation", fake_call)
    run_id = await service.submit_call(
        _operator(), {"connector_id": _CONNECTOR, "op_id": answer["op_id"], "params": {}}
    )
    await service._store[run_id].task
    return run_id


def _rest_result(run_id: uuid.UUID) -> Any:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(operation_runs_router)
    token = mint_token(
        _KEY, sub=_SUB, tenant_role=TenantRole.OPERATOR.value, tenant_id=DEFAULT_TENANT_ID
    )
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        response = TestClient(app).get(
            f"/api/v1/operations/runs/{run_id}", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def _mcp_result(run_id: uuid.UUID, op_id: str) -> dict[str, Any]:
    return await _call_operation_async.poll_call(
        _operator(), {"connector_id": _CONNECTOR, "op_id": op_id}, str(run_id)
    )


@pytest.mark.asyncio
async def test_background_read_of_a_secret_stores_no_value_and_says_so(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    answer = _answer("vault.kv.read", {"data": {"password": _MADE_UP}})
    run_id = await _direct_run(monkeypatch, _one_service, answer)

    row = await _row(run_id)
    assert row.status == OperationRunStatus.SUCCEEDED.value
    _assert_withheld(row.result, "vault.kv.read")


@pytest.mark.asyncio
async def test_background_mint_stores_no_value_and_every_poll_shows_none(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    op_id = "vault.auth.approle.generate_secret_id"
    run_id = await _resume_run(monkeypatch, _one_service, _answer(op_id, {"secret_id": _MADE_UP}))

    for _ in range(2):
        _assert_withheld(_rest_result(run_id), op_id)
        polled = await _mcp_result(run_id, op_id)
        assert _MADE_UP not in json.dumps(polled)
        assert polled["result"] is None
        assert polled["extras"]["secret_value_note"] == NOT_KEPT_NOTE
    _assert_withheld((await _row(run_id)).result, op_id)


@pytest.mark.asyncio
async def test_a_value_in_extras_of_a_mint_is_not_stored(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    answer = _answer("vault.token.create", None, extras={"client_token": _MADE_UP})
    run_id = await _resume_run(monkeypatch, _one_service, answer)

    _assert_withheld((await _row(run_id)).result, "vault.token.create")


@pytest.mark.asyncio
async def test_background_credential_write_keeps_its_answer_on_every_read(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    answer = _answer("vault.kv.put", {"version": 4})
    run_id = await _direct_run(monkeypatch, _one_service, answer)

    assert (await _row(run_id)).result == answer
    for _ in range(2):
        assert _rest_result(run_id) == answer
        assert (await _mcp_result(run_id, "vault.kv.put"))["result"] == {"version": 4}


@pytest.mark.asyncio
async def test_read_marked_as_holding_no_secret_keeps_its_answer(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    answer = _answer("vault.kv.list", {"keys": ["a", "b"]})
    run_id = await _direct_run(monkeypatch, _one_service, answer)

    assert (await _row(run_id)).result == answer


@pytest.mark.asyncio
async def test_error_answer_of_a_mint_is_stored_as_it_is(
    monkeypatch: pytest.MonkeyPatch, _one_service: OperationRunService
) -> None:
    answer = {"status": "error", "op_id": "vault.token.create", "error": "denied by Vault"}
    run_id = await _resume_run(monkeypatch, _one_service, answer)

    assert (await _row(run_id)).result == answer


async def _register(*op_ids: str) -> None:
    """Store one built-in catalog row per op id, so MEHO can find the operation."""
    async with get_sessionmaker()() as session:
        for op_id in op_ids:
            session.add(
                EndpointDescriptor(
                    product="vault",
                    version="1.15",
                    impl_id="vault",
                    op_id=op_id,
                    source_kind="typed",
                    parameter_schema={"type": "object", "properties": {}},
                    safety_level="safe",
                    requires_approval=False,
                )
            )
        await session.commit()


async def _old_row(op_id: str, result: dict[str, Any]) -> uuid.UUID:
    async with get_sessionmaker()() as session:
        run = OperationRun(
            id=uuid.uuid4(),
            tenant_id=_TENANT,
            identity_sub=_SUB,
            origin=OperationRunOrigin.APPROVAL_RESUME.value,
            connector_id=_CONNECTOR,
            op_id=op_id,
            status=OperationRunStatus.SUCCEEDED.value,
            result=result,
        )
        session.add(run)
        await session.commit()
        return run.id


@pytest.mark.asyncio
async def test_start_up_step_clears_values_stored_earlier_and_keeps_rows() -> None:
    await _register("vault.token.create", "vault.kv.put", "vm.list")
    mint_run = await _old_row(
        "vault.token.create", _answer("vault.token.create", {"token": _MADE_UP})
    )
    write_answer = _answer("vault.kv.put", {"version": 1})
    write_run = await _old_row("vault.kv.put", write_answer)
    plain_answer = _answer("vm.list", {"vms": ["a"]})
    plain_run = await _old_row("vm.list", plain_answer)

    assert await run_secret_result.withhold_stored_values() == 1
    assert await run_secret_result.withhold_stored_values() == 0

    _assert_withheld((await _row(mint_run)).result, "vault.token.create")
    assert (await _row(write_run)).result == write_answer
    assert (await _row(plain_run)).result == plain_answer


@pytest.mark.asyncio
async def test_start_up_step_withholds_an_answer_of_an_operation_meho_cannot_find() -> None:
    await _register("vm.list")
    gone_run = await _old_row("vm.made_up.list", _answer("vm.made_up.list", {"v": _MADE_UP}))
    known_answer = _answer("vm.list", {"vms": ["a"]})
    known_run = await _old_row("vm.list", known_answer)

    assert await run_secret_result.withhold_stored_values() == 1
    assert await run_secret_result.withhold_stored_values() == 0

    _assert_withheld((await _row(gone_run)).result)
    assert (await _row(known_run)).result == known_answer


@pytest.mark.asyncio
async def test_start_runs_the_step_and_goes_on_when_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def failing_step() -> int:
        calls.append("step")
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(main_module, "withhold_stored_values", failing_step)

    await main_module._withhold_stored_run_values()

    assert calls == ["step"]
    assert "await _withhold_stored_run_values()" in inspect.getsource(
        main_module._run_lifespan_startup
    )
