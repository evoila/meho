# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Harbor robot approved result metadata (#8185)
and per-operation / async HTTP read timeouts (#8168).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from pydantic import ValidationError
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.adapters.http import (
    DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS,
    HttpConnector,
    async_operation_read_timeout_var,
)
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.harbor.ops import register_harbor_robot_operations
from meho_backplane.connectors.harbor.session import HarborTargetLike
from meho_backplane.connectors.profile import (
    AuthSpec,
    CursorTokenPagination,
    ExecutionProfile,
    FingerprintSpec,
    PaginationSpec,
)
from meho_backplane.connectors.schemas import (
    AuthModel,
    FingerprintResult,
    OperationResult,
    ProbeResult,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._branches import dispatch_ingested
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    approve_request,
    persist_resume_result,
    read_approval_result,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target

from ._vault_fakes import install_fake_client

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000008185")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-000000008168")
_HOST = "harbor.test.invalid"
_ROBOTS_URL = f"https://{_HOST}/api/v2.0/robots"
_DEST_PATH = f"tenants/{_TENANT_A}/ci/harbor-pull"
_CANARY_ROBOT_SECRET = "made-up-" + "harbor-robot-" + "val-8185-991"


async def _stub_harbor_creds(_target: HarborTargetLike, _operator: Operator) -> dict[str, str]:
    return {"username": "admin", "password": "fake-unit-password"}


@pytest.fixture(autouse=True)
def _env_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test.invalid/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test.invalid")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def seeded_harbor() -> AsyncIterator[HarborConnector]:
    reset_dispatcher_caches()
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    embedding.dimension = 384
    await register_harbor_robot_operations(embedding_service=embedding)
    async with get_sessionmaker()() as session:
        session.add(
            TargetORM(
                tenant_id=_TENANT_A,
                name="harbor-8185",
                aliases=[],
                product="harbor",
                version="2.12.0",
                host=_HOST,
                port=443,
                secret_ref="harbor/harbor-8185",
                auth_model="shared_service_account",
            )
        )
        await session.commit()
    connector = HarborConnector(credentials_loader=_stub_harbor_creds)
    _CONNECTOR_INSTANCE_CACHE[HarborConnector] = connector
    yield connector
    await connector.aclose()
    reset_dispatcher_caches()


def _person(
    sub: str, *, tenant_id: uuid.UUID = _TENANT_A, role: TenantRole = TenantRole.OPERATOR
) -> Operator:
    return Operator(
        sub=sub,
        name=f"User {sub}",
        email=None,
        raw_jwt="hdr.pay.sig",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=PrincipalKind.USER,
    )


# ---------------------------------------------------------------------------
# #8185 — harbor.robot.create approved result keeps safe metadata, never secret
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_harbor_robot_create_approved_result_keeps_metadata_and_never_secret(
    seeded_harbor: HarborConnector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approved harbor.robot.create persists robot id, name, permissions, expiry, Vault place,
    fingerprint, and length on the approval row — and never the minted secret."""
    fake = install_fake_client(monkeypatch, secret={"username": "svc", "password": "svc-pass"})
    fake.sys.default_capabilities = ["create", "read", "update", "patch"]

    harbor_resp = {
        "id": 91,
        "name": "robot$apps+pull-ci",
        "secret": _CANARY_ROBOT_SECRET,
        "expires_at": 1893456000,
        "permissions": [
            {
                "kind": "project",
                "namespace": "apps",
                "access": [{"resource": "repository", "action": "pull"}],
                "unexpected_secret": _CANARY_ROBOT_SECRET,
            }
        ],
    }
    requester = _person("req-8185")
    approver = _person("admin-8185", role=TenantRole.TENANT_ADMIN)
    other_tenant_user = _person("other-8185", tenant_id=_TENANT_B)

    async with get_sessionmaker()() as session:
        with bound_target_view(WHOLE_TENANT):
            target = await resolve_target(session, _TENANT_A, "harbor-8185")

    params = {
        "name": "pull-ci",
        "project": "apps",
        "duration": 30,
        "access": ["pull"],
        "vault_target": f"vault:{_DEST_PATH}#secret",
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.post(_ROBOTS_URL).respond(201, json=harbor_resp)
        parked = await dispatch(
            operator=requester,
            connector_id="harbor-rest-2.x",
            op_id="harbor.robot.create",
            target=target,
            params=params,
        )
        assert parked.status == "awaiting_approval", parked
        req_id = uuid.UUID(parked.extras["approval_request_id"])

        async with get_sessionmaker()() as session:
            await approve_request(session, req_id, operator=approver)
            await session.commit()
        async with get_sessionmaker()() as session:
            row = await session.get(ApprovalRequest, req_id)
            assert row is not None
            res = await resume_dispatch_after_approval(operator=approver, request=row)

    assert res.status == "ok", res
    assert fake.secrets.kv.v2.patch_calls == [
        {"path": _DEST_PATH, "secret": {"secret": _CANARY_ROBOT_SECRET}, "mount_point": "secret"}
    ]

    # Requester reads stored result back via read_approval_result (`meho approvals result`).
    async with get_sessionmaker()() as session:
        stored_row = await read_approval_result(session, operator=requester, request_id=req_id)

    stored_env = stored_row.resume_result
    assert isinstance(stored_env, dict)
    assert stored_env["status"] == "ok"
    assert stored_env.get("extras", {}).get("secret_value_withheld") is not True
    stored_res = stored_env["result"]
    assert isinstance(stored_res, dict)
    assert stored_res["id"] == 91
    assert stored_res["name"] == "robot$apps+pull-ci"
    assert stored_res["duration"] == 30
    assert stored_res["expires_at"] == 1893456000
    assert stored_res["permissions"] == [
        {
            "kind": "project",
            "namespace": "apps",
            "access": [{"resource": "repository", "action": "pull"}],
        }
    ]
    assert stored_res["status"] == "stored"
    assert stored_res["stored_to"]["path"] == _DEST_PATH
    assert stored_res["stored_to"]["field"] == "secret"
    assert len(stored_res["value_fingerprint"]) == 64
    assert stored_res["length"] == len(_CANARY_ROBOT_SECRET)
    assert "secret" not in stored_res

    # Canary secret never appears in result or any column of ApprovalRequest / AuditLog rows.
    async with get_sessionmaker()() as session:
        all_approvals = (await session.scalars(select(ApprovalRequest))).all()
        all_audits = (await session.scalars(select(AuditLog))).all()
    all_columns = [
        {c.name: getattr(row, c.name) for c in type(row).__table__.columns}
        for row in [*all_approvals, *all_audits]
    ]
    everything = json.dumps([res.model_dump(mode="json"), stored_env, all_columns], default=str)
    assert _CANARY_ROBOT_SECRET not in everything

    # Tenant isolation: a caller in Tenant B cannot read Tenant A's stored result.
    async with get_sessionmaker()() as session:
        with pytest.raises(ApprovalNotFoundError):
            await read_approval_result(session, operator=other_tenant_user, request_id=req_id)


@pytest.mark.asyncio
async def test_persist_resume_result_still_withholds_non_vault_mint_and_malformed_robot_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other credential_mint ops and unexpected harbor.robot.create shapes fail closed."""
    written_batches: list[dict[str, Any]] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, statement: Any) -> None:
            written_batches.append(dict(statement.compile().params))

        async def commit(self) -> None:
            return None

    monkeypatch.setattr("meho_backplane.db.engine.get_sessionmaker", lambda: _Session)

    # 1. Another credential_mint op is still completely withheld.
    await persist_resume_result(
        uuid.uuid4(),
        {
            "status": "ok",
            "op_id": "freeipa.host.create",
            "result": {"otp": _CANARY_ROBOT_SECRET},
            "extras": {},
        },
        parked_op_id="freeipa.host.create",
        parked_op_class="credential_mint",
    )
    assert written_batches[-1]["resume_result"]["result"] is None
    assert written_batches[-1]["resume_result"]["extras"]["secret_value_withheld"] is True

    # 2. A harbor.robot.create envelope lacking status='stored' fails closed too.
    await persist_resume_result(
        uuid.uuid4(),
        {
            "status": "ok",
            "op_id": "harbor.robot.create",
            "result": {"secret": _CANARY_ROBOT_SECRET},
            "extras": {},
        },
        parked_op_id="harbor.robot.create",
        parked_op_class="credential_mint",
    )
    assert written_batches[-1]["resume_result"]["result"] is None
    assert written_batches[-1]["resume_result"]["extras"]["secret_value_withheld"] is True

    # 3. Non-null handle, wrong op_id, non-dict stored_to, and unknown status all fail closed.
    valid_ok_result = {
        "id": 91,
        "name": "robot$apps+ci",
        "status": "stored",
        "stored_to": {"kind": "vault_kv", "mount": "secret", "path": _DEST_PATH, "field": "secret"},
        "value_fingerprint": "a" * 64,
        "length": 20,
    }
    for bad_env in (
        {
            "status": "ok",
            "op_id": "harbor.robot.create",
            "handle": {"handle_id": "h-1"},
            "result": valid_ok_result,
            "extras": {},
        },
        {
            "status": "ok",
            "op_id": "other.op",
            "result": valid_ok_result,
            "extras": {},
        },
        {
            "status": "ok",
            "op_id": "harbor.robot.create",
            "result": {**valid_ok_result, "stored_to": "not-a-dict"},
            "extras": {},
        },
        {
            "status": "denied",
            "op_id": "harbor.robot.create",
            "result": valid_ok_result,
            "extras": {},
        },
    ):
        await persist_resume_result(
            uuid.uuid4(),
            bad_env,
            parked_op_id="harbor.robot.create",
            parked_op_class="credential_mint",
        )
        assert written_batches[-1]["resume_result"]["result"] is None
        assert written_batches[-1]["resume_result"]["extras"]["secret_value_withheld"] is True

    # 4. Unexpected extra keys on ok or robot_secret_not_stored error are stripped by projection.
    await persist_resume_result(
        uuid.uuid4(),
        {
            "status": "ok",
            "op_id": "harbor.robot.create",
            "result": {**valid_ok_result, "harmless_smuggle": _CANARY_ROBOT_SECRET},
            "extras": {},
        },
        parked_op_id="harbor.robot.create",
        parked_op_class="credential_mint",
    )
    assert "harmless_smuggle" not in written_batches[-1]["resume_result"]["result"]
    assert written_batches[-1]["resume_result"]["result"]["id"] == 91

    await persist_resume_result(
        uuid.uuid4(),
        {
            "status": "error",
            "op_id": "harbor.robot.create",
            "result": {"robot_id": 7, "robot_deleted": True, "extra_blob": _CANARY_ROBOT_SECRET},
            "extras": {"error_code": "robot_secret_not_stored"},
        },
        parked_op_id="harbor.robot.create",
        parked_op_class="credential_mint",
    )
    assert written_batches[-1]["resume_result"]["result"] == {
        "robot_id": 7,
        "robot_deleted": True,
    }
    assert _CANARY_ROBOT_SECRET not in json.dumps(written_batches, default=str)


# ---------------------------------------------------------------------------
# #8168 — Per-operation HTTP read timeouts and longer --async read timeouts
# ---------------------------------------------------------------------------


@dataclass
class _DummyHttpTarget:
    name: str = "slow-fleet"
    host: str = "fleet.test.invalid"
    port: int | None = 443
    secret_ref: str = "targets/fleet/slow-fleet"
    auth_model: str = AuthModel.SHARED_SERVICE_ACCOUNT.value
    verify_tls: bool = True
    tls_ca_pin: str | None = None
    tls_server_name: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant_id: uuid.UUID = _TENANT_A


class _SlowBackupsConnector(HttpConnector):
    product = "fleet"
    version = "9.0"
    impl_id = "fleet-rest"
    op_timeouts: ClassVar[dict[str, httpx.Timeout]] = {
        "GET:/v1/sddc-lcms/{sddcLcmId}/backups": httpx.Timeout(
            connect=5.0, read=90.0, write=30.0, pool=5.0
        )
    }

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        _ = (target, operator)
        return {"Authorization": "Basic dGVzdDp0ZXN0"}

    async def fingerprint(self, target: Any, operator: Operator | None = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def execute(
        self, operator: Operator, target: Any, op_id: str, params: dict[str, Any]
    ) -> OperationResult:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_dispatch_ingested_passes_per_op_timeout_to_request_json() -> None:
    """Connector op_timeouts overrides the read timeout for known slow ingested GET ops."""
    connector = _SlowBackupsConnector()
    captured: list[Any] = []

    async def _fake_request_json(
        target: Any,
        method: str,
        path: str,
        *,
        operator: Operator,
        params: Any = None,
        json: Any = None,
        extra_headers: Any = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> dict[str, Any]:
        _ = (target, method, path, operator, params, json, extra_headers)
        captured.append(timeout)
        return {"elements": []}

    connector._request_json = _fake_request_json  # type: ignore[method-assign]
    slow_desc = EndpointDescriptor(
        op_id="GET:/v1/sddc-lcms/{sddcLcmId}/backups",
        method="GET",
        path="/v1/sddc-lcms/{sddcLcmId}/backups",
        source_kind="ingested",
        safety_level="safe",
        parameter_schema={
            "type": "object",
            "properties": {"sddcLcmId": {"type": "string", "x-meho-param-loc": "path"}},
        },
    )
    fast_desc = EndpointDescriptor(
        op_id="GET:/v1/sddc-lcms",
        method="GET",
        path="/v1/sddc-lcms",
        source_kind="ingested",
        safety_level="safe",
        parameter_schema={"type": "object", "properties": {}},
    )
    op = _person("op-8168")
    target = _DummyHttpTarget()

    await dispatch_ingested(
        connector=connector,
        descriptor=slow_desc,
        operator=op,
        target=target,
        params={"sddcLcmId": "lcm-1"},
    )
    await dispatch_ingested(
        connector=connector,
        descriptor=fast_desc,
        operator=op,
        target=target,
        params={},
    )

    assert isinstance(captured[0], httpx.Timeout)
    assert captured[0].read == 90.0
    assert captured[0].connect == 5.0
    assert captured[1] is httpx.USE_CLIENT_DEFAULT


@pytest.mark.asyncio
async def test_http_connector_request_json_uses_async_run_timeout_and_preserves_sync_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async background runs raise the HTTP read timeout to 120s; sync calls keep 30s."""
    connector = _SlowBackupsConnector()
    seen_timeouts: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(dict(request.extensions.get("timeout", {})))
        return httpx.Response(200, json={"ok": True})

    fake_client = httpx.AsyncClient(
        base_url="https://fleet.test.invalid",
        transport=httpx.MockTransport(_handler),
        timeout=httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0),
    )

    async def _fake_http_client(_target: Any) -> httpx.AsyncClient:
        return fake_client

    connector._http_client = _fake_http_client  # type: ignore[method-assign]
    op = _person("op-8168-async")
    target = _DummyHttpTarget()

    # 1. Ordinary synchronous call keeps 30s read timeout.
    await connector._request_json(target, "GET", "/v1/sddc-lcms", operator=op)
    assert seen_timeouts[-1]["read"] == 30.0
    assert seen_timeouts[-1]["connect"] == 5.0

    # 2. Explicit per-op timeout (90s) overrides default on sync call.
    await connector._request_json(
        target,
        "GET",
        "/v1/sddc-lcms/1/backups",
        operator=op,
        timeout=connector.op_timeout("GET:/v1/sddc-lcms/{sddcLcmId}/backups"),
    )
    assert seen_timeouts[-1]["read"] == 90.0
    assert seen_timeouts[-1]["connect"] == 5.0

    # 3. Under OperationRunService (--async background run), read timeout rises to 120s.
    svc = OperationRunService()
    run_id = await svc.submit_call(
        op,
        {"connector_id": "fleet-rest-9.0", "op_id": "GET:/v1/sddc-lcms"},
        wrap=lambda _coro: connector._request_json(target, "GET", "/v1/sddc-lcms", operator=op),
    )
    state = svc._store.get(run_id)
    if state is not None:
        await state.task
    assert seen_timeouts[-1]["read"] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert seen_timeouts[-1]["connect"] == 5.0

    # 4. _send_traced and _post_json also honor the async 120s timeout, while explicit per-op wins.
    run_id_2 = await svc.submit_call(
        op,
        {"connector_id": "fleet-rest-9.0", "op_id": "POST:/v1/sddc-lcms/action"},
        wrap=lambda _coro: connector._post_json(
            target, "/v1/sddc-lcms/action", operator=op, json={"k": "v"}
        ),
    )
    state_2 = svc._store.get(run_id_2)
    if state_2 is not None:
        await state_2.task
    assert seen_timeouts[-1]["read"] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert seen_timeouts[-1]["connect"] == 5.0

    async def _run_traced_and_explicit() -> dict[str, Any]:
        await connector._send_traced(fake_client, "GET", "/v1/traced", headers={})
        await connector._request_json(
            target,
            "GET",
            "/v1/sddc-lcms/1/backups",
            operator=op,
            timeout=connector.op_timeout("GET:/v1/sddc-lcms/{sddcLcmId}/backups"),
        )
        return {"status": "ok"}

    run_id_3 = await svc.submit_call(
        op,
        {"connector_id": "fleet-rest-9.0", "op_id": "GET:/v1/traced"},
        wrap=lambda _coro: _run_traced_and_explicit(),
    )
    state_3 = svc._store.get(run_id_3)
    if state_3 is not None:
        await state_3.task
    assert seen_timeouts[-2]["read"] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert seen_timeouts[-1]["read"] == 90.0

    # 5. Observe ContextVar restoration inside the SAME worker context after success, error, cancel.
    import asyncio as _asyncio

    svc._mark_running = AsyncMock(return_value=True)  # type: ignore[method-assign]
    svc._finalize_success = AsyncMock()  # type: ignore[method-assign]
    svc._finalize_failure = AsyncMock()  # type: ignore[method-assign]
    svc._heartbeat_loop = AsyncMock()  # type: ignore[method-assign]

    in_worker_seen: list[float | None] = []

    async def _ok_coro() -> dict[str, Any]:
        in_worker_seen.append(async_operation_read_timeout_var.get())
        return {"status": "ok"}

    await svc._run_to_completion(uuid.uuid4(), op_id="op.ok", owner="w", coro_factory=_ok_coro)
    assert in_worker_seen[-1] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert async_operation_read_timeout_var.get() is None

    async def _boom_coro() -> dict[str, Any]:
        in_worker_seen.append(async_operation_read_timeout_var.get())
        raise RuntimeError("boom")

    await svc._run_to_completion(uuid.uuid4(), op_id="op.err", owner="w", coro_factory=_boom_coro)
    assert in_worker_seen[-1] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert async_operation_read_timeout_var.get() is None

    async def _cancel_coro() -> dict[str, Any]:
        in_worker_seen.append(async_operation_read_timeout_var.get())
        raise _asyncio.CancelledError()

    with pytest.raises(_asyncio.CancelledError):
        await svc._run_to_completion(
            uuid.uuid4(), op_id="op.cancel", owner="w", coro_factory=_cancel_coro
        )
    assert in_worker_seen[-1] == DEFAULT_ASYNC_HTTP_READ_TIMEOUT_SECONDS
    assert async_operation_read_timeout_var.get() is None
    await fake_client.aclose()


@pytest.mark.asyncio
async def test_dispatch_ingested_propagates_timeout_to_post_and_cursor_pages() -> None:
    """Per-op timeout propagates through non-idempotent _post_json and multi-page cursor loops."""
    cursor_profile = ExecutionProfile(
        product="fleet",
        version="9.0",
        auth=AuthSpec(scheme="basic", secret_fields=("username", "password")),
        fingerprint=FingerprintSpec(
            path="/v1/system", version_key="version", version_splitter="none"
        ),
        probe="delegate",
        pagination=PaginationSpec(
            strategy="cursor_token",
            items_key="elements",
            cursor=CursorTokenPagination(req_param="pageToken", resp_field="nextPageToken"),
        ),
        op_read_timeouts={
            "GET:/v1/paged": 75.0,
            "POST:/v1/slow-write": 85.0,
        },
    )

    class _PagedConnector(_SlowBackupsConnector):
        def __init__(self) -> None:
            super().__init__()
            self.profile = cursor_profile

    connector = _PagedConnector()
    get_timeouts: list[Any] = []
    post_timeouts: list[Any] = []
    pages = [
        {"elements": [{"id": 1}], "nextPageToken": "p2"},
        {"elements": [{"id": 2}], "nextPageToken": None},
    ]

    async def _fake_req(
        target: Any,
        method: str,
        path: str,
        *,
        operator: Operator,
        params: Any = None,
        json: Any = None,
        extra_headers: Any = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> dict[str, Any]:
        _ = (target, method, path, operator, params, json, extra_headers)
        get_timeouts.append(timeout)
        return pages.pop(0)

    async def _fake_post(
        target: Any,
        path: str,
        *,
        operator: Operator,
        verb: str = "POST",
        params: Any = None,
        json: Any = None,
        data: Any = None,
        extra_headers: Any = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> dict[str, Any]:
        _ = (target, path, operator, verb, params, json, data, extra_headers)
        post_timeouts.append(timeout)
        return {"accepted": True}

    connector._request_json = _fake_req  # type: ignore[method-assign]
    connector._post_json = _fake_post  # type: ignore[method-assign]
    op = _person("op-8168-pages")
    target = _DummyHttpTarget()

    paged_res = await dispatch_ingested(
        connector=connector,
        descriptor=EndpointDescriptor(
            op_id="GET:/v1/paged",
            method="GET",
            path="/v1/paged",
            source_kind="ingested",
            safety_level="safe",
            parameter_schema={"type": "object", "properties": {}},
        ),
        operator=op,
        target=target,
        params={},
    )
    assert paged_res == {"elements": [{"id": 1}, {"id": 2}], "total": 2}
    assert len(get_timeouts) == 2
    assert all(isinstance(t, httpx.Timeout) and t.read == 75.0 for t in get_timeouts)

    await dispatch_ingested(
        connector=connector,
        descriptor=EndpointDescriptor(
            op_id="POST:/v1/slow-write",
            method="POST",
            path="/v1/slow-write",
            source_kind="ingested",
            safety_level="caution",
            parameter_schema={"type": "object", "properties": {}},
        ),
        operator=op,
        target=target,
        params={},
    )
    assert len(post_timeouts) == 1
    assert isinstance(post_timeouts[0], httpx.Timeout) and post_timeouts[0].read == 85.0

    # Cursor cycle fails closed instead of looping forever.
    async def _cyclic_req(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"elements": [{"id": 1}], "nextPageToken": "same-token"}

    connector._request_json = _cyclic_req  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="repeated token"):
        await dispatch_ingested(
            connector=connector,
            descriptor=EndpointDescriptor(
                op_id="GET:/v1/paged",
                method="GET",
                path="/v1/paged",
                source_kind="ingested",
                safety_level="safe",
                parameter_schema={"type": "object", "properties": {}},
            ),
            operator=op,
            target=target,
            params={},
        )

    # Exceeding page ceiling fails closed without returning a truncated slice.
    counter = 0

    async def _infinite_req(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal counter
        counter += 1
        return {"elements": [{"id": counter}], "nextPageToken": f"tok-{counter}"}

    connector._request_json = _infinite_req  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="exceeded 200 pages"):
        await dispatch_ingested(
            connector=connector,
            descriptor=EndpointDescriptor(
                op_id="GET:/v1/paged",
                method="GET",
                path="/v1/paged",
                source_kind="ingested",
                safety_level="safe",
                parameter_schema={"type": "object", "properties": {}},
            ),
            operator=op,
            target=target,
            params={},
        )
    assert counter == 200


def test_class_op_timeouts_clamped_and_profile_boundaries_enforced() -> None:
    """Class op_timeouts are clamped to shared bounds; profile caps 64 entries and [1, 1800]."""

    class _OversizedConnector(_SlowBackupsConnector):
        op_timeouts: ClassVar[dict[str, httpx.Timeout]] = {
            "GET:/huge": httpx.Timeout(connect=99.0, read=9999.0, write=9999.0, pool=99.0)
        }

    clamped = _OversizedConnector().op_timeout("GET:/huge")
    assert isinstance(clamped, httpx.Timeout)
    assert clamped.connect == 5.0
    assert clamped.pool == 5.0
    assert clamped.read == 1800.0
    assert clamped.write == 1800.0

    # Exact 64 entries and boundary values 1.0 and 1800.0 are accepted.
    ok_map = {f"GET:/op/{i}": 1.0 if i == 0 else 1800.0 for i in range(64)}
    ok_profile = ExecutionProfile(
        product="fleet",
        version="9.0",
        auth=AuthSpec(scheme="basic", secret_fields=("username", "password")),
        fingerprint=FingerprintSpec(
            path="/v1/system", version_key="version", version_splitter="none"
        ),
        probe="delegate",
        pagination=PaginationSpec(strategy="none", items_key="elements"),
        op_read_timeouts=ok_map,
    )
    assert len(ok_profile.op_read_timeouts) == 64

    # 65 entries is rejected.
    with pytest.raises(ValidationError):
        ExecutionProfile(
            product="fleet",
            version="9.0",
            auth=AuthSpec(scheme="basic", secret_fields=("username", "password")),
            fingerprint=FingerprintSpec(
                path="/v1/system", version_key="version", version_splitter="none"
            ),
            probe="delegate",
            pagination=PaginationSpec(strategy="none", items_key="elements"),
            op_read_timeouts={f"GET:/op/{i}": 60.0 for i in range(65)},
        )


def test_execution_profile_op_read_timeouts_validation_and_lookup() -> None:
    """ExecutionProfile validates op_read_timeouts bounds and HttpConnector.op_timeout reads it."""
    profile = ExecutionProfile(
        product="fleet",
        version="9.0",
        auth=AuthSpec(scheme="basic", secret_fields=("username", "password")),
        fingerprint=FingerprintSpec(
            path="/v1/system", version_key="version", version_splitter="none"
        ),
        probe="delegate",
        pagination=PaginationSpec(strategy="none", items_key="elements"),
        op_read_timeouts={"GET:/v1/sddc-lcms/{sddcLcmId}/backups": 90.0},
    )

    class _ProfiledConnector(HttpConnector):
        product = "fleet"
        version = "9.0"
        impl_id = "fleet-profiled"

        def __init__(self) -> None:
            super().__init__()
            self.profile = profile

        async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
            raise NotImplementedError

        async def fingerprint(
            self, target: Any, operator: Operator | None = None
        ) -> FingerprintResult:
            raise NotImplementedError

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def execute(
            self, operator: Operator, target: Any, op_id: str, params: dict[str, Any]
        ) -> OperationResult:
            raise NotImplementedError

    conn = _ProfiledConnector()
    t = conn.op_timeout("GET:/v1/sddc-lcms/{sddcLcmId}/backups")
    assert isinstance(t, httpx.Timeout)
    assert t.read == 90.0
    assert t.connect == 5.0
    assert conn.op_timeout("GET:/v1/other") is None

    # Bad values (out of range, blank key, NaN) fail closed at validation time.
    for bad in (
        {"": 60.0},
        {"GET:/slow": 0.0},
        {"GET:/slow": 5000.0},
        {"GET:/slow": float("nan")},
    ):
        with pytest.raises(ValidationError):
            ExecutionProfile(
                product="fleet",
                version="9.0",
                auth=AuthSpec(scheme="basic", secret_fields=("username", "password")),
                fingerprint=FingerprintSpec(
                    path="/v1/system", version_key="version", version_splitter="none"
                ),
                probe="delegate",
                pagination=PaginationSpec(strategy="none", items_key="elements"),
                op_read_timeouts=bad,
            )
