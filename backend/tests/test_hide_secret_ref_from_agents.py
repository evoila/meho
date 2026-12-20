# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests that agent callers never see target secret store paths (``secret_ref``).

Covers REST target list/detail/probe/404-near-miss, resolver near-miss and
ambiguity errors, and every secret/auth error builder across agent tokens,
hosted agent runs, human callers, and two-tenant isolation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import hvac
import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.agent.invoke import current_agent_run_id_var
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors._shared.vault_creds import (
    SecretRefReadError,
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.connectors.vault.tenant_paths import tenant_secret_ref
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations._errors.connector import result_vault_credentials_read_error
from meho_backplane.operations._errors.connector_auth import result_connector_auth_failed
from meho_backplane.operations._errors.vault_access import (
    result_connector_vault_forbidden,
    result_connector_vault_write_forbidden,
)
from meho_backplane.operations._errors_target_secret import (
    result_target_secret_not_found,
    target_secret_error_detail,
)
from meho_backplane.targets.caller_view import caller_view
from meho_backplane.targets.resolver import (
    AmbiguousTargetError,
    TargetNotFoundError,
    resolve_target,
)
from meho_backplane.targets.schemas import project_target_to_summary

from ._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._targets_helpers import (
    _admin_token,
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _operator_token,
    _settings_env,  # noqa: F401
)

_CANARY_PATH_A = "tenants/canary-tenant-a/secret-store-alpha-991"
_CANARY_PATH_B = "tenants/canary-tenant-b/secret-store-beta-772"
_CANARY_REFUSED_URL = (
    "https://vault.internal:8200/v1/secret/data/tenants/canary-tenant-a/second-path-443"
)
_CANARY_REFUSED_PATH = "secret/data/tenants/canary-tenant-a/second-path-443"
_CANARY_WRITE_PATH = "secret/data/tenants/canary-tenant-a/write-path-554"


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _walk_strings(value: Any) -> list[str]:
    """Collect every string key and value inside a nested JSON-like structure."""
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            found.append(str(k))
            found.extend(_walk_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            found.extend(_walk_strings(item))
    return found


def _assert_no_canary(payload: Any, *needles: str) -> None:
    joined = "\n".join(_walk_strings(payload))
    for needle in needles:
        assert needle not in joined, f"unexpected store path {needle!r} leaked in {payload!r}"


def _person_operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="human-op",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        raw_jwt="human-jwt",
    )


def _agent_token_operator(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="agent:ops-bot",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT,
        raw_jwt="agent-jwt",
    )


def _agent_jwt(key: Any, tenant_id: str = DEFAULT_TENANT_ID) -> str:
    return mint_token(
        key,
        sub="agent:ops-bot",
        tenant_role=TenantRole.OPERATOR.value,
        tenant_id=tenant_id,
        principal_kind=PrincipalKind.AGENT.value,
    )


# ---------------------------------------------------------------------------
# 1. Error builders: agent hides store paths, person keeps them
# ---------------------------------------------------------------------------


def test_target_secret_not_found_hides_path_for_agents() -> None:
    tenant_id = uuid.uuid4()
    derived_ref = tenant_secret_ref(tenant_id, "vc-01")
    for ref, expected_derived in ((derived_ref, True), (_CANARY_PATH_A, False)):
        exc = TargetSecretNotFoundError(target_name="vc-01", secret_ref=ref)
        agent_res = result_target_secret_not_found(
            "vmware.vm.list", exc, tenant_id=tenant_id, duration_ms=1.0, hide_secret_ref=True
        )
        assert "secret_ref" not in (agent_res.extras or {})
        assert (agent_res.extras or {})["secret_ref_derived"] is expected_derived
        assert "the target's secret" in (agent_res.error or "")
        _assert_no_canary({"error": agent_res.error, "extras": agent_res.extras}, ref)

        person_res = result_target_secret_not_found(
            "vmware.vm.list", exc, tenant_id=tenant_id, duration_ms=1.0, hide_secret_ref=False
        )
        assert (person_res.extras or {})["secret_ref"] == ref
        assert ref in (person_res.error or "")

        probe_agent = target_secret_error_detail(exc, tenant_id=tenant_id, hide_secret_ref=True)
        assert "secret_ref" not in probe_agent
        assert probe_agent["secret_ref_derived"] is expected_derived
        _assert_no_canary(probe_agent, ref)

        probe_person = target_secret_error_detail(exc, tenant_id=tenant_id, hide_secret_ref=False)
        assert probe_person["secret_ref"] == ref


def test_connector_vault_forbidden_hides_paths_across_all_branches() -> None:
    tenant_id = uuid.uuid4()
    derived_ref = tenant_secret_ref(tenant_id, "vc-01")
    target = SimpleNamespace(name="vc-01", secret_ref=_CANARY_PATH_A)

    # Branch 1 & 2: TargetSecretForbiddenError (derived and custom)
    for ref, is_derived in ((derived_ref, True), (_CANARY_PATH_A, False)):
        exc = TargetSecretForbiddenError(target_name="vc-01", secret_ref=ref)
        agent_res = result_connector_vault_forbidden(
            "vmware.vm.list",
            exc,
            target,
            1.0,
            expected_secret_ref=derived_ref,
            hide_secret_ref=True,
        )
        extras = agent_res.extras or {}
        assert "secret_ref" not in extras
        assert "expected_secret_ref" not in extras
        assert "refused_path" not in extras
        assert extras["secret_ref_derived"] is is_derived
        _assert_no_canary({"error": agent_res.error, "extras": extras}, ref, derived_ref)

        person_res = result_connector_vault_forbidden(
            "vmware.vm.list",
            exc,
            target,
            1.0,
            expected_secret_ref=derived_ref,
            hide_secret_ref=False,
        )
        assert (person_res.extras or {})["secret_ref"] == ref
        assert (person_res.extras or {})["expected_secret_ref"] == derived_ref

        probe_agent = target_secret_error_detail(exc, tenant_id=tenant_id, hide_secret_ref=True)
        assert "secret_ref" not in probe_agent
        assert "expected_secret_ref" not in probe_agent
        _assert_no_canary(probe_agent, ref, derived_ref)

    # Branch 3: second Vault path on a target with secret_ref
    hvac_exc = hvac.exceptions.Forbidden(
        message="permission denied", method="GET", url=_CANARY_REFUSED_URL
    )
    agent_other = result_connector_vault_forbidden(
        "keycloak.user.create",
        hvac_exc,
        target,
        1.0,
        expected_secret_ref=derived_ref,
        hide_secret_ref=True,
    )
    assert "secret_ref" not in (agent_other.extras or {})
    assert "expected_secret_ref" not in (agent_other.extras or {})
    assert "refused_path" not in (agent_other.extras or {})
    _assert_no_canary(
        {"error": agent_other.error, "extras": agent_other.extras},
        _CANARY_PATH_A,
        derived_ref,
        _CANARY_REFUSED_PATH,
    )

    person_other = result_connector_vault_forbidden(
        "keycloak.user.create",
        hvac_exc,
        target,
        1.0,
        expected_secret_ref=derived_ref,
        hide_secret_ref=False,
    )
    assert (person_other.extras or {})["refused_path"] == _CANARY_REFUSED_PATH

    # Branch 4: target-less Vault denial
    agent_targetless = result_connector_vault_forbidden(
        "vault.kv.list",
        hvac_exc,
        None,
        1.0,
        expected_secret_ref=None,
        hide_secret_ref=True,
    )
    assert "secret_ref" not in (agent_targetless.extras or {})
    assert "expected_secret_ref" not in (agent_targetless.extras or {})
    _assert_no_canary(
        {"error": agent_targetless.error, "extras": agent_targetless.extras},
        _CANARY_REFUSED_PATH,
    )


def test_vault_write_forbidden_hides_path_for_agents() -> None:
    hvac_exc = hvac.exceptions.Forbidden(message="permission denied")
    agent_res = result_connector_vault_write_forbidden(
        "vault.kv.put",
        hvac_exc,
        1.0,
        write_path=_CANARY_WRITE_PATH,
        identity_hint="agent-sub",
        target_name="vault-01",
        vault_role="meho-role",
        hide_secret_ref=True,
    )
    assert "path" not in (agent_res.extras or {})
    _assert_no_canary({"error": agent_res.error, "extras": agent_res.extras}, _CANARY_WRITE_PATH)

    person_res = result_connector_vault_write_forbidden(
        "vault.kv.put",
        hvac_exc,
        1.0,
        write_path=_CANARY_WRITE_PATH,
        identity_hint="human-sub",
        target_name="vault-01",
        vault_role="meho-role",
        hide_secret_ref=False,
    )
    assert (person_res.extras or {})["path"] == _CANARY_WRITE_PATH
    assert _CANARY_WRITE_PATH in (person_res.error or "")


def test_vault_credentials_read_error_hides_prefix_for_agents() -> None:
    exc = SecretRefReadError(
        param="password_secret_ref",
        secret_ref="tenants/canary-prefix-888/app-secret",
        cause=hvac.exceptions.Forbidden("permission denied"),
    )
    agent_res = result_vault_credentials_read_error(
        "keycloak.user.create", exc, 1.0, hide_secret_ref=True
    )
    assert "secret_ref_prefix" not in (agent_res.extras or {})
    assert "the target's secret" in (agent_res.error or "")
    _assert_no_canary(
        {"error": agent_res.error, "extras": agent_res.extras},
        "canary-prefix-888",
        "tenants/",
    )

    person_res = result_vault_credentials_read_error(
        "keycloak.user.create", exc, 1.0, hide_secret_ref=False
    )
    assert (person_res.extras or {})["secret_ref_prefix"] == exc.ref_prefix
    assert exc.ref_prefix in (person_res.error or "")


def test_connector_auth_failed_hides_secret_ref_for_agents() -> None:
    target = SimpleNamespace(name="vc-01", host="vc01.example.test", secret_ref=_CANARY_PATH_A)

    auth_exc = ConnectorAuthError(
        f"login failed using {_CANARY_PATH_A}",
        status_code=401,
        cause="session_establish_401",
        target_name="vc-01",
        host="vc01.example.test",
        secret_ref=_CANARY_PATH_A,
        remediation=f"Restage {_CANARY_PATH_A} and retry.",
    )
    agent_res = result_connector_auth_failed(
        "vmware.vm.list", auth_exc, target, 1.0, hide_secret_ref=True
    )
    assert "secret_ref" not in (agent_res.extras or {})
    _assert_no_canary({"error": agent_res.error, "extras": agent_res.extras}, _CANARY_PATH_A)

    person_res = result_connector_auth_failed(
        "vmware.vm.list", auth_exc, target, 1.0, hide_secret_ref=False
    )
    assert (person_res.extras or {})["secret_ref"] == _CANARY_PATH_A

    req = httpx.Request("GET", "https://vc01.example.test/api/vcenter/vm")
    resp = httpx.Response(401, request=req)
    http_exc = httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)
    agent_http = result_connector_auth_failed(
        "vmware.vm.list", http_exc, target, 1.0, hide_secret_ref=True
    )
    assert "secret_ref" not in (agent_http.extras or {})
    assert "the target's secret" in (agent_http.error or "")
    _assert_no_canary({"error": agent_http.error, "extras": agent_http.extras}, _CANARY_PATH_A)


