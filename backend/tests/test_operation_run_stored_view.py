# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A background run and its approval copy keep the default view of the answer.

Covers :mod:`meho_backplane.operations.run_answer_view`: the run row and the
copy on the approval request, through the real approval path with Vault
faked in-process (``tests/_vault_fakes.py``); the REST and MCP reads of a
run; and the start-up step in :mod:`meho_backplane.main`. Every value is
made up.
"""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update

import meho_backplane.main as main_module
from meho_backplane.api.v1.operation_runs import router as operation_runs_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.vault import register_vault_typed_operations
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    EndpointDescriptor,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
)
from meho_backplane.mcp.tools import _call_operation_async
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations import operation_run_service as service_module
from meho_backplane.operations.approval_queue import approve_request, persist_resume_result
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.operations.run_answer_view import (
    NOTE_KEY,
    OP_NOT_FOUND_NOTE,
    rewrite_stored_answers,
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
from ._reveal_fetch_helpers import SECRET_VALUE, register_vault_read
from ._vault_fakes import _FakeClient, install_fake_client

_MADE_UP = "madeUpValue0123456789abcdef"
_TENANT = uuid.UUID(DEFAULT_TENANT_ID)
_CONNECTOR = "vault-1.x"
_MAKE_OP = "vault.auth.approle.generate_secret_id"
_READ_OP = "vault.kv.read"
_APPROVER = "approver"
#: One signing key for the module: the JWKS cache keeps the first key it sees.
_KEY = make_rsa_keypair("kid-run-stored-view")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "30")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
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


@pytest.fixture
async def _registered() -> AsyncIterator[None]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_vault_typed_operations(embedding_service=embedding)
    yield


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeClient:
    return install_fake_client(monkeypatch)


def _operator(sub: str) -> Operator:
    # The person who approves is a MEHO-SA-Operator: only that group or an
    # admin may approve another person's high-risk change (#3328).
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fake.jwt.value",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        self_approver=sub == _APPROVER,
    )


async def _approved_background_run(
    service: OperationRunService, op_id: str, params: dict[str, Any]
) -> tuple[uuid.UUID, uuid.UUID]:
    """Ask, approve and run *op_id* in the background; return the run and request ids."""
    parked = await dispatch(
        operator=_operator("requester"),
        connector_id=_CONNECTOR,
        op_id=op_id,
        target=None,
        params=params,
    )
    assert parked.status == "awaiting_approval", parked
    request_id = uuid.UUID(parked.extras["approval_request_id"])
    async with get_sessionmaker()() as session:
        request = await approve_request(session, request_id, operator=_operator(_APPROVER))
        await session.commit()
    run_id = await service.submit_approval_resume(_operator(_APPROVER), request, params=None)
    await service._store[run_id].task
    return run_id, request_id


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


def _rest_result(run_id: uuid.UUID, sub: str) -> Any:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(operation_runs_router)
    token = mint_token(_KEY, sub=sub, tenant_role=TenantRole.OPERATOR.value, tenant_id=str(_TENANT))
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        response = TestClient(app).get(
            f"/api/v1/operations/runs/{run_id}", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def _mcp_result(run_id: uuid.UUID, op_id: str, sub: str) -> dict[str, Any]:
    return await _call_operation_async.poll_call(
        _operator(sub), {"connector_id": _CONNECTOR, "op_id": op_id}, str(run_id)
    )


async def test_an_approved_background_run_that_makes_a_credential_keeps_its_safe_fields(
    fake: _FakeClient, _registered: None, _one_service: OperationRunService
) -> None:
    fake.auth.approle.secret_id = _MADE_UP
    run_id, request_id = await _approved_background_run(_one_service, _MAKE_OP, {"role_name": "ci"})

    stored = await _run_result(run_id)
    assert stored["status"] == "ok", stored
    # The safe fields stay; the new value is replaced by the placeholder.
    assert stored["result"]["role_name"] == "ci"
    assert stored["result"]["mount"] == "approle"
    assert stored["result"]["secret_id"] != _MADE_UP
    assert _MADE_UP not in json.dumps(stored)
    copy = await _approval_copy(request_id)
    assert copy["status"] == "ok"
    assert _MADE_UP not in json.dumps(copy)
    for _ in range(2):
        rest = _rest_result(run_id, _APPROVER)
        assert rest["result"] == stored["result"]
        assert _MADE_UP not in json.dumps(rest)
        polled = await _mcp_result(run_id, _MAKE_OP, _APPROVER)
        assert polled["result"] == stored["result"]
        assert _MADE_UP not in json.dumps(polled)


async def test_an_approved_background_read_answers_like_a_direct_call(
    _one_service: OperationRunService,
) -> None:
    # The stand-in read answers with a value under ``data``; the global
    # registries are put back after each test.
    reset_dispatcher_caches()
    clear_registry()
    await register_vault_read()
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _READ_OP)
            .values(requires_approval=True)
        )
        await session.commit()
    params = {"path": "app/db"}

    run_id, request_id = await _approved_background_run(_one_service, _READ_OP, params)
    direct = await dispatch(
        operator=_operator(_APPROVER),
        connector_id=_CONNECTOR,
        op_id=_READ_OP,
        target=None,
        params=params,
        _approved=True,
    )

    assert direct.status == "ok", direct
    stored = await _run_result(run_id)
    assert stored["status"] == "ok", stored
    assert stored["result"] == direct.result
    assert (await _approval_copy(request_id))["result"] == direct.result
    assert SECRET_VALUE not in json.dumps(stored)


async def test_the_approval_copy_keeps_no_value_in_extras() -> None:
    request_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            ApprovalRequest(
                id=request_id,
                tenant_id=_TENANT,
                run_id=None,
                principal_sub="requester",
                connector_id=_CONNECTOR,
                op_id="vault.token.create",
                params_hash="0" * 64,
                params=None,
                proposed_effect={"op_id": "vault.token.create", "connector_id": _CONNECTOR},
                status=ApprovalRequestStatus.APPROVED.value,
            )
        )
        await session.commit()
    answer = {
        "status": "ok",
        "op_id": "vault.token.create",
        "result": {"accessor": "made-up-accessor", "client_token": _MADE_UP},
        "duration_ms": 1.0,
        "extras": {"client_token": _MADE_UP},
    }

    await persist_resume_result(
        request_id, answer, parked_op_id="vault.token.create", parked_op_class="credential_mint"
    )

    copy = await _approval_copy(request_id)
    assert _MADE_UP not in json.dumps(copy)
    assert copy["result"]["accessor"] == "made-up-accessor"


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


async def _stored_row(op_id: str, result: dict[str, Any], sub: str = "op-1") -> uuid.UUID:
    """A run row as MEHO stored it before this rule: the answer as the dispatch gave it."""
    async with get_sessionmaker()() as session:
        run = OperationRun(
            id=uuid.uuid4(),
            tenant_id=_TENANT,
            identity_sub=sub,
            origin=OperationRunOrigin.APPROVAL_RESUME.value,
            connector_id=_CONNECTOR,
            op_id=op_id,
            status=OperationRunStatus.SUCCEEDED.value,
            result=result,
        )
        session.add(run)
        await session.commit()
        return run.id


async def test_a_row_stored_with_a_value_shows_none_before_the_start_up_step(
    _registered: None,
) -> None:
    answer = _answer(_MAKE_OP, {"secret_id": _MADE_UP, "secret_id_ttl": 600})
    run_id = await _stored_row(_MAKE_OP, answer, sub=_APPROVER)

    for _ in range(2):
        rest = _rest_result(run_id, _APPROVER)
        assert _MADE_UP not in json.dumps(rest)
        assert rest["op_id"] == _MAKE_OP
        polled = await _mcp_result(run_id, _MAKE_OP, _APPROVER)
        assert _MADE_UP not in json.dumps(polled)


async def test_start_up_step_rewrites_stored_rows_and_is_safe_to_run_twice(
    _registered: None,
) -> None:
    make_run = await _stored_row(
        _MAKE_OP, _answer(_MAKE_OP, {"secret_id": _MADE_UP}, extras={"token": _MADE_UP})
    )
    plain_answer = _answer("vault.kv.list", {"keys": ["a", "b"]})
    plain_run = await _stored_row("vault.kv.list", plain_answer)
    gone_run = await _stored_row("vault.made_up.read", _answer("vault.made_up.read", {"v": "x"}))

    assert await rewrite_stored_answers() == 2
    assert await rewrite_stored_answers() == 0

    made = await _run_result(make_run)
    assert _MADE_UP not in json.dumps(made)
    assert made["status"] == "ok"
    assert made["audit_id"] == "11111111-2222-3333-4444-555555555555"
    assert await _run_result(plain_run) == plain_answer
    gone = await _run_result(gone_run)
    assert gone["result"] is None
    assert gone["extras"] == {NOTE_KEY: OP_NOT_FOUND_NOTE}
    assert gone["status"] == "ok"


async def test_start_runs_the_step_and_goes_on_when_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def failing_step() -> int:
        calls.append("step")
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(main_module, "rewrite_stored_answers", failing_step)

    await main_module._rewrite_stored_run_answers()

    assert calls == ["step"]
    assert "await _rewrite_stored_run_answers()" in inspect.getsource(
        main_module._run_lifespan_startup
    )
