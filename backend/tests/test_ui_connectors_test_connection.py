# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the "Test connection" button on the target page.

``POST /ui/connectors/{name}/test-connection`` runs three steps: the
credential, the product and version, and a first read. The harness is the one
of the Operations page tests: a small app with the console session and CSRF
layers, and a recording connector that serves one ingested ``safe`` read.
The secret store is faked at ``call_operation`` of the Vault page, as in the
credential card tests.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.connectors.target_form import CredentialField, CredentialWay
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError
from tests.test_ui_operations import (  # noqa: F401  (_bff_env is an autouse fixture)
    _OP_ADMIN,
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,
    _client_with_role_and_csrf,
    _csrf_headers,
    _RecordingHttpConnector,
    _seed_tenant,
)

_PASSWORD = "made-up-password-9f3"
_PING = "GET:/ping"
_LIST = "GET:/things"
_VERSIONS = "meho_backplane.ui.routes.vault.routes.call_operation"
_READ = "meho_backplane.ui.routes.connectors.connection_check.call_operation"
_VAULT_ID = "meho_backplane.ui.routes.connectors.connection_check._vault_connector_id"
_FORGET = "meho_backplane.api.v1.targets.forget_target_in_connectors"


def _fingerprint(version: str = "3.1", *, reachable: bool = True) -> FingerprintResult:
    return FingerprintResult(
        vendor="Acme",
        product="tcprod",
        version=version,
        reachable=reachable,
        probed_at=datetime.now(UTC),
        probe_method="test",
    )


class _Base(_RecordingHttpConnector):
    product = "tcprod"
    version = "3"
    impl_id = "tcprod-rest"
    supported_version_range = ">=3,<4"
    credential_ways = ()
    fingerprint_error: BaseException | None = None
    fingerprint_result: FingerprintResult | None = None

    async def fingerprint(  # type: ignore[override]
        self, target: Any, operator: Any = None
    ) -> FingerprintResult:
        if self.fingerprint_error is not None:
            raise self.fingerprint_error
        return self.fingerprint_result or _fingerprint()


class _WithTestRead(_Base):
    test_operation = _PING


class _WithoutTestRead(_Base):
    pass


class _NeedsCredential(_WithTestRead):
    credential_ways = (
        CredentialWay(
            key="password",
            label="Password",
            fields=(CredentialField(name="password", label="Password"),),
        ),
    )


def _register(cls: type[_Base]) -> type[_Base]:
    register_connector_v2(product="tcprod", version="3", impl_id="tcprod-rest", cls=cls)
    return cls


def _seed_op(
    op_id: str,
    *,
    schema: dict[str, Any] | None = None,
    safety_level: str = "safe",
    requires_approval: bool = False,
    is_enabled: bool = True,
) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                EndpointDescriptor(
                    id=uuid.uuid4(),
                    tenant_id=None,
                    product="tcprod",
                    version="3",
                    impl_id="tcprod-rest",
                    op_id=op_id,
                    source_kind="ingested",
                    method="GET",
                    path=op_id.split(":", 1)[1],
                    summary=f"Summary of {op_id}.",
                    description="A test read.",
                    parameter_schema=schema or {"type": "object", "properties": {}},
                    safety_level=safety_level,
                    requires_approval=requires_approval,
                    is_enabled=is_enabled,
                )
            )

    asyncio.run(_do())


def _seed_target(
    name: str = "tc-1", *, secret_ref: str | None = None, product: str = "tcprod"
) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                TargetORM(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    name=name,
                    aliases=[],
                    product=product,
                    version="3",
                    host="host.example.test",
                    port=443,
                    secret_ref=secret_ref,
                    auth_model="shared_service_account",
                    vpn_required=False,
                    extras={},
                )
            )

    asyncio.run(_do())


def _load_target(name: str = "tc-1") -> TargetORM:
    async def _do() -> TargetORM:
        async with get_sessionmaker()() as session:
            return (
                await session.execute(select(TargetORM).where(TargetORM.name == name))
            ).scalar_one()

    return asyncio.run(_do())