# ---------------------------------------------------------------------------
# 2. Target projection & resolver near-miss / ambiguity + two-tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolver_near_miss_and_ambiguous_hide_secret_ref_for_agents() -> None:
    tenant_a = uuid.UUID(DEFAULT_TENANT_ID)
    tenant_b = uuid.uuid4()
    derived_a2 = tenant_secret_ref(tenant_a, "prod-vcenter-02")

    await _insert_target(
        tenant_id=tenant_a,
        name="prod-vcenter-01",
        aliases=["shared-alias"],
        product="vsphere",
        host="vc1.example.test",
        secret_ref=_CANARY_PATH_A,
    )
    t2 = await _insert_target(
        tenant_id=tenant_a,
        name="prod-vcenter-02",
        aliases=["shared-alias"],
        product="vsphere",
        host="vc2.example.test",
        secret_ref=derived_a2,
    )
    await _insert_target(
        tenant_id=tenant_b,
        name="other-vcenter-01",
        aliases=["shared-alias"],
        product="vsphere",
        host="vc-other.example.test",
        secret_ref=_CANARY_PATH_B,
    )

    hidden_summary = project_target_to_summary(t2, hide_secret_ref=True)
    assert hidden_summary.secret_ref is None
    assert hidden_summary.secret_ref_derived is True

    shown_summary = project_target_to_summary(t2, hide_secret_ref=False)
    assert shown_summary.secret_ref == derived_a2
    assert shown_summary.secret_ref_derived is True

    async with get_sessionmaker()() as session:
        # Agent token caller
        with caller_view(_agent_token_operator(tenant_a)):
            with pytest.raises(TargetNotFoundError) as nf:
                await resolve_target(session, tenant_a, "prod-vcenter")
            assert len(nf.value.detail["matches"]) == 2
            _assert_no_canary(nf.value.detail, _CANARY_PATH_A, derived_a2, _CANARY_PATH_B)
            assert all(m["secret_ref"] is None for m in nf.value.detail["matches"])

            with pytest.raises(AmbiguousTargetError) as amb:
                await resolve_target(session, tenant_a, "shared-alias")
            assert len(amb.value.detail["matches"]) == 2
            _assert_no_canary(amb.value.detail, _CANARY_PATH_A, derived_a2, _CANARY_PATH_B)
            assert all(m["secret_ref"] is None for m in amb.value.detail["matches"])

            with pytest.raises(TargetNotFoundError) as cross_nf:
                await resolve_target(session, tenant_a, "other-vcenter-01")
            assert cross_nf.value.detail["matches"] == []
            _assert_no_canary(cross_nf.value.detail, _CANARY_PATH_B)

        # Hosted agent run (human operator inside an active agent run contextvar)
        run_tok = current_agent_run_id_var.set(uuid.uuid4())
        try:
            with caller_view(_person_operator(tenant_a)):
                with pytest.raises(AmbiguousTargetError) as amb_hosted:
                    await resolve_target(session, tenant_a, "shared-alias")
                _assert_no_canary(amb_hosted.value.detail, _CANARY_PATH_A, derived_a2)
                assert all(m["secret_ref"] is None for m in amb_hosted.value.detail["matches"])
        finally:
            current_agent_run_id_var.reset(run_tok)

        # Human caller outside hosted run still sees secret_ref
        with caller_view(_person_operator(tenant_a)):
            with pytest.raises(AmbiguousTargetError) as amb_person:
                await resolve_target(session, tenant_a, "shared-alias")
            refs = {m["secret_ref"] for m in amb_person.value.detail["matches"]}
            assert _CANARY_PATH_A in refs


