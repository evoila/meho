# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""End-to-end tests for oversized / multi-message upstream HTTP fault handles (#3830).

Pins the six load-bearing invariants for ``operations/_upstream_error_handle.py``:
1. Multi-message vendor 4xx/5xx errors (e.g. vCenter Supervisor ``INVALID_ARGUMENT``
   with ``messages[]``) and >2 KB bodies spill as redacted JSONFlux document handles
   retrievable via ``run_result_query(..., ResultQuerySpec(path=""))`` and
   ``path="/messages"``.
2. Both ``OperationResult.handle`` / ``extras["upstream_error_handle_id"]`` and the
   synchronous ``audit_log.payload`` (``handle_id`` and
   ``error.upstream_error_handle_id``) link to the stored handle; approval-resumed
   runs preserve the handle on ``ApprovalRequest.resume_result`` owned by the
   original requester.
3. Fake-secret canaries and non-admin ``target.secret_ref`` literals are scrubbed
   before spilling; secret-sending operations (``sends_secret``) and 3xx redirects
   NEVER spill a handle; redaction exceptions fail closed (no spill).
4. Cross-tenant and cross-operator callers receive ``ResultHandleNotFoundError``.
5. Small single-message 4xx errors do not create unnecessary handles; oversized
   raw bodies (>512 KiB) are bounded cleanly with ``raw_truncated=True``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