def _audit_op_ids() -> list[str]:
    async def _do() -> list[str]:
        async with get_sessionmaker()() as session:
            rows = (await session.execute(select(AuditLog))).scalars().all()
            return [str(r.payload.get("op_id")) for r in rows if r.payload]

    return asyncio.run(_do())


def _post(
    role: TenantRole = TenantRole.TENANT_ADMIN,
    name: str = "tc-1",
    data: dict[str, str] | None = None,
) -> Any:
    sub = _OP_ADMIN if role == TenantRole.TENANT_ADMIN else _OP_OPERATOR
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=sub, role=role
    )
    with mock:
        return client.post(
            f"/ui/connectors/{name}/test-connection",
            headers=_csrf_headers(csrf),
            data=data or {},
        )


def _states(body: str) -> list[str]:
    import re

    return re.findall(r'data-step-state="(\w+)"', body)


def _versions(version: int | None = 3, *, fault: str | None = None) -> Any:
    async def _fake(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        if fault is not None:
            return {
                "status": "error",
                "op_id": "vault.kv.versions",
                "result": None,
                "error": "failed",
                "extras": {"error_code": "connector_error", "exception_class": fault},
            }
        return {
            "status": "ok",
            "op_id": "vault.kv.versions",
            "result": {
                "current_version": version,
                "versions": {
                    str(version): {
                        "created_time": "2026-11-20T10:00:00Z",
                        "deletion_time": "",
                        "destroyed": False,
                    }
                },
            },
            "error": None,
            "extras": {},
        }

    return _fake


def _setup_ok() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_WithTestRead)
    _seed_op(_PING)
    _seed_target()


def test_all_three_steps_pass_and_the_read_is_audited() -> None:
    _setup_ok()
    response = _post()
    assert response.status_code == 200, response.text
    body = response.text
    assert _states(body) == ["ok", "ok", "ok"]
    assert "This connector needs no credential." in body
    assert "Detected tcprod 3.1." in body
    assert 'data-run-status="ok"' in body
    assert "sent" in body
    assert _PING in _audit_op_ids()
    stored = _load_target().fingerprint
    assert stored is not None
    assert stored["version"] == "3.1"


def test_step_one_sends_the_same_secret_ref_and_drops_kept_logins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_NeedsCredential)
    _seed_op(_PING)
    ref = f"tenants/{_TENANT_A}/tc-1"
    _seed_target(secret_ref=ref)
    before = _load_target()
    forget = AsyncMock()
    monkeypatch.setattr(_FORGET, forget)
    monkeypatch.setattr(_VERSIONS, _versions())
    monkeypatch.setattr(_VAULT_ID, AsyncMock(return_value="vault-1.x"))
    response = _post()
    assert response.status_code == 200, response.text
    assert _states(response.text) == ["ok", "ok", "ok"]
    assert f"secret/{ref}" in response.text
    assert "version 3" in response.text
    forget.assert_awaited()
    after = _load_target()
    assert after.secret_ref == ref
    assert after.connection_changed_at is not None
    assert before.connection_changed_at != after.connection_changed_at


def test_no_stored_credential_stops_at_step_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_NeedsCredential)
    _seed_op(_PING)
    _seed_target(secret_ref=f"tenants/{_TENANT_A}/tc-1")
    monkeypatch.setattr(_VERSIONS, _versions(fault="InvalidPath"))
    monkeypatch.setattr(_VAULT_ID, AsyncMock(return_value="vault-1.x"))
    response = _post()
    assert _states(response.text) == ["failed", "not_run", "not_run"]
    assert "No credential is stored at" in response.text
    assert _load_target().fingerprint is None


def test_target_without_a_secret_path_stops_at_step_one() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_NeedsCredential)
    _seed_target(secret_ref=None)
    response = _post()
    assert _states(response.text) == ["failed", "not_run", "not_run"]
    assert "has no secret path" in response.text


