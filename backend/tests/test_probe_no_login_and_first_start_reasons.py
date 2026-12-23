# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for probes without a login (#8183) and first-start reachability causes (#8184).

Verifies:
* Harbor ``fingerprint()`` and ``probe()`` work without a configured login
  (``secret_ref=None`` or blank) by reading Harbor's public ``systeminfo`` and
  ``health`` endpoints with no ``Authorization`` header, and fail closed on
  malformed JSON, TLS errors, and transport errors without leaking secrets.
* Connectors that need a login (both those that let the credential-read error
  out and those like Keycloak that catch it and return an unreachable result)
  return the exact same HTTP 422 ``target_no_login`` answer across REST probe,
  console re-probe, and dispatched ``targets.probe`` — never HTTP 500 and
  never blaming the secret store.
* Second-tenant isolation holds on the probe route (404, not 422) and agent
  callers receive operator-only remediation text without store paths.
* First-start reachability (``first_start._probe_one`` and
  ``first_start.check_reachability``) distinguishes network failure, TLS
  certificate failure, missing login, refused login, unreadable secret, and
  Vault cross-tenant person requirement instead of calling every failure
  "did not answer".
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane import first_start
from meho_backplane.api.v1.targets import router as targets_router
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.credential_backend import (
    CREDENTIAL_BACKEND_REGISTRY,
    CredentialsReadError,
)
from meho_backplane.connectors._shared.fingerprint import unreachable_fingerprint
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretUnconfiguredError,
    load_vault_secret_data,
)
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.keycloak import KeycloakConnector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import (
    AuthModel,
    FingerprintResult,
    OperationResult,
    ProbeResult,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.db.models import Tenant
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations._errors_target_secret import (
    result_target_no_login,
    target_secret_error_detail,
)
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import bind_signed_in_rest_view

_TENANT_A = UUID("00000000-0000-0000-0000-00000000b154")
_TENANT_B = UUID("00000000-0000-0000-0000-00000000b155")
_CANARY_SECRET = "canary-no-login-secret-94812"


@dataclass
class _StubTarget:
    name: str
    host: str
    port: int | None = 443
    product: str = "harbor"
    secret_ref: str | None = None
    auth_model: str | None = AuthModel.SHARED_SERVICE_ACCOUNT.value
    extras: dict[str, Any] = field(default_factory=dict)
    verify_tls: bool = True
    tls_ca_pin: str | None = None
    tls_server_name: str | None = None
    id: UUID = field(default_factory=uuid4)
    tenant_id: UUID = _TENANT_A


def _operator(
    *,
    tenant_id: UUID = _TENANT_A,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    kind: PrincipalKind = PrincipalKind.USER,
) -> Operator:
    return Operator(
        sub=f"op-{tenant_id.hex[-4:]}-{kind.value}",
        name="Test Operator",
        email=None,
        raw_jwt="header.payload.sig",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=kind,
    )


@pytest.fixture(autouse=True)
def _settings_and_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test.invalid/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test.invalid")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    get_settings.cache_clear()
    clear_registry()
    register_connector_v2(
        product=HarborConnector.product,
        version=HarborConnector.version,
        impl_id=HarborConnector.impl_id,
        cls=HarborConnector,
    )
    register_connector_v2(
        product=HarborConnector.product,
        version="",
        impl_id="",
        cls=HarborConnector,
    )
    register_connector_v2(
        product=KeycloakConnector.product,
        version=KeycloakConnector.version,
        impl_id=KeycloakConnector.impl_id,
        cls=KeycloakConnector,
    )
    register_connector_v2(
        product=KeycloakConnector.product,
        version="",
        impl_id="",
        cls=KeycloakConnector,
    )
    yield
    clear_registry()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Harbor unauthenticated fingerprint() & probe()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [None, "", "   "], ids=["none", "empty", "spaces"])
