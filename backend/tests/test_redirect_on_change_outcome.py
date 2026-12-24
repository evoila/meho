# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""End-to-end tests for post-redirect outcome resolution after a change.

Covers all 11 acceptance scenarios:
1. POST + 303 to an enabled safe GET operation: 1 change, 1 read, status ok,
   child audit row linked by parent_audit_id, trace has 2 spans with own methods.
2. 303 with no match, two matches, GET needing approval, non-safe GET, or GET
   without an agent grant: 0 reads, falls back to redirect-on-change message.
3. 303 to another origin: 0 reads.
4. DELETE + 301/302 with read-back 404 or 410: ``execution_outcome == "changed"``.
5. DELETE + 301/302 with read-back 200: stays ``uncertain`` with "can finish later"
   text, NEVER ``not_changed``.
6. DELETE + 302 with read-back 500, timeout, or no GET op: stays ``uncertain``.
7. Generic PUT, PATCH, POST + 301/302: 0 extra reads, stays ``uncertain``.
8. Typed read-back hooks (phpIPAM reserve/release, Keycloak authflow/required
   actions) + 302: ``verified`` -> ``changed``, ``not_verified`` -> ``not_changed``,
   ``unknown`` -> ``uncertain``.
9. Every scenario sends the change at most once and runs at most one extra read.
10. Approved run (``_approved=True``) of DELETE + 302 with 404 read-back shows
    ``changed`` in ``resume_outcome_from_envelope`` and creates 0 new approvals.
11. Console ``project_outcome`` and MCP ``_outcome_to_dict`` expose ``changed``
    and ``not_changed`` with plain labels and treat unknown values safely.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from meho_backplane.agents.grant_schemas import AgentGrantCreate, GrantPrincipalKind, GrantVerdict
from meho_backplane.agents.grants import AgentGrantService
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.keycloak.connector import KeycloakConnector
from meho_backplane.connectors.keycloak.ops_authflow_schemas import ENSURE_APPROVAL_FLOW_OP_ID
from meho_backplane.connectors.keycloak.ops_user_required_actions import (
    REQUIRED_ACTIONS_UPDATE_OP_ID,
)
from meho_backplane.connectors.phpipam.connector import PhpipamConnector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    DispatchTrace,
    DispatchTraceSpan,
    EndpointDescriptor,
    OperationPolicyOverride,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.mcp.tools.approvals import _outcome_to_dict
from meho_backplane.operations import dispatch, reset_dispatcher_caches, set_default_reducer
from meho_backplane.operations._dispatch import session_retry
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
from meho_backplane.operations._redirect_outcome import (
    get_redirect_read_back,
    match_path_template,
)
from meho_backplane.operations.approval_outcome import (
    ResumeOutcome,
    resume_outcome_from_envelope,
)
from meho_backplane.operations.approval_queue import ResumeRequester, resume_requester_var
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.operations.uncertain_outcome import (
    CHANGED_OUTCOME,
    NOT_CHANGED_OUTCOME,
    UNCERTAIN_OUTCOME,
    envelope_is_uncertain,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.approvals.render import project_outcome

_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000001747")
_HOST = "127.0.0.1"
_PORT = 18447
_BASE_URL = f"http://{_HOST}:{_PORT}"
_PRODUCT = "redirdemo"
_VERSION = "1.x"
_IMPL_ID = "redirdemo-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"


class _MockHttpConnector(HttpConnector):
    product = _PRODUCT
    version = _VERSION
    impl_id = _IMPL_ID
    names_its_logins = True
    accepts_ingested_operations = True
    _handler: Any = None
    _mount_prefix: str = ""

    def _base_url(self, target: Any) -> str:
        return _BASE_URL

    async def mount_op_path(self, target: Any, path: str, operator: Operator) -> str:
        if not self._mount_prefix:
            return path
        return f"{self._mount_prefix}{path}"

    def _build_http_client(self, target: Any) -> httpx.AsyncClient:
        from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

        client = _SameOriginRedirectClient(
            base_url=self._base_url(target),
            transport=httpx.MockTransport(self._handler),
        )
        client.change_rule = True
        return client

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        return {"Authorization": "Bearer stub-token"}

    async def fingerprint(self, target: Any) -> FingerprintResult:
        return FingerprintResult(reachable=True, product=_PRODUCT, version=_VERSION)

    async def probe(self, target: Any) -> bool:
        return True

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:
        raise NotImplementedError


def _op(
    *,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    kind: PrincipalKind = PrincipalKind.USER,
    sub: str = "operator-1",
) -> Operator:
    return Operator(
        sub=sub,
        email=f"{sub}@example.test",
        roles=frozenset({role.value}),
        raw_jwt="stub-jwt",
        tenant_id=_TENANT_ID,
        tenant_role=role,
        principal_kind=kind,
        client_id=sub if kind is PrincipalKind.AGENT else None,
        auth_time=int(datetime.now(UTC).timestamp()),
    )


def _requester_for(op: Operator) -> ResumeRequester:
    return ResumeRequester(
        sub=op.sub,
        act=None,
        name=op.email,
        kind=op.principal_kind.value,
        subject={
            "principal_kind": op.principal_kind.value,
            "tenant_role": op.tenant_role.value,
            "platform_admin": op.platform_admin,
            "client_id": op.client_id,
            "mcp_profile": None,
        },
        caller_kind="person" if op.principal_kind is PrincipalKind.USER else "service_agent",
    )


@contextmanager
def _approved_as(requester: Operator) -> Iterator[None]:
    token = resume_requester_var.set(_requester_for(requester))
    try:
        yield
    finally:
        resume_requester_var.reset(token)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("REDIRECT_ON_CHANGE_RESULT", "true")
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://kc.example.test/realms/demo")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    yield
    _MockHttpConnector._mount_prefix = ""
    _CONNECTOR_INSTANCE_CACHE.pop(_MockHttpConnector, None)
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()


@pytest_asyncio.fixture
async def _seeded_target() -> AsyncIterator[TargetORM]:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s, s.begin():
        if await s.get(Tenant, _TENANT_ID) is None:
            s.add(
                Tenant(
                    id=_TENANT_ID,
                    slug="redir-tenant",
                    name="Redir Tenant",
                    flight_recorder_enabled=True,
                    created_at=now,
                )
            )
        target = TargetORM(
            id=uuid.uuid4(),
            tenant_id=_TENANT_ID,
            name="demo-target",
            aliases=[],
            product=_PRODUCT,
            version=_VERSION,
            host=_HOST,
            port=_PORT,
            secret_ref="tenants/redir/demo-target",
            auth_model="shared_service_account",
            vpn_required=False,
            verify_tls=False,
            extras={"scheme": "http"},
            preferred_impl_id=_IMPL_ID,
            created_at=now,
            updated_at=now,
        )
        s.add(target)
    yield target


async def _add_ingested_op(
    *,
    op_id: str,
    method: str,
    path: str,
    safety_level: str = "safe",
    requires_approval: bool = False,
    is_enabled: bool = True,
    param_names: tuple[str, ...] = (),
    query_names: tuple[str, ...] = (),
) -> EndpointDescriptor:
    props: dict[str, Any] = {
        name: {"type": "string", "x-meho-param-loc": "path"} for name in param_names
    }
    for qname in query_names:
        props[qname] = {"type": "string", "x-meho-param-loc": "query"}
    schema: dict[str, Any] = {
        "type": "object",
        "properties": props,
        "required": list(param_names),
        "additionalProperties": False,
    }
    is_read = method.upper() == "GET" and safety_level == "safe"
    row = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=_TENANT_ID,
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        op_id=op_id,
        source_kind="ingested",
        method=method,
        path=path,
        summary=f"{method} {path}",
        description=f"{method} {path}",
        parameter_schema=schema,
        response_schema={"type": "object"},
        safety_level=safety_level,
        requires_approval=requires_approval,
        is_enabled=is_enabled,
        effect="read" if is_read else "change",
        deletes=method.upper() == "DELETE",
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        tags=[],
    )
    async with get_sessionmaker()() as s, s.begin():
        s.add(row)
    return row