# ---------------------------------------------------------------------------
# 3. REST /api/v1/targets list, detail, 404 near-miss, and hosted run via HTTP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rest_targets_hides_secret_ref_for_agents_and_shows_for_people(
    client: TestClient,
    respx_mock: respx.MockRouter,
) -> None:
    key = make_rsa_keypair("k1")
    mock_discovery_and_jwks(respx_mock, public_jwks(key))

    tenant_a = uuid.UUID(DEFAULT_TENANT_ID)
    tenant_b = uuid.uuid4()
    derived_a = tenant_secret_ref(tenant_a, "linux-app-01")

    await _insert_target(
        tenant_id=tenant_a,
        name="linux-app-01",
        aliases=["app01"],
        product="linux",
        host="10.0.0.10",
        secret_ref=derived_a,
    )
    await _insert_target(
        tenant_id=tenant_b,
        name="linux-app-02",
        aliases=[],
        product="linux",
        host="10.0.0.20",
        secret_ref=_CANARY_PATH_B,
    )

    agent_token = _agent_jwt(key, DEFAULT_TENANT_ID)
    person_token = _admin_token(key, DEFAULT_TENANT_ID)
    op_token = _operator_token(key, DEFAULT_TENANT_ID)

    # Agent list: secret_ref is None, secret_ref_derived is True, no tenant B leak
    r_list = client.get("/api/v1/targets", headers={"Authorization": f"Bearer {agent_token}"})
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    assert len(items) == 1
    assert items[0]["name"] == "linux-app-01"
    assert items[0]["secret_ref"] is None
    assert items[0]["secret_ref_derived"] is True
    _assert_no_canary(r_list.json(), derived_a, _CANARY_PATH_B)

    # Agent detail: secret_ref is None, secret_ref_derived is True
    r_get = client.get(
        "/api/v1/targets/linux-app-01", headers={"Authorization": f"Bearer {agent_token}"}
    )
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["secret_ref"] is None
    assert body["secret_ref_derived"] is True
    _assert_no_canary(body, derived_a, _CANARY_PATH_B)

    # Agent 404 near-miss: secret_ref is None in non-empty matches
    r_nf = client.get(
        "/api/v1/targets/linux-app", headers={"Authorization": f"Bearer {agent_token}"}
    )
    assert r_nf.status_code == 404
    assert len(r_nf.json()["detail"]["matches"]) == 1
    assert r_nf.json()["detail"]["matches"][0]["secret_ref"] is None
    _assert_no_canary(r_nf.json(), derived_a, _CANARY_PATH_B)

    # Agent cross-tenant lookup: 404, no tenant B leak
    r_cross = client.get(
        "/api/v1/targets/linux-app-02", headers={"Authorization": f"Bearer {agent_token}"}
    )
    assert r_cross.status_code == 404
    assert r_cross.json()["detail"]["matches"] == []
    _assert_no_canary(r_cross.json(), _CANARY_PATH_B)

    # Hosted agent run contextvar hides secret_ref even with a human token
    run_tok = current_agent_run_id_var.set(uuid.uuid4())
    try:
        h_list = client.get("/api/v1/targets", headers={"Authorization": f"Bearer {op_token}"})
        assert h_list.status_code == 200
        assert h_list.json()["items"][0]["secret_ref"] is None
        assert h_list.json()["items"][0]["secret_ref_derived"] is True
        _assert_no_canary(h_list.json(), derived_a)

        h_get = client.get(
            "/api/v1/targets/linux-app-01", headers={"Authorization": f"Bearer {op_token}"}
        )
        assert h_get.status_code == 200
        assert h_get.json()["secret_ref"] is None
        _assert_no_canary(h_get.json(), derived_a)
    finally:
        current_agent_run_id_var.reset(run_tok)

    # Person list, detail, and PATCH still show secret_ref
    p_list = client.get("/api/v1/targets", headers={"Authorization": f"Bearer {person_token}"})
    assert p_list.status_code == 200
    assert p_list.json()["items"][0]["secret_ref"] == derived_a

    p_get = client.get(
        "/api/v1/targets/linux-app-01", headers={"Authorization": f"Bearer {person_token}"}
    )
    assert p_get.status_code == 200
    assert p_get.json()["secret_ref"] == derived_a