async def test_harbor_fingerprint_and_probe_succeed_without_login(
    secret_ref: str | None,
) -> None:
    """Harbor probes systeminfo and health with no Authorization header when secret_ref is unset."""
    loader_called = False

    async def _fail_if_called(_t: Any, _o: Any) -> dict[str, str]:
        nonlocal loader_called
        loader_called = True
        raise AssertionError("credentials loader must not run when secret_ref is unset")

    connector = HarborConnector(credentials_loader=_fail_if_called)
    target = _StubTarget(
        name="harbor-nologin",
        host="harbor-nologin.test.invalid",
        secret_ref=secret_ref,
    )

    async with respx.mock(base_url="https://harbor-nologin.test.invalid") as mock:
        sys_route = mock.get("/api/v2.0/systeminfo").respond(
            200,
            json={
                "harbor_version": "v2.12.1-deadbeef",
                "auth_mode": "oidc_auth",
                "registry_url": "harbor-nologin.test.invalid",
                "external_url": "https://harbor-nologin.test.invalid",
            },
        )
        health_route = mock.get("/api/v2.0/health").respond(
            200,
            json={"status": "healthy", "components": [{"name": "core", "status": "healthy"}]},
        )
        fp = await connector.fingerprint(target, operator=_operator())
        probe = await connector.probe(target)

    assert not loader_called
    assert sys_route.called
    assert "authorization" not in {k.lower() for k in sys_route.calls[0].request.headers}
    assert health_route.called
    assert "authorization" not in {k.lower() for k in health_route.calls[0].request.headers}
    assert fp.reachable is True
    assert fp.version == "v2.12.1"
    assert fp.build == "deadbeef"
    assert fp.extras["no_login"] is True
    assert probe.ok is True
    await connector.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body", "expected_reason"),
    [
        (200, b"[]", "other"),
        (200, b"not-json", "other"),
        (503, b'{"error":"down"}', "other"),
    ],
    ids=["json-list", "invalid-json", "http-503"],
)
async def test_harbor_no_login_fingerprint_fails_closed_on_bad_answers(
    status_code: int, body: bytes, expected_reason: str
) -> None:
    """Malformed, non-object, or 5xx responses fail closed as reachable=False."""
    connector = HarborConnector()
    target = _StubTarget(name="harbor-bad", host="harbor-bad.test.invalid", secret_ref=None)

    async with respx.mock(base_url="https://harbor-bad.test.invalid") as mock:
        mock.get("/api/v2.0/systeminfo").respond(status_code, content=body)
        fp = await connector.fingerprint(target, operator=_operator())

    assert fp.reachable is False
    assert fp.reason == expected_reason
    await connector.aclose()


@pytest.mark.asyncio
async def test_harbor_no_login_probe_fails_closed_on_non_object_json() -> None:
    """probe() returns ok=False without crashing on non-object JSON."""
    connector = HarborConnector()
    target = _StubTarget(name="harbor-bad", host="harbor-bad.test.invalid", secret_ref=None)

    async with respx.mock(base_url="https://harbor-bad.test.invalid") as mock:
        mock.get("/api/v2.0/health").respond(200, content=b'["not-an-object"]')
        result = await connector.probe(target)

    assert result.ok is False
    assert result.reason == "ValueError"
    await connector.aclose()


@pytest.mark.asyncio
async def test_harbor_no_login_preserves_tls_failure_reason_without_leaking_text() -> None:
    """TLS verification errors on unauthenticated Harbor probes surface as tls_failed."""
    connector = HarborConnector()
    target = _StubTarget(name="harbor-tls", host="harbor-tls.test.invalid", secret_ref=None)
    cert_err = ssl.SSLCertVerificationError(1, f"bad cert {_CANARY_SECRET}")

    def _raise_tls(_req: httpx.Request) -> httpx.Response:
        raise cert_err

    async with respx.mock(base_url="https://harbor-tls.test.invalid") as mock:
        mock.get("/api/v2.0/systeminfo").mock(side_effect=_raise_tls)
        fp = await connector.fingerprint(target, operator=_operator())

    assert fp.reachable is False
    assert fp.reason == "tls_failed"
    assert _CANARY_SECRET not in repr(fp)
    await connector.aclose()