def _wire_connector(handler: Any) -> _MockHttpConnector:
    _MockHttpConnector._handler = staticmethod(handler)
    register_connector_v2(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        cls=_MockHttpConnector,
    )
    conn = _MockHttpConnector()
    _CONNECTOR_INSTANCE_CACHE[_MockHttpConnector] = conn
    return conn


def test_match_path_template_extracts_params_and_rejects_bad_paths() -> None:
    assert match_path_template("/jobs/{id}", "/jobs/42") == {"id": "42"}
    assert match_path_template("/tenants/{t}/jobs/{id}", "/tenants/acme/jobs/7") == {
        "t": "acme",
        "id": "7",
    }
    assert match_path_template("/jobs/{id}", "/jobs/..") is None
    assert match_path_template("/jobs/{id}", "/jobs/a%2Fb") is None
    assert match_path_template("/jobs/{id}", "/other/42") is None


@pytest.mark.asyncio
async def test_303_reads_matching_safe_get_links_audit_and_traces_both_methods(
    _seeded_target: TargetORM,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/jobs":
            return httpx.Response(303, headers={"Location": "/jobs/42?detail=short"})
        if request.method == "GET" and request.url.path == "/jobs/42":
            return httpx.Response(200, json={"job_id": "42", "state": "done"})
        return httpx.Response(500)

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.jobs.create",
        method="POST",
        path="/jobs",
        safety_level="caution",
        requires_approval=False,
    )
    await _add_ingested_op(
        op_id="demo.jobs.get",
        method="GET",
        path="/jobs/{id}",
        safety_level="safe",
        requires_approval=False,
        param_names=("id",),
        query_names=("detail",),
    )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert res.status == "ok", res
    assert res.result == {"job_id": "42", "state": "done"}
    assert res.extras["http_status"] == 303
    assert "/jobs/42" in res.extras["hint"]
    assert "demo.jobs.get" in res.extras["hint"]
    assert "execution_outcome" not in res.extras
    assert calls == [("POST", "/jobs"), ("GET", "/jobs/42")]

    # Parent and child audit rows linked via parent_audit_id.
    async with get_sessionmaker()() as s:
        parent_row = (
            await s.scalars(select(AuditLog).where(AuditLog.path == "demo.jobs.create"))
        ).one()
        child_row = (
            await s.scalars(select(AuditLog).where(AuditLog.path == "demo.jobs.get"))
        ).one()
        assert child_row.parent_audit_id == parent_row.id
        assert parent_row.payload["redirect_http_status"] == 303
        assert parent_row.payload["redirect_read_path"] == "/jobs/42"

        trace = (
            await s.scalars(select(DispatchTrace).where(DispatchTrace.tenant_id == _TENANT_ID))
        ).one()
        spans = list(
            (
                await s.scalars(
                    select(DispatchTraceSpan)
                    .where(DispatchTraceSpan.trace_id == trace.id)
                    .order_by(DispatchTraceSpan.seq.asc())
                )
            ).all()
        )
        vendor_methods = [
            sp.attributes.get("method") for sp in spans if sp.span_kind == "vendor_call"
        ]
        assert vendor_methods == ["POST", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["no_match", "two_matches", "non_safe_get", "approval_override", "other_origin", "no_grant"],
)
async def test_303_does_not_read_when_unmatched_ambiguous_unsafe_unapproved_cross_origin_or_denied(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    calls: list[tuple[str, str]] = []
    location = "https://other.example.test/jobs/42" if case == "other_origin" else "/jobs/42"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(303, headers={"Location": location})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.jobs.create",
        method="POST",
        path="/jobs",
        safety_level="caution",
        requires_approval=False,
    )
    if case == "two_matches":
        await _add_ingested_op(
            op_id="demo.jobs.get1", method="GET", path="/jobs/{id}", param_names=("id",)
        )
        await _add_ingested_op(
            op_id="demo.jobs.get2", method="GET", path="/jobs/{job_id}", param_names=("job_id",)
        )
    elif case == "non_safe_get":
        await _add_ingested_op(
            op_id="demo.jobs.secret_get",
            method="GET",
            path="/jobs/{id}",
            safety_level="dangerous",
            requires_approval=True,
            param_names=("id",),
        )
    elif case in ("approval_override", "other_origin", "no_grant"):
        await _add_ingested_op(
            op_id="demo.jobs.get",
            method="GET",
            path="/jobs/{id}",
            safety_level="safe",
            param_names=("id",),
        )

    operator = _op()
    if case == "approval_override":
        async with get_sessionmaker()() as s, s.begin():
            s.add(
                OperationPolicyOverride(
                    tenant_id=_TENANT_ID,
                    product=_PRODUCT,
                    version=_VERSION,
                    impl_id=_IMPL_ID,
                    op_id="demo.jobs.get",
                    safety_level="dangerous",
                    requires_approval=True,
                    set_by_sub=operator.sub,
                    set_at=datetime.now(UTC),
                )
            )
    elif case == "no_grant":
        monkeypatch.setenv("AGENT_GRANT_REQUIRED", "true")
        get_settings.cache_clear()
        operator = _op(role=TenantRole.OPERATOR, kind=PrincipalKind.AGENT, sub="agent-1")
        # Grant only the POST op, NOT demo.jobs.get!
        await AgentGrantService().grant(
            tenant_id=_TENANT_ID,
            created_by_sub="admin-1",
            payload=AgentGrantCreate(
                principal_sub="agent-1",
                principal_kind=GrantPrincipalKind.USER_AGENT,
                op_pattern="demo.jobs.create",
                verdict=GrantVerdict.AUTO_EXECUTE,
            ),
        )

    with _approved_as(operator):
        res = await dispatch(
            operator=operator,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert res.status == "error"
    assert res.extras.get("http_status") == 303
    assert res.extras.get("execution_outcome") == UNCERTAIN_OUTCOME
    assert calls == [("POST", "/jobs")]  # zero extra reads


@pytest.mark.asyncio
@pytest.mark.parametrize(("redirect_status", "read_status"), [(301, 404), (302, 410)])
async def test_delete_301_302_with_404_or_410_readback_confirms_changed(
    _seeded_target: TargetORM,
    redirect_status: int,
    read_status: int,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(redirect_status, headers={"Location": "/items/99"})
        return httpx.Response(read_status, json={"detail": "gone"})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.items.delete",
        method="DELETE",
        path="/items/{id}",
        safety_level="dangerous",
        requires_approval=True,
        param_names=("id",),
    )
    await _add_ingested_op(
        op_id="demo.items.get",
        method="GET",
        path="/items/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.items.delete",
            target=_seeded_target,
            params={"id": "99"},
            _approved=True,
        )
    assert res.status == "ok", res
    assert res.extras["execution_outcome"] == CHANGED_OUTCOME
    assert res.extras["http_status"] == redirect_status
    assert str(read_status) in res.extras["hint"]
    assert calls == [("DELETE", "/items/99"), ("GET", "/items/99")]

    # Approved run creates zero new approval requests and surfaces "changed" in outcome summary.
    async with get_sessionmaker()() as s:
        approval_count = await s.scalar(select(func.count(ApprovalRequest.id)))
    assert approval_count == 0
    summary = resume_outcome_from_envelope(res.model_dump(mode="json"))
    assert summary.execution_outcome == CHANGED_OUTCOME
    assert not envelope_is_uncertain(res.model_dump(mode="json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("read_case", ["200", "500", "timeout", "no_get"])
async def test_delete_302_non_gone_readback_stays_uncertain_never_not_changed(
    _seeded_target: TargetORM,
    read_case: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(302, headers={"Location": "/items/99"})
        if read_case == "200":
            return httpx.Response(200, json={"id": "99"})
        if read_case == "500":
            return httpx.Response(500, json={"error": "boom"})
        raise httpx.ReadTimeout("timed out", request=request)

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.items.delete",
        method="DELETE",
        path="/items/{id}",
        safety_level="dangerous",
        requires_approval=True,
        param_names=("id",),
    )
    if read_case != "no_get":
        await _add_ingested_op(
            op_id="demo.items.get",
            method="GET",
            path="/items/{id}",
            safety_level="safe",
            param_names=("id",),
        )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.items.delete",
            target=_seeded_target,
            params={"id": "99"},
            _approved=True,
        )
    assert res.status == "error"
    assert res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    assert res.extras["execution_outcome"] != NOT_CHANGED_OUTCOME
    if read_case == "200":
        assert "can finish later" in (res.error or "")
        assert calls == [("DELETE", "/items/99"), ("GET", "/items/99")]
    elif read_case == "no_get":
        assert calls == [("DELETE", "/items/99")]
    else:
        assert calls[0] == ("DELETE", "/items/99")
        assert sum(1 for m, _ in calls if m == "DELETE") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "PATCH", "POST"])