# ---------------------------------------------------------------------------
# 4. Approved resume: agent / hosted-run requester still hides secret_ref
#    even though the human approver runs the resumed dispatch
# ---------------------------------------------------------------------------


class _FailingSecretConnector(Connector):
    product = "dummyauth"
    version = "1.0"
    impl_id = "dummyauth-test"
    supported_version_range = None
    version_range_reason = "test connector accepts any version"

    async def fingerprint(self, target: Any) -> FingerprintResult:
        return FingerprintResult(product="dummyauth", version="1.0")

    async def probe(self, target: Any) -> ProbeResult:
        return ProbeResult(reachable=True)

    async def fail_secret(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("kind") == "auth":
            raise ConnectorAuthError(
                f"401 for {_CANARY_PATH_A}",
                status_code=401,
                cause="session_establish_401",
                target_name=target.name,
                host=target.host,
                secret_ref=_CANARY_PATH_A,
                remediation=f"Restage {_CANARY_PATH_A} now.",
            )
        raise TargetSecretNotFoundError(target_name=target.name, secret_ref=_CANARY_PATH_A)


@pytest.mark.asyncio
async def test_approved_resume_hides_secret_ref_when_agent_or_hosted_run_requested() -> None:
    """Agent -> human approval -> secret/auth failure -> result hides secret_ref."""
    from types import SimpleNamespace

    from meho_backplane.connectors.registry import clear_registry, register_connector_v2
    from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor
    from meho_backplane.operations import dispatch, reset_dispatcher_caches
    from meho_backplane.operations.approval_queue import (
        approve_request,
        resume_dispatch_after_approval,
    )
    from meho_backplane.operations.secondary_target_policy import act_binding
    from meho_backplane.targets.caller_view import asker_view, current_view
    from tests._agent_grants import give_read_everything

    tenant_a = uuid.UUID(DEFAULT_TENANT_ID)
    await give_read_everything(tenant_a, "agent-sub-1", "hosted-agent-1")
    target = await _insert_target(
        tenant_id=tenant_a,
        name="prod-approved-01",
        product="dummyauth",
        host="dummyauth.example.test",
        secret_ref=_CANARY_PATH_A,
    )

    reset_dispatcher_caches()
    clear_registry()
    try:
        register_connector_v2(
            product="dummyauth",
            version="1.0",
            impl_id="dummyauth-test",
            cls=_FailingSecretConnector,
        )
        async with get_sessionmaker()() as session:
            session.add(
                EndpointDescriptor(
                    id=uuid.uuid4(),
                    tenant_id=None,
                    product="dummyauth",
                    version="1.0",
                    impl_id="dummyauth-test",
                    op_id="dummyauth.secret.write",
                    description="Test dangerous op that fails on secret read",
                    parameter_schema={
                        "type": "object",
                        "properties": {"kind": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    response_schema={"type": "object"},
                    safety_level="dangerous",
                    requires_approval=True,
                    source_kind="typed",
                    handler_ref=(
                        f"{_FailingSecretConnector.__module__}."
                        f"{_FailingSecretConnector.__qualname__}.fail_secret"
                    ),
                    is_enabled=True,
                )
            )
            await session.commit()

        human_approver = _person_operator(tenant_a).model_copy(
            update={"sub": "approver-admin", "tenant_role": TenantRole.TENANT_ADMIN}
        )
        fake_target = SimpleNamespace(
            id=target.id,
            tenant_id=tenant_a,
            name=target.name,
            product="dummyauth",
            host=target.host,
            port=443,
            secret_ref=_CANARY_PATH_A,
            preferred_impl_id=None,
            properties={},
            fingerprint=SimpleNamespace(version="1.0"),
            is_high_risk=False,
        )

        async def _park_approve_resume(
            requester: Operator, kind: str
        ) -> tuple[Any, ApprovalRequest]:
            parked = await dispatch(
                operator=requester,
                connector_id="dummyauth-test-1.0",
                op_id="dummyauth.secret.write",
                target=fake_target,
                params={"kind": kind},
            )
            assert parked.status == "awaiting_approval", (parked.status, parked.error)
            req_id = uuid.UUID(str(parked.extras["approval_request_id"]))
            async with get_sessionmaker()() as session:
                approved = await approve_request(
                    session, req_id, operator=human_approver, params={"kind": kind}
                )
                await session.commit()
            resumed = await resume_dispatch_after_approval(
                operator=human_approver,
                request=approved,
                params={"kind": kind},
            )
            async with get_sessionmaker()() as session:
                stored = await session.get(ApprovalRequest, req_id)
                assert stored is not None
            return resumed, stored

        # Case A: Agent-token requester -> human approves -> secret_ref hidden in answer & result
        agent_op = _agent_token_operator(tenant_a).model_copy(update={"sub": "agent-sub-1"})
        expected_codes = {
            "missing": "target_secret_not_found",
            "auth": "connector_auth_failed",
        }
        for kind, expected_code in expected_codes.items():
            res, stored = await _park_approve_resume(agent_op, kind)
            assert res.status == "error", res.error
            assert res.extras["error_code"] == expected_code
            _assert_no_canary(res.model_dump(mode="json"), _CANARY_PATH_A)
            assert "secret_ref" not in res.extras
            assert stored.resume_result is not None
            assert stored.resume_result["extras"]["error_code"] == expected_code
            _assert_no_canary(stored.resume_result, _CANARY_PATH_A)

        # Case B: Hosted agent run started by a human -> human approves -> secret_ref hidden
        run_tok = current_agent_run_id_var.set(uuid.uuid4())
        try:
            with act_binding("hosted-agent-1"):
                parked_hosted = await dispatch(
                    operator=_person_operator(tenant_a),
                    connector_id="dummyauth-test-1.0",
                    op_id="dummyauth.secret.write",
                    target=fake_target,
                    params={"kind": "missing"},
                )
        finally:
            current_agent_run_id_var.reset(run_tok)
        assert parked_hosted.status == "awaiting_approval", (
            parked_hosted.status,
            parked_hosted.error,
        )
        hosted_req_id = uuid.UUID(str(parked_hosted.extras["approval_request_id"]))
        async with get_sessionmaker()() as session:
            approved_hosted = await approve_request(
                session, hosted_req_id, operator=human_approver, params={"kind": "missing"}
            )
            await session.commit()
        res_hosted = await resume_dispatch_after_approval(
            operator=human_approver,
            request=approved_hosted,
            params={"kind": "missing"},
        )
        assert res_hosted.status == "error", res_hosted.error
        _assert_no_canary(res_hosted.model_dump(mode="json"), _CANARY_PATH_A)
        assert "secret_ref" not in res_hosted.extras
        async with get_sessionmaker()() as session:
            stored_hosted = await session.get(ApprovalRequest, hosted_req_id)
            assert stored_hosted is not None
        _assert_no_canary(stored_hosted.resume_result, _CANARY_PATH_A)
        with asker_view(stored_hosted):
            assert current_view().hide_secret_ref is True

        # Case C: Human requester (no hosted run) -> human approves -> secret_ref still shown
        res_human, stored_human = await _park_approve_resume(_person_operator(tenant_a), "missing")
        assert res_human.status == "error", res_human.error
        assert res_human.extras["secret_ref"] == _CANARY_PATH_A
        assert stored_human.resume_result is not None
        assert stored_human.resume_result["extras"]["secret_ref"] == _CANARY_PATH_A
    finally:
        reset_dispatcher_caches()
        clear_registry()


def test_connector_auth_failed_hides_secret_ref_in_upstream_fault_and_before_truncation() -> None:
    """secret_ref is hidden in upstream_message, upstream_fault, and long raw_message."""
    import httpx

    from meho_backplane.connectors._shared.soap_fault import SoapFault, attach_soap_fault
    from meho_backplane.operations._errors import result_connector_auth_failed

    req = httpx.Request("POST", "https://vc.example.test/api/session")
    fault_body = (
        f'{{"_typeName": "InvalidLogin", '
        f'"faultstring": "Login failed using {_CANARY_PATH_A} for svc"}}'
    )
    resp = httpx.Response(401, request=req, text=fault_body)
    http_err = httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)

    # Put _CANARY_PATH_A straddling the 256-char raw_message truncation boundary
    long_msg = ("x" * 245) + _CANARY_PATH_A + " trailing"
    exc = ConnectorAuthError(
        long_msg,
        status_code=401,
        cause="session_establish_401",
        target_name="vc-prod",
        host="vc.example.test",
        secret_ref=_CANARY_PATH_A,
    )
    exc.__cause__ = http_err

    agent_res = result_connector_auth_failed(
        "vmware.vm.list", exc, None, 12.0, hide_secret_ref=True
    )
    agent_dump = agent_res.model_dump(mode="json")
    assert agent_res.extras["error_code"] == "connector_auth_failed"
    _assert_no_canary(agent_dump, _CANARY_PATH_A)
    # No partial prefix of the canary path may survive truncation
    assert _CANARY_PATH_A[:16] not in (agent_res.extras.get("raw_message") or "")
    assert "the target's secret" in (agent_res.extras.get("upstream_message") or "")
    assert "the target's secret" in (
        (agent_res.extras.get("upstream_fault") or {}).get("faultstring") or ""
    )

    # Attached SOAP fault path (no HTTPStatusError cause)
    soap_exc = ConnectorAuthError(
        f"ESXi auth failed for {_CANARY_PATH_A}",
        status_code=401,
        cause="session_establish_401",
        target_name="esxi-01",
        host="esxi-01.example.test",
        secret_ref=_CANARY_PATH_A,
    )
    attach_soap_fault(
        soap_exc,
        SoapFault(
            faultcode="ServerFaultCode",
            fault_type="InvalidLogin",
            faultstring=f"Bad secret {_CANARY_PATH_A}",
        ),
    )
    soap_res = result_connector_auth_failed(
        "vmware.host.info", soap_exc, None, 8.0, hide_secret_ref=True
    )
    _assert_no_canary(soap_res.model_dump(mode="json"), _CANARY_PATH_A)
    assert "the target's secret" in (
        (soap_res.extras.get("upstream_fault") or {}).get("faultstring") or ""
    )

    # Person view still keeps the path intact
    person_res = result_connector_auth_failed(
        "vmware.host.info", soap_exc, None, 8.0, hide_secret_ref=False
    )
    assert _CANARY_PATH_A in (
        (person_res.extras.get("upstream_fault") or {}).get("faultstring") or ""
    )


def test_connector_auth_failed_hides_repr_and_json_escaped_secret_ref() -> None:
    """Python !r quoted paths and JSON-escaped slashes (\\/ or \\u002f) never leak to agents."""
    import json

    import httpx

    from meho_backplane.operations._errors import result_connector_auth_failed

    quoted_ref = "tenants/t1/db'\"canary-78"
    exc_repr = ConnectorAuthError(
        f"Microsoft login failed for {quoted_ref!r}",
        status_code=401,
        cause="session_establish_401",
        target_name="m365-prod",
        host="login.microsoftonline.com",
        secret_ref=quoted_ref,
        remediation=f"Check secret {quoted_ref!r} in Vault.",
    )
    res_repr = result_connector_auth_failed(
        "microsoft.user.list", exc_repr, None, 5.0, hide_secret_ref=True
    )
    dump_repr = json.dumps(res_repr.model_dump(mode="json"))
    assert "canary-78" not in dump_repr
    assert repr(quoted_ref) not in dump_repr

    # Raw JSON fault body using escaped slashes (\/ and \u002f) without a top-level "message" key
    req = httpx.Request("POST", "https://vc.example.test/api/session")
    escaped_slash = _CANARY_PATH_A.replace("/", r"\/")
    unicode_slash = _CANARY_PATH_A.replace("/", r"\u002f")
    fault_body = (
        '{"_typeName": "InvalidLogin", '
        f'"faultstring": "bad {escaped_slash}", "extra": "{unicode_slash}"}}'
    )
    resp = httpx.Response(401, request=req, text=fault_body)
    http_err = httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)
    exc_json = ConnectorAuthError(
        "login rejected",
        status_code=401,
        cause="session_establish_401",
        target_name="vc-prod",
        host="vc.example.test",
        secret_ref=_CANARY_PATH_A,
    )
    exc_json.__cause__ = http_err

    res_json = result_connector_auth_failed(
        "vmware.vm.list", exc_json, None, 6.0, hide_secret_ref=True
    )
    dump_json = json.dumps(res_json.model_dump(mode="json"))
    assert _CANARY_PATH_A not in dump_json
    assert escaped_slash not in dump_json
    assert "canary-secret-ref-alpha" not in dump_json

    # SOAP/XML entity-escaped paths (named, numeric, double HTML-escaped,
    # URL-encoded HTML entities, and excessive nested encoding fail-closed) must not leak.
    xml_ref = "tenants/t1/db&canary-78"
    for escaped in (
        "tenants/t1/db&amp;canary-78",
        "tenants/t1/db&#38;canary-78",
        "tenants/t1/db&#x26;canary-78",
        "tenants/t1/db&amp;amp;canary-78",
        "tenants%2Ft1%2Fdb%26amp%3Bcanary-78",
        "tenants/t1/db&amp;amp;amp;amp;amp;amp;amp;canary-78",
    ):
        soap_body = (
            '<?xml version="1.0"?><soapenv:Envelope><soapenv:Body><soapenv:Fault>'
            f"<faultstring>Login failed reading {escaped} on vCenter</faultstring>"
            "</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
        )
        soap_resp = httpx.Response(500, request=req, text=soap_body)
        soap_http_err = httpx.HTTPStatusError(
            "500 Internal Server Error", request=req, response=soap_resp
        )
        exc_xml = ConnectorAuthError(
            f"SOAP auth failed for {escaped}",
            status_code=500,
            cause="session_establish_401",
            target_name="vc-prod",
            host="vc.example.test",
            secret_ref=xml_ref,
            remediation=f"Restage {escaped} and retry.",
        )
        exc_xml.__cause__ = soap_http_err
        xml_res = result_connector_auth_failed(
            "vmware.vm.list", exc_xml, None, 5.0, hide_secret_ref=True
        )
        xml_dump = json.dumps(xml_res.model_dump(mode="json"))
        assert "canary-78" not in xml_dump
        assert xml_ref not in xml_dump
        assert escaped not in xml_dump
        assert "the target's secret" in (xml_res.extras.get("upstream_message") or "")
        assert "the target's secret" in (xml_res.extras.get("raw_message") or "")
        assert "the target's secret" in (xml_res.extras.get("remediation") or "")

    # Lowercase, partial, double, mixed URL-encoded, mixed escaped-slash,
    # and JSON unicode-escaped paths must not leak.
    url_ref = "tenants/t1/canary-99"
    for encoded in (
        "tenants%2ft1%2fcanary-99",
        "tenants%2Ft1/canary-99",
        "tenants%252Ft1%252Fcanary-99",
        "tenants%2ft1%2fcanary-99 and tenants%252ft1%252fcanary-99",
        r"tenants\u002ft1\u002fcanary-99",
        r"tenants\/t1/canary-99",
        r"tenants/t1\/canary-99",
        r"tenants\\/t1/canary-99",
        r"tenants\/t1%2fcanary-99",
    ):
        url_resp = httpx.Response(401, request=req, text=f"unauthorized path {encoded}")
        url_http_err = httpx.HTTPStatusError("401 Unauthorized", request=req, response=url_resp)
        exc_url = ConnectorAuthError(
            f"auth failed at {encoded}",
            status_code=401,
            cause="session_establish_401",
            target_name="vc-prod",
            host="vc.example.test",
            secret_ref=url_ref,
            remediation=f"Restage {encoded} and retry.",
        )
        exc_url.__cause__ = url_http_err
        url_res = result_connector_auth_failed(
            "vmware.vm.list", exc_url, None, 5.0, hide_secret_ref=True
        )
        url_dump = json.dumps(url_res.model_dump(mode="json"))
        assert "canary-99" not in url_dump
        assert url_ref not in url_dump
        assert encoded not in url_dump
        assert "the target's secret" in (url_res.extras.get("upstream_message") or "")
        assert "the target's secret" in (url_res.extras.get("raw_message") or "")
        assert "the target's secret" in (url_res.extras.get("remediation") or "")