@pytest.mark.asyncio
async def test_harbor_with_secret_ref_still_uses_operator_credentials() -> None:
    """A Harbor target with secret_ref still sends HTTP Basic auth using the passed operator."""
    seen_operators: list[str] = []

    async def _loader(_t: Any, op: Operator) -> dict[str, str]:
        seen_operators.append(op.sub)
        return {"username": "robot$ci", "password": _CANARY_SECRET}

    connector = HarborConnector(credentials_loader=_loader)
    target = _StubTarget(
        name="harbor-auth",
        host="harbor-auth.test.invalid",
        secret_ref=f"tenants/{_TENANT_A}/harbor-auth",
    )
    op = _operator()

    async with respx.mock(base_url="https://harbor-auth.test.invalid") as mock:
        route = mock.get("/api/v2.0/systeminfo").respond(
            200, json={"harbor_version": "v2.11.0-1111"}
        )
        fp = await connector.fingerprint(target, operator=op)

    assert fp.reachable is True
    assert "no_login" not in fp.extras
    assert seen_operators == [op.sub]
    assert route.calls[0].request.headers["authorization"].startswith("Basic ")
    assert _CANARY_SECRET not in repr(fp)
    await connector.aclose()


# ---------------------------------------------------------------------------
# Uniform HTTP 422 target_no_login across connectors (#8183)
# ---------------------------------------------------------------------------


class _DirectNoLoginConnector(Connector):
    """Connector that lets TargetSecretUnconfiguredError propagate directly."""

    product = "directnologin"
    version = "1.x"
    impl_id = "directnologin"

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        await load_vault_secret_data(target, operator)
        raise AssertionError("unreachable")

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


class _CatchingNoLoginConnector(Connector):
    """Connector (like Keycloak) that catches CredentialsReadError and returns unreachable."""

    product = "catchingnologin"
    version = "1.x"
    impl_id = "catchingnologin"

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        try:
            await load_vault_secret_data(target, operator)
        except CredentialsReadError as exc:
            return unreachable_fingerprint(
                exc, vendor="Test", product=self.product, probe_method="test"
            )
        raise AssertionError("unreachable")

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


async def _seed_tenants_and_target(
    *,
    tenant_id: UUID,
    name: str,
    product: str,
    host: str,
    secret_ref: str | None = None,
    extras: dict[str, Any] | None = None,
    fingerprint: dict[str, Any] | None = None,
) -> TargetORM:
    async with get_sessionmaker()() as session, session.begin():
        for tid, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
            existing = await session.get(Tenant, tid)
            if existing is None:
                session.add(Tenant(id=tid, slug=slug, name=slug))
        row = TargetORM(
            tenant_id=tenant_id,
            name=name,
            product=product,
            host=host,
            port=443,
            secret_ref=secret_ref,
            extras=extras or {},
            fingerprint=fingerprint,
        )
        session.add(row)
        await session.flush()
        return row


def _probe_app(current_operator: Operator) -> TestClient:
    app = FastAPI()
    app.include_router(targets_router)

    async def _bound_operator() -> Operator:
        bind_signed_in_rest_view()
        return current_operator

    app.dependency_overrides[verify_jwt_and_bind] = _bound_operator
    return TestClient(app)