def test_secret_store_refusal_stops_at_step_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_NeedsCredential)
    _seed_target(secret_ref=f"tenants/{_TENANT_A}/tc-1")

    async def _forbidden(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "error",
            "result": None,
            "error": "vault said no: https://vault.example.test:8200",
            "extras": {"error_code": "connector_vault_forbidden"},
        }

    monkeypatch.setattr(_VERSIONS, _forbidden)
    monkeypatch.setattr(_VAULT_ID, AsyncMock(return_value="vault-1.x"))
    response = _post()
    assert _states(response.text) == ["failed", "not_run", "not_run"]
    assert "refused MEHO the read" in response.text
    assert "vault.example.test" not in response.text


def test_an_unreadable_secret_store_is_not_shown_as_no_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_NeedsCredential)
    _seed_target(secret_ref=f"tenants/{_TENANT_A}/tc-1")
    monkeypatch.setattr(_VERSIONS, _versions(fault="ConnectionError"))
    monkeypatch.setattr(_VAULT_ID, AsyncMock(return_value="vault-1.x"))
    response = _post()
    assert _states(response.text) == ["failed", "not_run", "not_run"]
    assert "could not read the details" in response.text
    assert "No credential is stored" not in response.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            TargetSecretNotFoundError(target_name="tc-1", secret_ref="tenants/x/tc-1"),
            "target_secret_not_found",
        ),
        (
            TargetSecretForbiddenError(target_name="tc-1", secret_ref="tenants/x/tc-1"),
            "connector_vault_forbidden",
        ),
        (TargetDestinationBlockedError("blocked-fixed-text"), "blocked-fixed-text"),
        (httpx.ConnectError("boom " + _PASSWORD), "could not reach the system"),
        (
            httpx.HTTPStatusError(
                "bad " + _PASSWORD,
                request=httpx.Request("GET", "https://h.example.test/"),
                response=httpx.Response(401),
            ),
            "refused the login",
        ),
        (
            RuntimeError("raw system text " + _PASSWORD),
            "The probe of the system failed (RuntimeError)",
        ),
    ],
)
def test_step_two_failures_say_why_and_stop(error: BaseException, expected: str) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    failing_cls = type("failing_cls", (_WithTestRead,), {"fingerprint_error": error})
    _register(failing_cls)
    _seed_op(_PING)
    _seed_target()
    with capture_logs() as logs:
        response = _post()
    assert response.status_code == 200, response.text
    assert _states(response.text) == ["ok", "failed", "not_run"]
    assert expected in response.text
    assert _PASSWORD not in response.text
    # The existing probe log line keeps the exception for the server log; the
    # check itself logs no text of the system.
    assert not [
        e for e in logs if _PASSWORD in repr(e) and e["event"] != "probe_fingerprint_failed"
    ]
    assert _PING not in _audit_op_ids()


def test_a_system_that_is_not_reachable_stops_at_step_two() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(
        type("_Down", (_WithTestRead,), {"fingerprint_result": _fingerprint(reachable=False)})
    )
    _seed_target()
    response = _post()
    assert _states(response.text) == ["ok", "failed", "not_run"]
    assert "could not reach the system" in response.text


def test_no_connector_for_the_product_stops_at_step_two(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(product="noprod", secret_ref=f"tenants/{_TENANT_A}/tc-1")
    monkeypatch.setattr(_VERSIONS, _versions())
    monkeypatch.setattr(_VAULT_ID, AsyncMock(return_value="vault-1.x"))
    response = _post()
    assert _states(response.text) == ["ok", "failed", "not_run"]
    assert "noprod" in response.text


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("connector_auth_failed", "refused the login"),
        ("connector_timeout", "did not answer in time"),
        ("awaiting_approval", "waits for a second person"),
        ("something_new", "error code something_new"),
    ],
)
def test_step_three_failure_says_why(
    monkeypatch: pytest.MonkeyPatch, code: str, expected: str
) -> None:
    _setup_ok()

    async def _fail(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "error",
            "result": None,
            "error": "raw text of the system " + _PASSWORD,
            "extras": {"error_code": code},
        }

    monkeypatch.setattr(_READ, _fail)
    response = _post()
    assert _states(response.text) == ["ok", "ok", "failed"]
    assert expected in response.text
    assert _PASSWORD not in response.text