import meho_backplane.operations._upstream_error_handle as ueh
import meho_backplane.operations.dispatcher as dispatcher_mod
import meho_backplane.operations.result_query as rq
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors import Connector, OperationResult, register_connector_v2
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.connectors.schemas import (
    FetchMore,
    FetchMoreDrillIn,
    ResultHandle,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, Target
from meho_backplane.operations.approval_queue import (
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.operations.result_query import (
    ResultHandleNotFoundError,
    ResultQuerySpec,
    run_result_query,
)
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.settings import get_settings
from tests._agent_grants import give_read_everything

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000003830")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-000000003831")


class _FakeRedis:
    """In-memory async Valkey double for ResultHandleStore."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    async def set(self, name: str, value: Any, ex: int | None = None) -> None:
        del ex
        self.values[name] = value if isinstance(value, bytes) else str(value).encode()

    async def get(self, name: str) -> bytes | None:
        return self.values.get(name)


class _StubConnector(Connector):
    product = "stub"
    version = "1.x"
    impl_id = "stub-http"

    async def fingerprint(self, target: Any) -> dict[str, Any]:
        return {"product": self.product, "version": self.version}

    async def probe(self, target: Any) -> dict[str, Any]:
        return {"ok": True}

    async def execute(
        self, operator: Operator, target: Any, op: str, params: dict[str, Any]
    ) -> OperationResult:
        raise NotImplementedError


class _FakeTarget:
    def __init__(
        self,
        *,
        product: str = "stub",
        version: str = "1.x",
        secret_ref: str | None = None,
    ) -> None:
        self.id = uuid.uuid4()
        self.name = "stub-target"
        self.product = product
        self.version = version
        self.tenant_id = _TENANT_A
        self.secret_ref = secret_ref
        self.preferred_impl_id = None
        self.address = "https://stub.test.invalid"
        self.fqdn = "stub.test.invalid"
        self.extras: dict[str, Any] = {}


def _operator(
    *,
    sub: str = "op-alice",
    tenant_id: uuid.UUID = _TENANT_A,
    role: TenantRole = TenantRole.OPERATOR,
    kind: PrincipalKind = PrincipalKind.USER,
) -> Operator:
    return Operator(
        sub=sub,
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=kind,
    )


_NEXT_ERROR: BaseException | None = None


async def _raise_next_error(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    del operator, target, params
    assert _NEXT_ERROR is not None
    raise _NEXT_ERROR


def _http_error(
    status: int, payload: Any, *, raw_bytes: bytes | None = None
) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://stub.test.invalid/api/vcenter/namespaces")
    if raw_bytes is not None:
        resp = httpx.Response(status, content=raw_bytes, request=req)
    else:
        resp = httpx.Response(status, json=payload, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


@pytest.fixture
def wired_store(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeRedis, ResultHandleStore]:
    redis = _FakeRedis()
    store = ResultHandleStore(redis)  # type: ignore[arg-type]
    reducer = JsonFluxReducer(store=store)
    monkeypatch.setattr(dispatcher_mod, "_DEFAULT_REDUCER", reducer)
    monkeypatch.setattr(rq, "get_result_handle_store", lambda: store)
    return redis, store


@pytest.fixture
async def register_stub_op() -> Any:
    register_connector_v2(product="stub", version="1.x", impl_id="stub-http", cls=_StubConnector)

    async def _register(
        op_id: str,
        *,
        tags: list[str] | None = None,
        safety_level: str = "safe",
        requires_approval: bool = False,
    ) -> None:
        embed = AsyncMock()
        embed.encode_one.return_value = [0.0] * 384
        await register_typed_operation(
            product="stub",
            version="1.x",
            impl_id="stub-http",
            op_id=op_id,
            handler=_raise_next_error,
            summary="Stub op for upstream error handle tests.",
            description="Raises a synthetic HTTPStatusError.",
            parameter_schema={"type": "object"},
            safety_level=safety_level,
            requires_approval=requires_approval,
            tags=tags or [],
            when_to_use=None,
            embedding_service=embed,
        )

    return _register


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_multi_message_400_over_2kb_spills_redacted_handle_and_links_audit(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
) -> None:
    """vCenter-style multi-message 400 > 2 KB spills to JSONFlux, links audit, and reads back."""
    canary = "ghp_" + "SyntheticCanaryToken9876543210abcdef"
    secret_ref = "secret/data/tenants/t1/vcenter-admin-creds"
    body = {
        "error_type": "INVALID_ARGUMENT",
        "messages": [
            {
                "id": "vapi.msg.1",
                "default_message": f"Invalid field alpha with token {canary} " + ("A" * 1600),
            },
            {
                "id": "vapi.msg.2",
                "default_message": f"Invalid storage policy citing {secret_ref} " + ("B" * 900),
            },
            {
                "id": "vapi.msg.3",
                "default_message": (
                    "Final validation failure: network CIDR overlaps existing subnet."
                ),
            },
        ],
    }

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(400, body)
    await register_stub_op("stub.namespace.create")
    target = _FakeTarget(secret_ref=secret_ref)
    alice = _operator(
        sub="op-alice",
        tenant_id=_TENANT_A,
        role=TenantRole.OPERATOR,
        kind=PrincipalKind.USER,
    )

    res = await dispatch(
        operator=alice,
        connector_id="stub-http-1.x",
        op_id="stub.namespace.create",
        target=target,
        params={},
    )

    assert res.status == "error"
    assert res.handle is not None
    handle_id = res.handle.handle_id
    assert res.extras["upstream_error_handle_id"] == str(handle_id)
    assert res.extras["upstream_messages_count"] == 3
    assert res.audit_id is not None

    # Audit row carries both handle_id and error.upstream_error_handle_id, zero canary leak.
    async with get_sessionmaker()() as session:
        audit_row = (
            await session.execute(select(AuditLog).where(AuditLog.id == res.audit_id))
        ).scalar_one()
    payload = audit_row.payload
    assert payload["handle_id"] == str(handle_id)
    assert payload["error"]["upstream_error_handle_id"] == str(handle_id)
    assert canary not in json.dumps(payload)

    # Full messages retrievable via result_query(path="/extracted/messages") and root document.
    msg_out = await run_result_query(
        alice,
        handle_id,
        ResultQuerySpec(path="/extracted/messages"),
    )
    assert len(msg_out["rows"]) == 3
    joined = "\n".join(str(r) for r in msg_out["rows"])
    assert "Final validation failure: network CIDR overlaps existing subnet." in joined
    assert canary not in joined

    doc_out = await run_result_query(
        alice,
        handle_id,
        ResultQuerySpec(path=""),
    )
    assert isinstance(doc_out["value"], dict)
    assert doc_out["value"]["http_status"] == 400
    assert canary not in json.dumps(doc_out["value"])

    # Tenant & operator isolation: 2nd tenant and 2nd operator in same tenant are refused.
    bob_same_tenant = _operator(sub="op-bob", tenant_id=_TENANT_A)
    other_tenant = _operator(sub="op-alice", tenant_id=_TENANT_B)
    with pytest.raises(ResultHandleNotFoundError):
        await run_result_query(
            bob_same_tenant,
            handle_id,
            ResultQuerySpec(path="/extracted/messages"),
        )
    with pytest.raises(ResultHandleNotFoundError):
        await run_result_query(
            other_tenant,
            handle_id,
            ResultQuerySpec(path="/extracted/messages"),
        )


@pytest.mark.asyncio
async def test_approved_resume_binds_error_handle_to_original_requester(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
) -> None:
    """Real approval-queue resume persists error handle on resume_result, owned by requester,
    and hides target.secret_ref from both the audit row and stored document."""
    secret_ref = "secret/data/tenants/t1/vcenter-agent-hidden"
    body = {
        "message": "Validation failed",
        "errors": [
            {"field": "cpu", "message": f"CPU limit exceeds cluster quota ({secret_ref})"},
            {"field": "memory", "message": "Memory limit must be a multiple of 256 MiB"},
        ],
    }

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(422, body)
    await register_stub_op(
        "stub.vm.resize",
        safety_level="caution",
        requires_approval=True,
    )
    target_row = Target(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        name="stub-real-target",
        product="stub",
        version="1.x",
        host="stub.test.invalid",
        fqdn="stub.test.invalid",
        secret_ref=secret_ref,
        extras={},
    )
    async with get_sessionmaker()() as session:
        session.add(target_row)
        await session.commit()

    requester = _operator(
        sub="op-agent-requester",
        tenant_id=_TENANT_A,
        kind=PrincipalKind.AGENT,
    )
    approver = _operator(sub="op-approver", tenant_id=_TENANT_A, role=TenantRole.TENANT_ADMIN)

    # Give the agent a real grant, park the call as that agent, then approve and resume.
    await give_read_everything(_TENANT_A, requester.sub)
    park_res = await dispatch(
        operator=requester,
        connector_id="stub-http-1.x",
        op_id="stub.vm.resize",
        target=target_row,
        params={},
    )
    assert park_res.status == "awaiting_approval", park_res
    req_id = uuid.UUID(park_res.extras["approval_request_id"])

    async with get_sessionmaker()() as session:
        approved_row = await approve_request(
            session,
            req_id,
            operator=approver,
            reason="approved for resize check",
        )
        await session.commit()
    res = await resume_dispatch_after_approval(
        operator=approver,
        request=approved_row,
    )

    assert res.status == "error"
    assert res.handle is not None
    handle_id = res.handle.handle_id
    assert res.audit_id is not None

    # ApprovalRequest.resume_result persists the handle and hides secret_ref.
    async with get_sessionmaker()() as session:
        refreshed = await session.get(ApprovalRequest, req_id)
        audit_row = (
            await session.execute(select(AuditLog).where(AuditLog.id == res.audit_id))
        ).scalar_one()
    assert refreshed is not None and refreshed.resume_result is not None
    assert refreshed.resume_result["handle"]["handle_id"] == str(handle_id)
    assert secret_ref not in json.dumps(refreshed.resume_result)
    assert audit_row.payload["handle_id"] == str(handle_id)
    assert secret_ref not in json.dumps(audit_row.payload)

    # Original requester can read every vendor error; secret_ref is hidden in stored doc too.
    out = await run_result_query(
        requester,
        handle_id,
        ResultQuerySpec(path="/extracted/messages"),
    )
    assert out["rows"] == [
        {"value": "CPU limit exceeds cluster quota (the target's secret)"},
        {"value": "Memory limit must be a multiple of 256 MiB"},
    ]
    assert secret_ref not in json.dumps(out)
    with pytest.raises(ResultHandleNotFoundError):
        await run_result_query(
            approver,
            handle_id,
            ResultQuerySpec(path="/extracted/messages"),
        )


@pytest.mark.asyncio
async def test_secret_sending_op_never_spills_upstream_error_handle(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
) -> None:
    """Operations that send a secret (e.g. credential_write) NEVER spill vendor error text."""
    redis, _store = wired_store
    body = {
        "messages": [
            {"default_message": "Secret write rejected: " + ("X" * 2500)},
            {"default_message": "Second detail"},
        ]
    }

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(400, body)
    await register_stub_op("stub.secret.set", tags=["credential_write"])
    res = await dispatch(
        operator=_operator(),
        connector_id="stub-http-1.x",
        op_id="stub.secret.set",
        target=_FakeTarget(),
        params={},
    )

    assert res.status == "error"
    assert res.extras["error_code"] != "handler_unreachable"
    assert res.handle is None
    assert "upstream_error_handle_id" not in res.extras
    assert redis.values == {}


@pytest.mark.asyncio
async def test_redaction_failure_fails_closed_without_spilling(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If redact_error_payload raises, fail closed: spill nothing, keep normal error result."""
    redis, _store = wired_store

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(400, {"messages": [{"default_message": "M" * 2500}]})
    monkeypatch.setattr(
        ueh, "redact_error_payload", lambda _obj: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    await register_stub_op("stub.redaction.fail")
    res = await dispatch(
        operator=_operator(),
        connector_id="stub-http-1.x",
        op_id="stub.redaction.fail",
        target=_FakeTarget(),
        params={},
    )

    assert res.status == "error"
    assert res.extras["error_code"] != "handler_unreachable"
    assert res.handle is None
    assert "upstream_error_handle_id" not in res.extras
    assert redis.values == {}


@pytest.mark.asyncio
async def test_small_single_message_400_and_3xx_redirect_do_not_spill(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
) -> None:
    """Small 1-message 400 and 3xx redirects produce no handle."""
    redis, _store = wired_store

    global _NEXT_ERROR
    await register_stub_op("stub.small.400")
    await register_stub_op("stub.redirect.302")

    _NEXT_ERROR = _http_error(400, {"message": "Name is required"})
    res_small = await dispatch(
        operator=_operator(),
        connector_id="stub-http-1.x",
        op_id="stub.small.400",
        target=_FakeTarget(),
        params={},
    )
    _NEXT_ERROR = _http_error(302, {"messages": [{"default_message": "R" * 3000}]})
    res_redir = await dispatch(
        operator=_operator(),
        connector_id="stub-http-1.x",
        op_id="stub.redirect.302",
        target=_FakeTarget(),
        params={},
    )

    assert res_small.status == "error"
    assert res_small.extras["error_code"] != "handler_unreachable"
    assert res_small.handle is None
    assert res_redir.status == "error"
    assert res_redir.extras["error_code"] != "handler_unreachable"
    assert res_redir.handle is None
    assert redis.values == {}


@pytest.mark.asyncio
async def test_oversized_raw_body_over_128kib_is_bounded_and_marked_truncated(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
) -> None:
    """Bodies larger than MAX_UPSTREAM_ERROR_BYTES (128 KiB) are capped with raw_truncated=True."""
    huge_raw = b"E" * (ueh.MAX_UPSTREAM_ERROR_BYTES + 4096)

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(500, None, raw_bytes=huge_raw)
    await register_stub_op("stub.huge.500")
    alice = _operator()
    res = await dispatch(
        operator=alice,
        connector_id="stub-http-1.x",
        op_id="stub.huge.500",
        target=_FakeTarget(),
        params={},
    )

    assert res.status == "error"
    assert res.handle is not None
    doc_out = await run_result_query(
        alice,
        res.handle.handle_id,
        ResultQuerySpec(path="/upstream_error"),
    )
    assert isinstance(doc_out["value"], dict)
    assert doc_out["value"]["raw_truncated"] is True
    assert len(doc_out["value"]["raw_body"]) <= ueh.MAX_UPSTREAM_ERROR_BYTES


@pytest.mark.asyncio
async def test_store_failure_and_unavailable_handle_degrade_without_advertising_broken_id(
    wired_store: tuple[_FakeRedis, ResultHandleStore],
    register_stub_op: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If reducer.reduce raises or returns drill_in.available=False, error + audit still succeed
    with handle=None and no upstream_error_handle_id."""

    class _BoomReducer:
        async def reduce(self, payload: Any, schema: Any, context: dict[str, Any]) -> Any:
            del payload, schema, context
            raise RuntimeError("valkey down")

    class _UnavailableReducer:
        async def reduce(self, payload: Any, schema: Any, context: dict[str, Any]) -> Any:
            del payload, schema, context
            unavail = ResultHandle(
                handle_id=uuid.uuid4(),
                summary_md="unavailable",
                schema_={},
                total_rows=0,
                sample_rows=[],
                fetch_more=FetchMore(
                    drill_in=FetchMoreDrillIn(
                        available=False,
                        reason="admission_limit_exceeded",
                        rationale="Admission limit exceeded; document not stored.",
                    )
                ),
            )
            return {}, unavail

    global _NEXT_ERROR
    _NEXT_ERROR = _http_error(400, {"messages": [{"default_message": "X" * 2500}]})
    await register_stub_op("stub.store.fail")

    for fake_reducer in (_BoomReducer(), _UnavailableReducer()):
        monkeypatch.setattr(dispatcher_mod, "_DEFAULT_REDUCER", fake_reducer)
        res = await dispatch(
            operator=_operator(),
            connector_id="stub-http-1.x",
            op_id="stub.store.fail",
            target=_FakeTarget(),
            params={},
        )
        assert res.status == "error"
        assert res.extras["error_code"] != "handler_unreachable"
        assert res.handle is None
        assert "upstream_error_handle_id" not in res.extras
        assert res.audit_id is not None
        async with get_sessionmaker()() as session:
            audit_row = (
                await session.execute(select(AuditLog).where(AuditLog.id == res.audit_id))
            ).scalar_one()
        assert "handle_id" not in audit_row.payload
        assert "upstream_error_handle_id" not in audit_row.payload.get("error", {})