@pytest.mark.asyncio
async def test_probe_no_login_returns_uniform_422_across_connectors_and_preserves_db() -> None:
    """Keycloak, a letting-out connector, and a catching connector all answer identical 422."""
    register_connector_v2(
        product=_DirectNoLoginConnector.product,
        version=_DirectNoLoginConnector.version,
        impl_id=_DirectNoLoginConnector.impl_id,
        cls=_DirectNoLoginConnector,
    )
    register_connector_v2(
        product=_CatchingNoLoginConnector.product,
        version=_CatchingNoLoginConnector.version,
        impl_id=_CatchingNoLoginConnector.impl_id,
        cls=_CatchingNoLoginConnector,
    )
    prior_fp = {"vendor": "keep", "product": "keycloak", "reachable": True, "version": "26.0"}
    await _seed_tenants_and_target(
        tenant_id=_TENANT_A,
        name="kc-nologin",
        product="keycloak",
        host="kc.test.invalid",
        secret_ref=None,
        extras={"managed_realm": "app"},
        fingerprint=prior_fp,
    )
    await _seed_tenants_and_target(
        tenant_id=_TENANT_A,
        name="direct-nologin",
        product=_DirectNoLoginConnector.product,
        host="direct.test.invalid",
        secret_ref=None,
    )
    await _seed_tenants_and_target(
        tenant_id=_TENANT_A,
        name="catching-nologin",
        product=_CatchingNoLoginConnector.product,
        host="catching.test.invalid",
        secret_ref="   ",
    )

    client = _probe_app(_operator(tenant_id=_TENANT_A))
    details: dict[str, dict[str, Any]] = {}
    with capture_logs() as logs:
        for name in ("kc-nologin", "direct-nologin", "catching-nologin"):
            resp = client.post(f"/api/v1/targets/{name}/probe")
            assert resp.status_code == 422, f"{name}: {resp.status_code} {resp.text}"
            detail = resp.json()["detail"]
            assert detail["error"] == "target_no_login"
            assert detail["target"] == name
            assert "has no login configured" in detail["message"]
            assert "MEHO did not call the secret store." in detail["message"]
            assert "from the secret store" not in detail["message"]
            assert "fingerprint_failed" not in str(detail)
            details[name] = detail

    # All three connectors produce the exact same message template (differing only in target name).
    normalized = {detail["message"].replace(name, "<TARGET>") for name, detail in details.items()}
    assert len(normalized) == 1, normalized

    # Prior fingerprint on kc-nologin survived untouched.
    async with get_sessionmaker()() as session:
        refreshed = (
            await session.execute(select(TargetORM).where(TargetORM.name == "kc-nologin"))
        ).scalar_one()
        assert refreshed.fingerprint == prior_fp

    # 2nd-tenant caller receives 404, not 422.
    other_client = _probe_app(_operator(tenant_id=_TENANT_B))
    cross_resp = other_client.post("/api/v1/targets/kc-nologin/probe")
    assert cross_resp.status_code == 404
    assert "target_no_login" not in cross_resp.text
    assert logs


@pytest.mark.asyncio
async def test_probe_no_login_for_harbor_succeeds_over_rest_route() -> None:
    """REST probe of a Harbor target with secret_ref=None returns 200 reachable=True."""
    await _seed_tenants_and_target(
        tenant_id=_TENANT_A,
        name="harbor-rest-nologin",
        product="harbor",
        host="harbor-rest.test.invalid",
        secret_ref=None,
    )
    client = _probe_app(_operator(tenant_id=_TENANT_A))
    with respx.mock(base_url="https://harbor-rest.test.invalid") as mock:
        mock.get("/api/v2.0/systeminfo").respond(
            200,
            json={"harbor_version": "v2.11.2-abcd1234", "auth_mode": "db_auth"},
        )
        resp = client.post("/api/v1/targets/harbor-rest-nologin/probe")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reachable"] is True
    assert body["version"] == "v2.11.2"
    assert body["extras"]["no_login"] is True


def test_target_no_login_error_shape_respects_hide_secret_ref() -> None:
    """Agent callers get operator-only remediation without CLI --secret-ref paths."""
    exc = TargetSecretUnconfiguredError(target_name="kc-prod")
    op_detail = target_secret_error_detail(exc, tenant_id=_TENANT_A, hide_secret_ref=False)
    agent_detail = target_secret_error_detail(exc, tenant_id=_TENANT_A, hide_secret_ref=True)
    op_result = result_target_no_login("targets.probe", exc, duration_ms=1.5, hide_secret_ref=True)

    assert op_detail["error"] == "target_no_login"
    assert "`meho targets update kc-prod --secret-ref <path>`" in op_detail["remediation"]
    assert agent_detail["error"] == "target_no_login"
    assert "--secret-ref" not in agent_detail["message"]
    assert "Ask an operator" in agent_detail["remediation"]
    assert op_result.status == "error"
    assert op_result.extras["error_code"] == "target_no_login"