async def test_generic_put_patch_post_301_302_makes_no_read_and_stays_uncertain(
    _seeded_target: TargetORM,
    method: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(302, headers={"Location": "/items/99"})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id=f"demo.items.{method.lower()}",
        method=method,
        path="/items/{id}",
        safety_level="caution",
        param_names=("id",),
    )
    await _add_ingested_op(
        op_id="demo.items.get",
        method="GET",
        path="/items/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    res = await dispatch(
        operator=_op(),
        connector_id=_CONNECTOR_ID,
        op_id=f"demo.items.{method.lower()}",
        target=_seeded_target,
        params={"id": "99"},
        _approved=True,
    )
    assert res.status == "error"
    assert res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    assert calls == [(method, "/items/99")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_id", "verdict", "expected_status", "expected_outcome", "expected_sure"),
    [
        ("phpipam.address.reserve", "verified", "ok", CHANGED_OUTCOME, True),
        ("phpipam.address.reserve", "not_verified", "error", NOT_CHANGED_OUTCOME, True),
        ("phpipam.address.reserve", "unknown", "error", UNCERTAIN_OUTCOME, True),
        ("phpipam.address.release", "verified", "ok", CHANGED_OUTCOME, False),
        ("phpipam.address.release", "not_verified", "error", UNCERTAIN_OUTCOME, False),
        ("phpipam.address.release", "unknown", "error", UNCERTAIN_OUTCOME, False),
        (ENSURE_APPROVAL_FLOW_OP_ID, "verified", "ok", CHANGED_OUTCOME, False),
        (ENSURE_APPROVAL_FLOW_OP_ID, "not_verified", "error", UNCERTAIN_OUTCOME, False),
        (ENSURE_APPROVAL_FLOW_OP_ID, "unknown", "error", UNCERTAIN_OUTCOME, False),
        (REQUIRED_ACTIONS_UPDATE_OP_ID, "verified", "ok", CHANGED_OUTCOME, True),
        (REQUIRED_ACTIONS_UPDATE_OP_ID, "not_verified", "error", NOT_CHANGED_OUTCOME, True),
        (REQUIRED_ACTIONS_UPDATE_OP_ID, "unknown", "error", UNCERTAIN_OUTCOME, True),
    ],
)
async def test_typed_read_back_hooks_map_verified_not_verified_and_unknown(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    verdict: str,
    expected_status: str,
    expected_outcome: str,
    expected_sure: bool,
) -> None:
    # Ensure both connectors are imported so their read-back hooks are registered.
    _ = (PhpipamConnector, KeycloakConnector)
    hook = get_redirect_read_back(op_id)
    assert hook is not None, f"missing read-back hook for {op_id}"
    assert hook.not_verified_is_sure is expected_sure

    hook_calls = 0

    async def fake_check(_conn: Any, _op: Any, _target: Any, _params: Any) -> Any:
        nonlocal hook_calls
        hook_calls += 1
        return verdict

    from meho_backplane.operations import _redirect_outcome

    monkeypatch.setitem(
        _redirect_outcome._READ_BACK_HOOKS,
        op_id,
        _redirect_outcome.ReadBackHook(check=fake_check, not_verified_is_sure=expected_sure),
    )

    req = httpx.Request("POST", f"{_BASE_URL}/write")
    resp = httpx.Response(302, request=req, headers={"Location": "/elsewhere"})
    http_exc = httpx.HTTPStatusError("302", request=req, response=resp)

    desc = await _add_ingested_op(
        op_id=op_id,
        method="POST",
        path="/write",
        safety_level="dangerous",
        requires_approval=True,
    )
    resolution = await _redirect_outcome.resolve_redirect_on_change(
        http_exc=http_exc,
        op_id=op_id,
        descriptor=desc,
        connector_instance=object(),  # type: ignore[arg-type]
        operator=_op(),
        target=_seeded_target,
        params={},
        audit_id=uuid.uuid4(),
        duration_ms=5.0,
        op_sends_secret=False,
    )
    assert hook_calls == 1
    if expected_outcome == UNCERTAIN_OUTCOME:
        assert resolution is None
    else:
        assert resolution is not None
        assert resolution.result.status == expected_status
        assert resolution.result.extras["execution_outcome"] == expected_outcome
        if expected_outcome == NOT_CHANGED_OUTCOME:
            assert resolution.result.extras["retry"] is False
            assert resolution.result.extras.get("remediation")