def test_step_three_runs_the_declared_read_on_this_target(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_ok()
    seen: list[dict[str, Any]] = []

    async def _ok(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        seen.append(arguments)
        return {"status": "ok", "result": {"rows": 2}, "error": None, "extras": {}}

    monkeypatch.setattr(_READ, _ok)
    response = _post(data={"op_id": _LIST})
    assert _states(response.text) == ["ok", "ok", "ok"]
    # The connector names its test read: a posted op id changes nothing.
    assert seen == [
        {"connector_id": "tcprod-rest-3", "op_id": _PING, "target": "tc-1", "params": {}}
    ]


def test_a_connector_without_a_test_read_offers_safe_reads_with_no_input() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_WithoutTestRead)
    _seed_op(_PING)
    _seed_op(_LIST)
    _seed_op(
        "GET:/needs/{id}",
        schema={"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    )
    _seed_op("GET:/caution", safety_level="caution")
    _seed_op("GET:/approval", requires_approval=True)
    _seed_op("GET:/off", is_enabled=False)
    _seed_target()
    response = _post()
    body = response.text
    assert _states(body) == ["ok", "ok", "not_run"]
    assert f'value="{_PING}"' in body
    assert f'value="{_LIST}"' in body
    for hidden in ("GET:/needs", "GET:/caution", "GET:/approval", "GET:/off"):
        assert hidden not in body


def test_picking_a_listed_read_runs_it_and_an_unlisted_one_does_not() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_WithoutTestRead)
    _seed_op(_LIST)
    _seed_op("GET:/caution", safety_level="caution")
    _seed_target()
    picked = _post(data={"op_id": _LIST})
    assert _states(picked.text) == ["ok", "ok", "ok"]
    assert 'data-run-status="ok"' in picked.text
    assert _LIST in _audit_op_ids()
    refused = _post(data={"op_id": "GET:/caution"})
    assert _states(refused.text) == ["ok", "ok", "not_run"]
    assert "GET:/caution" not in _audit_op_ids()


def test_a_connector_with_no_read_to_test_with_says_so() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register(_WithoutTestRead)
    _seed_target()
    response = _post()
    assert _states(response.text) == ["ok", "ok", "not_run"]
    assert "no read to test with" in response.text
    assert "Steps 1 and 2 still count." in response.text
    assert _load_target().fingerprint is not None


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_below_admin_gets_403_and_nothing_runs(role: TenantRole) -> None:
    _setup_ok()
    response = _post(role=role)
    assert response.status_code == 403
    assert _load_target().fingerprint is None
    assert _PING not in _audit_op_ids()


def test_unknown_target_is_404() -> None:
    _setup_ok()
    assert _post(name="nope").status_code == 404


def test_only_an_admin_sees_the_button_on_the_target_page() -> None:
    _setup_ok()
    seen = {}
    for role, sub in ((TenantRole.TENANT_ADMIN, _OP_ADMIN), (TenantRole.OPERATOR, _OP_OPERATOR)):
        client, mock, _csrf = _client_with_role_and_csrf(
            tenant_id=_TENANT_A, operator_sub=sub, role=role
        )
        with mock:
            response = client.get("/ui/connectors/tc-1")
        assert response.status_code == 200, response.text
        seen[role] = "/ui/connectors/tc-1/test-connection" in response.text
    assert seen == {TenantRole.TENANT_ADMIN: True, TenantRole.OPERATOR: False}