@pytest.mark.parametrize("unsafe_name", ["kc prod", "kc;id", "$(whoami)", "-rf", "bad\nline"])
def test_target_no_login_unsafe_target_name_omits_pasteable_command(unsafe_name: str) -> None:
    """Target names with spaces or shell metacharacters omit the ready-to-paste CLI command."""
    exc = TargetSecretUnconfiguredError(target_name=unsafe_name)
    detail = target_secret_error_detail(exc, tenant_id=_TENANT_A, hide_secret_ref=False)

    assert detail["error"] == "target_no_login"
    assert "`meho targets update" not in detail["remediation"]
    assert "`meho targets update" not in detail["message"]
    assert "no ready-to-paste command is shown" in detail["remediation"]
    assert "Credential card" in detail["remediation"]


@pytest.mark.asyncio
async def test_probe_no_login_agent_caller_omits_secret_ref_syntax_over_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent caller hitting REST probe on a no-login target gets 422 without CLI ref syntax."""
    from meho_backplane.connectors.targets import probe as targets_probe_mod

    async def _allow_probe(_op: Any, _t: Any) -> None:
        return None

    monkeypatch.setattr(targets_probe_mod, "probe_policy_refusal", _allow_probe)
    await _seed_tenants_and_target(
        tenant_id=_TENANT_A,
        name="kc-agent-nologin",
        product="keycloak",
        host="kc-agent.test.invalid",
        secret_ref=None,
        extras={"managed_realm": "app"},
    )
    agent_op = _operator(
        tenant_id=_TENANT_A,
        role=TenantRole.OPERATOR,
        kind=PrincipalKind.AGENT,
    )
    client = _probe_app(agent_op)
    resp = client.post("/api/v1/targets/kc-agent-nologin/probe")
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["error"] == "target_no_login"
    assert "--secret-ref" not in detail["message"]
    assert "Ask an operator" in detail["remediation"]


# ---------------------------------------------------------------------------
# First-start reachability separates real failure causes (#8184)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_start_probe_one_classifies_each_real_cause() -> None:
    """_probe_one separates no_login, tls_error, login_refused, secret_unreadable, up, and down."""

    class _TlsFailConnector(Connector):
        product = "fs_tls"
        version = "1.x"
        impl_id = "fs_tls"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            err = ssl.SSLCertVerificationError(1, f"untrusted {_CANARY_SECRET}")
            return unreachable_fingerprint(err, vendor="T", product="fs_tls", probe_method="t")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _AuthFailConnector(Connector):
        product = "fs_auth"
        version = "1.x"
        impl_id = "fs_auth"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            err = httpx.HTTPStatusError(
                f"bad login {_CANARY_SECRET}",
                request=httpx.Request("GET", "https://auth.test.invalid/api"),
                response=httpx.Response(401),
            )
            return unreachable_fingerprint(err, vendor="T", product="fs_auth", probe_method="t")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _VaultMissingConnector(Connector):
        product = "fs_secret"
        version = "1.x"
        impl_id = "fs_secret"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            raise TargetSecretNotFoundError(target_name=target.name, secret_ref="tenants/a/s")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _VaultForbiddenConnector(Connector):
        product = "fs_forbidden"
        version = "1.x"
        impl_id = "fs_forbidden"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            raise TargetSecretForbiddenError(target_name=target.name, secret_ref="tenants/a/f")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _VaultDownConnector(Connector):
        product = "fs_vaultdown"
        version = "1.x"
        impl_id = "fs_vaultdown"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            raise VaultClientError(f"vault unreachable {_CANARY_SECRET}")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _NetworkDownConnector(Connector):
        product = "fs_down"
        version = "1.x"
        impl_id = "fs_down"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            raise httpx.ConnectError(f"refused {_CANARY_SECRET}")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    for cls in (
        _DirectNoLoginConnector,
        _CatchingNoLoginConnector,
        _TlsFailConnector,
        _AuthFailConnector,
        _VaultMissingConnector,
        _VaultForbiddenConnector,
        _VaultDownConnector,
        _NetworkDownConnector,
    ):
        register_connector_v2(
            product=cls.product, version=cls.version, impl_id=cls.impl_id, cls=cls
        )

    op = _operator(tenant_id=_TENANT_A)
    kc_target = _StubTarget(
        name="kc-nologin",
        host="kc.test.invalid",
        product="keycloak",
        secret_ref=None,
        extras={"managed_realm": "app"},
    )
    direct_target = _StubTarget(
        name="direct-nologin",
        host="direct.test.invalid",
        product="directnologin",
        secret_ref=None,
    )
    tls_target = _StubTarget(
        name="tls-bad", host="tls.test.invalid", product="fs_tls", secret_ref=None
    )
    auth_target = _StubTarget(
        name="auth-bad",
        host="auth.test.invalid",
        product="fs_auth",
        secret_ref=f"tenants/{_TENANT_A}/auth-bad",
    )
    secret_target = _StubTarget(
        name="secret-missing",
        host="sec.test.invalid",
        product="fs_secret",
        secret_ref=f"tenants/{_TENANT_A}/secret-missing",
    )
    forbidden_target = _StubTarget(
        name="secret-denied",
        host="sec2.test.invalid",
        product="fs_forbidden",
        secret_ref=f"tenants/{_TENANT_A}/secret-denied",
    )
    vault_down_target = _StubTarget(
        name="vault-down",
        host="sec3.test.invalid",
        product="fs_vaultdown",
        secret_ref=f"tenants/{_TENANT_A}/vault-down",
    )
    down_target = _StubTarget(
        name="net-down", host="down.test.invalid", product="fs_down", secret_ref=None
    )
    harbor_target = _StubTarget(
        name="harbor-ok", host="harbor-ok.test.invalid", product="harbor", secret_ref=None
    )

    async with respx.mock(base_url="https://harbor-ok.test.invalid") as mock:
        mock.get("/api/v2.0/systeminfo").respond(200, json={"harbor_version": "v2.11.0"})
        assert await first_start._probe_one(harbor_target, op) == "up"  # type: ignore[arg-type]

    assert await first_start._probe_one(kc_target, op) == "no_login"  # type: ignore[arg-type]
    assert await first_start._probe_one(direct_target, op) == "no_login"  # type: ignore[arg-type]
    assert await first_start._probe_one(tls_target, op) == "tls_error"  # type: ignore[arg-type]
    assert await first_start._probe_one(auth_target, op) == "login_refused"  # type: ignore[arg-type]
    assert await first_start._probe_one(secret_target, op) == "secret_unreadable"  # type: ignore[arg-type]
    assert await first_start._probe_one(forbidden_target, op) == "secret_unreadable"  # type: ignore[arg-type]
    assert await first_start._probe_one(vault_down_target, op) == "secret_unreadable"  # type: ignore[arg-type]
    assert await first_start._probe_one(down_target, op) == "down"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_first_start_reachability_message_names_each_cause_separately() -> None:
    """check_reachability puts each target in its exact cause bucket with no secret leak."""
    targets_list: list[Any] = [
        _StubTarget(name="t-up", host="up.test.invalid"),
        _StubTarget(name="t-down", host="down.test.invalid"),
        _StubTarget(name="t-tls", host="tls.test.invalid"),
        _StubTarget(name="t-nologin", host="nologin.test.invalid"),
        _StubTarget(name="t-auth", host="auth.test.invalid"),
        _StubTarget(name="t-secret", host="secret.test.invalid"),
    ]
    outcomes: dict[str, first_start.ProbeOutcome] = {
        "t-up": "up",
        "t-down": "down",
        "t-tls": "tls_error",
        "t-nologin": "no_login",
        "t-auth": "login_refused",
        "t-secret": "secret_unreadable",
    }

    async def _list(_tid: Any = None) -> list[Any]:
        return targets_list

    async def _probe(target: Any, _op: Any) -> first_start.ProbeOutcome:
        return outcomes[target.name]

    line = await first_start.check_reachability(
        tenant_id=_TENANT_A, list_targets=_list, probe_one=_probe
    )

    assert line.status == "fail"
    assert "These systems did not answer: t-down." in line.message
    assert "These systems failed the TLS certificate check: t-tls." in line.message
    assert "These systems have no login configured in MEHO: t-nologin." in line.message
    assert "These systems answered, but refused the login in MEHO: t-auth." in line.message
    assert (
        "These systems have a secret MEHO could not read from the secret store: t-secret."
        in line.message
    )
    assert "t-up" not in line.message
    assert _CANARY_SECRET not in line.message


@pytest.mark.asyncio
async def test_first_start_only_no_login_does_not_say_did_not_answer() -> None:
    """When the only problem is missing logins, the line never says 'did not answer'."""
    targets_list: list[Any] = [
        _StubTarget(name="kc-1", host="kc-1.test.invalid"),
        _StubTarget(name="harbor-1", host="harbor-1.test.invalid"),
    ]

    async def _list(_tid: Any = None) -> list[Any]:
        return targets_list

    async def _probe(target: Any, _op: Any) -> first_start.ProbeOutcome:
        return "no_login" if target.name == "kc-1" else "up"

    line = await first_start.check_reachability(
        tenant_id=_TENANT_A, list_targets=_list, probe_one=_probe
    )

    assert line.status == "fail"
    assert "did not answer" not in line.message
    assert "These systems have no login configured in MEHO: kc-1." in line.message
    assert "harbor-1" not in line.message


@pytest.mark.asyncio
async def test_first_start_probe_one_preserves_store_error_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded store failure stays secret_unreadable on TimeoutError or no-ref fallback."""

    class _TimeoutStore:
        async def load_secret_data(
            self, secret_ref: str, operator: Any, **_: Any
        ) -> dict[str, object]:
            raise TimeoutError(f"store timed out {_CANARY_SECRET}")

    class _StoreThenTimeoutConnector(Connector):
        product = "fs_store_timeout"
        version = "1.x"
        impl_id = "fs_store_timeout"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            await load_vault_secret_data(target, operator)
            raise AssertionError("unreachable")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    class _StoreThenNoRefFallbackConnector(Connector):
        product = "fs_store_then_noref"
        version = "1.x"
        impl_id = "fs_store_then_noref"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            try:
                await load_vault_secret_data(target, operator)
            except TimeoutError:
                fallback = _StubTarget(name=target.name, host=target.host, secret_ref=None)
                await load_vault_secret_data(fallback, operator)
            raise AssertionError("unreachable")

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    monkeypatch.setitem(CREDENTIAL_BACKEND_REGISTRY, "made-up-timeout", _TimeoutStore())
    for cls in (_StoreThenTimeoutConnector, _StoreThenNoRefFallbackConnector):
        register_connector_v2(
            product=cls.product, version=cls.version, impl_id=cls.impl_id, cls=cls
        )

    op = _operator(tenant_id=_TENANT_A)
    t_timeout = _StubTarget(
        name="t-store-timeout",
        host="store-timeout.test.invalid",
        product="fs_store_timeout",
        secret_ref="made-up-timeout:tenants/a/s",
    )
    t_fallback = _StubTarget(
        name="t-store-fallback",
        host="store-fallback.test.invalid",
        product="fs_store_then_noref",
        secret_ref="made-up-timeout:tenants/a/s",
    )

    assert await first_start._probe_one(t_timeout, op) == "secret_unreadable"  # type: ignore[arg-type]
    assert await first_start._probe_one(t_fallback, op) == "secret_unreadable"  # type: ignore[arg-type]