def test_approval_outcome_console_and_mcp_expose_changed_and_not_changed_safely() -> None:
    changed_env = {
        "status": "ok",
        "op_id": "demo.items.delete",
        "extras": {"execution_outcome": CHANGED_OUTCOME, "http_status": 302},
    }
    not_changed_env = {
        "status": "error",
        "op_id": "phpipam.address.reserve",
        "extras": {
            "error_code": "connector_error",
            "execution_outcome": NOT_CHANGED_OUTCOME,
            "http_status": 302,
        },
    }
    unknown_env = {
        "status": "error",
        "op_id": "demo.items.delete",
        "extras": {"execution_outcome": "future_weird_value"},
    }

    changed_out = resume_outcome_from_envelope(changed_env)
    not_changed_out = resume_outcome_from_envelope(not_changed_env)
    unknown_out = resume_outcome_from_envelope(unknown_env)

    assert changed_out.execution_outcome == CHANGED_OUTCOME
    assert not_changed_out.execution_outcome == NOT_CHANGED_OUTCOME
    assert unknown_out.execution_outcome is None

    proj_changed = project_outcome(changed_out)
    proj_not_changed = project_outcome(not_changed_out)
    proj_unknown = project_outcome(
        ResumeOutcome(
            resumed_at=None,
            result_status="error",
            error_code=None,
            audit_id=None,
            execution_outcome="future_weird_value",
        )
    )
    assert proj_changed is not None and proj_changed["execution_outcome_label"] == "changed"
    assert (
        proj_not_changed is not None
        and proj_not_changed["execution_outcome_label"] == "not changed"
    )
    assert proj_unknown is not None and proj_unknown["execution_outcome_label"] is None

    assert _outcome_to_dict(changed_out)["execution_outcome"] == CHANGED_OUTCOME
    assert _outcome_to_dict(not_changed_out)["execution_outcome"] == NOT_CHANGED_OUTCOME
    assert _outcome_to_dict(unknown_out)["execution_outcome"] is None


@pytest.mark.asyncio
async def test_303_approved_run_checks_requester_rights_not_approver_rights(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an admin approves an agent's change, 303 read uses the agent's rights."""
    monkeypatch.setenv("AGENT_GRANT_REQUIRED", "true")
    get_settings.cache_clear()
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(303, headers={"Location": "/jobs/77"})
        return httpx.Response(200, json={"job_id": "77", "state": "done"})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.jobs.create", method="POST", path="/jobs", safety_level="dangerous"
    )
    await _add_ingested_op(
        op_id="demo.jobs.get",
        method="GET",
        path="/jobs/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    admin = _op(role=TenantRole.TENANT_ADMIN, kind=PrincipalKind.USER, sub="admin-1")
    agent = _op(role=TenantRole.OPERATOR, kind=PrincipalKind.AGENT, sub="agent-requester")
    # Agent only has grant for create, NOT for demo.jobs.get.
    await AgentGrantService().grant(
        tenant_id=_TENANT_ID,
        created_by_sub="admin-1",
        payload=AgentGrantCreate(
            principal_sub="agent-requester",
            principal_kind=GrantPrincipalKind.USER_AGENT,
            op_pattern="demo.jobs.create",
            verdict=GrantVerdict.NEEDS_APPROVAL,
        ),
    )

    with _approved_as(agent):
        denied_res = await dispatch(
            operator=admin,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert denied_res.status == "error"
    assert denied_res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    assert calls == [("POST", "/jobs")]

    # Once the agent also has an auto-execute grant for demo.jobs.get, the 303 read succeeds.
    await AgentGrantService().grant(
        tenant_id=_TENANT_ID,
        created_by_sub="admin-1",
        payload=AgentGrantCreate(
            principal_sub="agent-requester",
            principal_kind=GrantPrincipalKind.USER_AGENT,
            op_pattern="demo.jobs.get",
            verdict=GrantVerdict.AUTO_EXECUTE,
        ),
    )
    calls.clear()
    with _approved_as(agent):
        ok_res = await dispatch(
            operator=admin,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert ok_res.status == "ok", ok_res
    assert ok_res.result == {"job_id": "77", "state": "done"}
    assert calls == [("POST", "/jobs"), ("GET", "/jobs/77")]


@pytest.mark.asyncio
async def test_303_strips_mount_op_path_prefix_and_redacts_secret_like_location_path(
    _seeded_target: TargetORM,
) -> None:
    secret_token = "ghp_" + "1234567890" + "abcdefghijklmnopqrstuvwxyz"
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(303, headers={"Location": f"/api/v2/jobs/{secret_token}"})
        return httpx.Response(200, json={"state": "done"})

    _MockHttpConnector._mount_prefix = "/api/v2"
    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.jobs.create", method="POST", path="/jobs", safety_level="caution"
    )
    await _add_ingested_op(
        op_id="demo.jobs.get",
        method="GET",
        path="/jobs/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert res.status == "ok", res
    assert calls == [("POST", "/api/v2/jobs"), ("GET", f"/api/v2/jobs/{secret_token}")]
    assert secret_token not in res.extras["hint"]
    async with get_sessionmaker()() as s:
        parent_row = (
            await s.scalars(select(AuditLog).where(AuditLog.path == "demo.jobs.create"))
        ).one()
        assert secret_token not in str(parent_row.payload.get("redirect_read_path", ""))


@pytest.mark.asyncio
async def test_phpipam_and_keycloak_real_read_back_hooks_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real registered phpIPAM and Keycloak read-back hooks (strictly 1 GET)."""
    from types import SimpleNamespace

    from meho_backplane.connectors.keycloak import ops_authflow, ops_user_required_actions

    op = _op()
    target = SimpleNamespace(id=uuid.uuid4(), extras={"realm": "demo", "app_id": "meho"})

    # 1. phpIPAM reserve & release: verified, not_verified, malformed -> unknown, no ip -> unknown.
    class _FakePhpipam:
        def __init__(self, response: Any, *, raise_err: bool = False) -> None:
            self._response = response
            self._raise = raise_err
            self.calls = 0

        async def _single_get_json_no_redirect(self, *_a: Any, **_kw: Any) -> Any:
            self.calls += 1
            if self._raise:
                raise httpx.ReadTimeout("timeout")
            return self._response

    reserve_hook = get_redirect_read_back("phpipam.address.reserve")
    release_hook = get_redirect_read_back("phpipam.address.release")
    assert reserve_hook is not None and reserve_hook.not_verified_is_sure is True
    assert release_hook is not None and release_hook.not_verified_is_sure is False

    hit = _FakePhpipam({"data": [{"ip": "10.0.0.5", "hostname": "web01.example.test"}]})
    assert (
        await reserve_hook.check(
            hit,
            op,
            target,
            {"subnet_id": 1, "hostname": "web01.example.test", "ip": "10.0.0.5"},
        )
        == "verified"
    )
    assert hit.calls == 1
    assert (
        await release_hook.check(hit, op, target, {"subnet_id": 1, "ip": "10.0.0.5"})
        == "not_verified"
    )
    assert hit.calls == 2

    absent = _FakePhpipam(None)
    assert (
        await reserve_hook.check(
            absent,
            op,
            target,
            {"subnet_id": 1, "hostname": "web01.example.test", "ip": "10.0.0.5"},
        )
        == "not_verified"
    )
    assert (
        await release_hook.check(absent, op, target, {"subnet_id": 1, "ip": "10.0.0.5"})
        == "verified"
    )

    # Malformed 200 (including {"data": null}) must NEVER claim verified or not_verified.
    for bad_body in ({"data": "unexpected-string"}, {"data": None}, {}):
        malformed = _FakePhpipam(bad_body)
        assert (
            await reserve_hook.check(
                malformed,
                op,
                target,
                {"subnet_id": 1, "hostname": "web01.example.test", "ip": "10.0.0.5"},
            )
            == "unknown"
        )
        assert (
            await release_hook.check(malformed, op, target, {"subnet_id": 1, "ip": "10.0.0.5"})
            == "unknown"
        )

    # Missing ip makes zero reads and returns unknown.
    no_ip_conn = _FakePhpipam({"data": []})
    assert (
        await reserve_hook.check(no_ip_conn, op, target, {"subnet_id": 1, "hostname": "web01.test"})
        == "unknown"
    )
    assert await release_hook.check(no_ip_conn, op, target, {"subnet_id": 1}) == "unknown"
    assert no_ip_conn.calls == 0

    err_conn = _FakePhpipam(None, raise_err=True)
    assert (
        await reserve_hook.check(
            err_conn,
            op,
            target,
            {"subnet_id": 1, "hostname": "web01.example.test", "ip": "10.0.0.5"},
        )
        == "unknown"
    )

    # 2. Keycloak required_actions: strictly 1 GET by id OR username.
    req_hook = get_redirect_read_back(REQUIRED_ACTIONS_UPDATE_OP_ID)
    assert req_hook is not None and req_hook.not_verified_is_sure is True
    monkeypatch.setattr(
        ops_user_required_actions,
        "resolve_realm_config",
        lambda _t: SimpleNamespace(managed_realm="demo"),
    )

    class _FakeKcUsers:
        def __init__(self, payload: Any) -> None:
            self._payload = payload
            self.calls = 0

        async def _single_get_json_no_redirect(self, *_a: Any, **_kw: Any) -> Any:
            self.calls += 1
            return self._payload

    by_id_ok = _FakeKcUsers({"username": "alice", "requiredActions": ["webauthn-register"]})
    assert (
        await req_hook.check(
            by_id_ok,
            op,
            target,
            {"id": "u1", "add": ["webauthn-register"], "remove": ["CONFIGURE_TOTP"]},
        )
        == "verified"
    )
    assert by_id_ok.calls == 1

    by_name_old = _FakeKcUsers([{"username": "alice", "requiredActions": ["CONFIGURE_TOTP"]}])
    assert (
        await req_hook.check(
            by_name_old,
            op,
            target,
            {"username": "alice", "add": ["webauthn-register"], "remove": ["CONFIGURE_TOTP"]},
        )
        == "not_verified"
    )
    assert by_name_old.calls == 1

    by_id_bad = _FakeKcUsers({"username": "alice", "requiredActions": "not-a-list"})
    assert (
        await req_hook.check(by_id_bad, op, target, {"id": "u1", "add": ["webauthn-register"]})
        == "unknown"
    )

    # 3. Keycloak ensure_approval_flow: strictly 1 GET when bind context is set, 0 GETs otherwise.
    flow_hook = get_redirect_read_back(ENSURE_APPROVAL_FLOW_OP_ID)
    assert flow_hook is not None and flow_hook.not_verified_is_sure is False

    class _FakeKcFlow:
        def __init__(self, bound_id: str | None, *, raise_err: bool = False) -> None:
            self._bound_id = bound_id
            self._raise = raise_err
            self.calls = 0

        async def _single_get_json_no_redirect(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            if self._raise:
                raise httpx.ReadTimeout("timeout")
            return {"authenticationFlowBindingOverrides": {"browser": self._bound_id}}

    # Without bind context (redirect happened before _bind): 0 GETs -> unknown.
    ops_authflow._authflow_bind_context_var.set(None)
    no_ctx_kc = _FakeKcFlow("flow-123")
    assert await flow_hook.check(no_ctx_kc, op, target, {}) == "unknown"
    assert no_ctx_kc.calls == 0

    # With bind context: 1 GET -> verified / not_verified / error->unknown.
    default_client = ops_authflow._DEFAULT_CLIENT_ID
    ops_authflow._authflow_bind_context_var.set(
        (str(target.id), default_client, "/admin/realms/demo/clients/c1", "flow-123")
    )
    ok_kc = _FakeKcFlow("flow-123")
    assert await flow_hook.check(ok_kc, op, target, {}) == "verified"
    assert ok_kc.calls == 1

    ops_authflow._authflow_bind_context_var.set(
        (str(target.id), default_client, "/admin/realms/demo/clients/c1", "flow-123")
    )
    other_kc = _FakeKcFlow("other-flow")
    assert await flow_hook.check(other_kc, op, target, {}) == "not_verified"
    assert other_kc.calls == 1

    ops_authflow._authflow_bind_context_var.set(
        (str(target.id), default_client, "/admin/realms/demo/clients/c1", "flow-123")
    )
    err_kc = _FakeKcFlow(None, raise_err=True)
    assert await flow_hook.check(err_kc, op, target, {}) == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_mode", ["verified", "not_verified", "raises"])
async def test_typed_hook_end_to_end_through_dispatcher_and_audit(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    hook_mode: str,
) -> None:
    """End-to-end dispatcher path for typed hooks: audit rows, outcomes, and requester binding."""
    from meho_backplane.operations import _redirect_outcome

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/elsewhere"})

    _wire_connector(handler)
    op_id = f"demo.typed.{hook_mode}"
    await _add_ingested_op(
        op_id=op_id, method="POST", path="/typed", safety_level="dangerous", requires_approval=True
    )

    seen_subs: list[str] = []

    async def fake_hook(_conn: Any, caller: Operator, _target: Any, _params: Any) -> Any:
        seen_subs.append(caller.sub)
        if hook_mode == "raises":
            raise RuntimeError("secret-url-should-not-leak")
        return hook_mode

    monkeypatch.setitem(
        _redirect_outcome._READ_BACK_HOOKS,
        op_id,
        _redirect_outcome.ReadBackHook(check=fake_hook, not_verified_is_sure=True),
    )

    admin = _op(role=TenantRole.TENANT_ADMIN, kind=PrincipalKind.USER, sub="admin-approver")
    requester = _op(role=TenantRole.OPERATOR, kind=PrincipalKind.AGENT, sub="agent-asker")
    with _approved_as(requester):
        res = await dispatch(
            operator=admin,
            connector_id=_CONNECTOR_ID,
            op_id=op_id,
            target=_seeded_target,
            params={},
            _approved=True,
        )

    # Hook saw the requester, never the approving admin.
    assert seen_subs == ["agent-asker"]
    async with get_sessionmaker()() as s:
        row = (await s.scalars(select(AuditLog).where(AuditLog.path == op_id))).one()
    if hook_mode == "verified":
        assert res.status == "ok"
        assert res.extras["execution_outcome"] == CHANGED_OUTCOME
        assert row.payload.get("result_status") == "ok"
        assert row.payload.get("execution_outcome") == CHANGED_OUTCOME
    elif hook_mode == "not_verified":
        assert res.status == "error"
        assert res.extras["execution_outcome"] == NOT_CHANGED_OUTCOME
        assert row.payload["error"]["execution_outcome"] == NOT_CHANGED_OUTCOME
    else:
        assert res.status == "error"
        assert res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
        assert row.payload["error"]["execution_outcome"] == UNCERTAIN_OUTCOME


@pytest.mark.asyncio
async def test_delete_local_not_found_without_http_status_stays_uncertain(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A MEHO-side status='not_found' with no HTTP 404/410 must NEVER confirm changed."""
    from meho_backplane.connectors import OperationResult
    from meho_backplane.operations import _redirect_outcome

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/items/99"})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.items.delete",
        method="DELETE",
        path="/items/{id}",
        safety_level="dangerous",
        param_names=("id",),
    )
    await _add_ingested_op(
        op_id="demo.items.get",
        method="GET",
        path="/items/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    async def fake_child_read(**_kw: Any) -> OperationResult:
        return OperationResult(status="not_found", op_id="demo.items.get", error="local miss")

    monkeypatch.setattr(_redirect_outcome, "run_child_read", fake_child_read)
    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.items.delete",
            target=_seeded_target,
            params={"id": "99"},
            _approved=True,
        )
    assert res.status == "error"
    assert res.extras["execution_outcome"] == UNCERTAIN_OUTCOME


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_case",
    ["no_location", "bad_url", "same_path", "outside_mount", "query_collision", "tenant_disabled"],
)
async def test_303_bad_location_and_tenant_shadow_make_no_reads(
    _seeded_target: TargetORM,
    bad_case: str,
) -> None:
    calls: list[tuple[str, str]] = []
    if bad_case == "outside_mount":
        _MockHttpConnector._mount_prefix = "/api/v2"
    headers: dict[str, str] = {}
    if bad_case == "bad_url":
        headers["Location"] = "http://[::1"
    elif bad_case == "same_path":
        headers["Location"] = "/jobs"
    elif bad_case == "outside_mount":
        headers["Location"] = "/other/jobs/42"
    elif bad_case == "query_collision":
        headers["Location"] = "/jobs/42?id=99"
    elif bad_case == "tenant_disabled":
        headers["Location"] = "/jobs/42"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(303, headers=headers)

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.jobs.create", method="POST", path="/jobs", safety_level="caution"
    )
    if bad_case == "tenant_disabled":
        # Install-wide safe GET enabled, but tenant row disables it: tenant must win!
        global_get = EndpointDescriptor(
            id=uuid.uuid4(),
            tenant_id=None,
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            op_id="demo.jobs.get",
            source_kind="ingested",
            method="GET",
            path="/jobs/{id}",
            summary="GET /jobs/{id}",
            description="GET /jobs/{id}",
            parameter_schema={
                "type": "object",
                "properties": {"id": {"type": "string", "x-meho-param-loc": "path"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            response_schema={"type": "object"},
            safety_level="safe",
            requires_approval=False,
            is_enabled=True,
            effect="read",
            deletes=False,
            cannot_be_undone=False,
            runs_caller_code=False,
            turns_off_safeguard=False,
            interrupts_service=False,
            credential="none",
            changes_rights=False,
            caller_address=False,
            tags=[],
        )
        async with get_sessionmaker()() as s, s.begin():
            s.add(global_get)
        await _add_ingested_op(
            op_id="demo.jobs.get",
            method="GET",
            path="/jobs/{id}",
            safety_level="safe",
            is_enabled=False,
            param_names=("id",),
        )
    else:
        await _add_ingested_op(
            op_id="demo.jobs.get",
            method="GET",
            path="/jobs/{id}",
            safety_level="safe",
            param_names=("id",),
            query_names=("id",) if bad_case == "query_collision" else (),
        )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.jobs.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert res.status == "error"
    assert res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    expected_post = "/api/v2/jobs" if bad_case == "outside_mount" else "/jobs"
    assert calls == [("POST", expected_post)]


@pytest.mark.asyncio
async def test_303_op_sends_secret_withholds_path_and_audit_commit_failure_fails_closed(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret-sending op withholds redirect path; AuditCommitError refuses ok return."""
    from meho_backplane.operations._audit import AuditCommitError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(303, headers={"Location": "/jobs/42"})
        return httpx.Response(200, json={"state": "done"})

    _wire_connector(handler)
    secret_op = await _add_ingested_op(
        op_id="demo.secret.create", method="POST", path="/jobs", safety_level="caution"
    )
    async with get_sessionmaker()() as s, s.begin():
        row = await s.get(EndpointDescriptor, secret_op.id)
        assert row is not None
        row.tags = ["secret_write"]
    await _add_ingested_op(
        op_id="demo.jobs.get",
        method="GET",
        path="/jobs/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    caller = _op()
    with _approved_as(caller):
        res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.secret.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert res.status == "ok", res
    assert "(path withheld)" in res.extras["hint"]
    assert "/jobs/42" not in res.extras["hint"]

    # Now fail audit_safe on the parent status="ok" path -> result_audit_commit_failed.
    real_audit_safe = session_retry.audit_safe

    async def fail_parent_ok(*args: Any, **kwargs: Any) -> Any:
        desc = kwargs.get("descriptor")
        if desc is not None and desc.op_id == "demo.secret.create" and kwargs.get("require_audit"):
            raise AuditCommitError("audit db down")
        return await real_audit_safe(*args, **kwargs)

    monkeypatch.setattr(session_retry, "audit_safe", fail_parent_ok)
    with _approved_as(caller):
        audit_fail = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.secret.create",
            target=_seeded_target,
            params={},
            _approved=True,
        )
    assert audit_fail.status == "error"
    assert audit_fail.extras.get("error_code") == "audit_commit_failed"


@pytest.mark.asyncio
async def test_resolver_internal_error_and_delete_two_gets_stay_uncertain(
    _seeded_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internal resolver error falls back to uncertain + audit; two DELETE GETs make 0 reads."""
    from meho_backplane.operations import _redirect_outcome

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(302, headers={"Location": "/items/99"})

    _wire_connector(handler)
    await _add_ingested_op(
        op_id="demo.items.delete",
        method="DELETE",
        path="/items/{id}",
        safety_level="dangerous",
        param_names=("id",),
    )
    await _add_ingested_op(
        op_id="demo.items.get1",
        method="GET",
        path="/items/{id}",
        safety_level="safe",
        param_names=("id",),
    )
    await _add_ingested_op(
        op_id="demo.items.get2",
        method="GET",
        path="/items/{id}",
        safety_level="safe",
        param_names=("id",),
    )

    caller = _op()
    with _approved_as(caller):
        two_res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.items.delete",
            target=_seeded_target,
            params={"id": "99"},
            _approved=True,
        )
    assert two_res.status == "error"
    assert two_res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    assert calls == [("DELETE", "/items/99")]

    # Now make resolve_redirect_on_change raise -> parent still gets uncertain + audit row.
    async def boom(**_kw: Any) -> Any:
        raise RuntimeError("db vanished")

    monkeypatch.setattr(_redirect_outcome, "resolve_redirect_on_change", boom)
    with _approved_as(caller):
        err_res = await dispatch(
            operator=caller,
            connector_id=_CONNECTOR_ID,
            op_id="demo.items.delete",
            target=_seeded_target,
            params={"id": "99"},
            _approved=True,
        )
    assert err_res.status == "error"
    assert err_res.extras["execution_outcome"] == UNCERTAIN_OUTCOME
    assert err_res.audit_id is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_case", ["200", "404", "302", "500"])
async def test_single_get_json_no_redirect_enforces_strictly_one_http_request(
    _seeded_target: TargetORM,
    wire_case: str,
) -> None:
    """Wire-level proof: _single_get_json_no_redirect sends strictly 1 GET (no retry/redirect)."""
    wire_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        wire_calls.append((request.method, request.url.path))
        if wire_case == "200":
            return httpx.Response(200, json={"data": {"ip": "10.0.0.5"}})
        if wire_case == "404":
            return httpx.Response(404, json={"message": "not found"})
        if wire_case == "302":
            return httpx.Response(302, headers={"Location": "/other"})
        return httpx.Response(500, json={"error": "server error"})

    conn = _wire_connector(handler)
    op = _op()
    if wire_case == "200":
        body = await conn._single_get_json_no_redirect(
            _seeded_target, "/check", operator=op, not_found_ok=True
        )
        assert body == {"data": {"ip": "10.0.0.5"}}
    elif wire_case == "404":
        body = await conn._single_get_json_no_redirect(
            _seeded_target, "/check", operator=op, not_found_ok=True
        )
        assert body is None
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await conn._single_get_json_no_redirect(
                _seeded_target, "/check", operator=op, not_found_ok=True
            )
    assert wire_calls == [("GET", "/check")]
