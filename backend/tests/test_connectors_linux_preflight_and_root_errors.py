# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for linux-ssh pre-approval secret_env & sudo credential checks (#5777, #6073).

Verifies:
* ``linux.script.run`` refuses unreadable ``secret_env`` paths (Vault policy
  ``sys/capabilities-self`` denial, out-of-scope / shared-platform path, and
  KV-v2 ``/data/`` API path) BEFORE creating an approval request, naming the
  exact ``secret_env`` key and reference — never the target's own ``secret_ref``.
* Approved runtime ``secret_env`` failures (forbidden, not found, missing field,
  and store read errors) surface MEHO's own error naming the ``secret_env`` key
  and path instead of being replaced with ``<vendor text withheld>``, while
  never echoing raw store error text or secret values.
* Governed root writes (``linux.script.run`` with ``use_sudo=True``,
  ``linux.file.write``, ``linux.service.control``) on a key-only target (no
  ``sudo_password`` or ``password``, or whitespace-only) are refused BEFORE
  approval and also surface MEHO's own clear refusal text on approved execution
  (never ``<vendor text withheld>``), leaking zero SSH key / secret material.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import hvac.exceptions
import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.connectors.linux import LinuxSshConnector
from meho_backplane.connectors.linux.ops_write import _NO_SUDO_CREDENTIAL_MESSAGE
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentPermission,
    ApprovalRequest,
    AuditLog,
    PermissionVerdict,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.dispatcher import set_default_reducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target

from ._vault_fakes import install_fake_client

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000005777")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-000000006073")
_CONNECTOR_ID = "linux-ssh-1.x"
_TARGET_NAME = "linux-key-only"
_TARGET_SECRET_REF = f"tenants/{_TENANT_A}/linux-key-only"
_CANARY_KEY = (
    "-----BEGIN "
    + "OPENSSH PRIVATE KEY-----\n"
    + "CANARY-KEY-MARKER-99123\n"
    + "-----END OPENSSH PRIVATE KEY-----"
)
_CANARY_STORE_SECRET = "canary-" + "store-text-" + "marker-77412"


def _operator(
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    kind: PrincipalKind = PrincipalKind.USER,
    role: TenantRole = TenantRole.OPERATOR,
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
def _env_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test.invalid/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test.invalid")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def seeded_linux_target() -> AsyncIterator[TargetORM]:
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await LinuxSshConnector.register_operations()

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            TargetORM(
                tenant_id=_TENANT_A,
                name=_TARGET_NAME,
                aliases=[],
                product="linux",
                host="203.0.113.58",
                port=22,
                fqdn=None,
                secret_ref=_TARGET_SECRET_REF,
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": "1.x"},
            )
        )
        await session.commit()
    async with sessionmaker() as session:
        with bound_target_view(WHOLE_TENANT):
            target = await resolve_target(session, _TENANT_A, _TARGET_NAME)
    yield target
    reset_dispatcher_caches()


async def _approval_count() -> int:
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(ApprovalRequest))).all()
        return len(rows)


# ---------------------------------------------------------------------------
# #5777 — Pre-approval secret_env readability check & runtime error clarity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [PrincipalKind.USER, PrincipalKind.AGENT],
    ids=["person", "agent"],
)
async def test_secret_env_denied_by_vault_policy_is_refused_before_approval(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    kind: PrincipalKind,
) -> None:
    """Vault capabilities-self denial refuses linux.script.run before any approval row exists."""
    # Seed a key-only target secret (doesn't matter for use_sudo=False) and deny
    # capabilities-self on the requested secret_env path.
    secret_env_path = f"tenants/{_TENANT_A}/restricted/esxi-root"
    fake = install_fake_client(
        monkeypatch,
        secret={"username": "ops", "private_key": _CANARY_KEY},
    )
    fake.sys.capabilities_by_path = {f"secret/data/{secret_env_path}": ["deny"]}
    op = _operator(kind=kind)
    if kind is PrincipalKind.AGENT:
        async with get_sessionmaker()() as session:
            if await session.get(Tenant, _TENANT_A) is None:
                session.add(Tenant(id=_TENANT_A, slug="t-linux-a", name="Tenant Linux A"))
            session.add(
                AgentPermission(
                    tenant_id=_TENANT_A,
                    principal_sub=op.sub,
                    op_pattern="linux.*",
                    verdict=PermissionVerdict.NEEDS_APPROVAL.value,
                    created_by_sub="admin",
                )
            )
            await session.commit()

    with capture_logs() as logs:
        res = await dispatch(
            operator=op,
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run",
            target=seeded_linux_target,
            params={
                "script": "true",
                "secret_env": {"ROOTPW": f"{secret_env_path}#password"},
            },
            _approved=False,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "denied", dumped
    assert dumped["extras"]["error_code"] == "refused_before_approval"
    assert "approval_request_id" not in dumped["extras"]
    assert await _approval_count() == 0
    assert "ROOTPW" in dumped["error"]
    assert f"{secret_env_path}#password" in dumped["error"]
    assert _TARGET_SECRET_REF not in dumped["error"]
    if kind is PrincipalKind.AGENT:
        assert "secret/data/" not in dumped["error"]
    assert _CANARY_KEY not in repr(dumped)
    assert not [e for e in logs if _CANARY_KEY in repr(e)]


@pytest.mark.asyncio
async def test_secret_env_readable_by_vault_policy_parks_without_reading_secret_value(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When capabilities-self grants read, linux.script.run parks and reads zero secret values."""
    secret_env_path = f"tenants/{_TENANT_A}/app/db"
    fake = install_fake_client(
        monkeypatch,
        secret={"password": _CANARY_STORE_SECRET},
    )
    fake.sys.capabilities_by_path = {f"secret/data/{secret_env_path}": ["read"]}

    res = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run",
        target=seeded_linux_target,
        params={
            "script": "true",
            "secret_env": {"DB_PASS": f"{secret_env_path}#password"},
        },
        _approved=False,
    )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "awaiting_approval", dumped
    assert await _approval_count() == 1
    assert fake.secrets.kv.v2.read_calls == []
    assert _CANARY_STORE_SECRET not in repr(dumped)


@pytest.mark.asyncio
async def test_secret_env_api_path_or_out_of_scope_refused_before_approval(
    seeded_linux_target: TargetORM,
) -> None:
    """KV-v2 /data/ API paths and cross-tenant paths are refused before approval."""
    # Cross-tenant secret_env path (Tenant B path requested by Tenant A operator)
    cross_tenant_ref = f"tenants/{_TENANT_B}/app/db#password"
    res_scope = await dispatch(
        operator=_operator(tenant_id=_TENANT_A),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run",
        target=seeded_linux_target,
        params={"script": "true", "secret_env": {"DB_PASS": cross_tenant_ref}},
        _approved=False,
    )
    assert res_scope.status == "denied"
    assert res_scope.extras["error_code"] == "refused_before_approval"
    assert "DB_PASS" in (res_scope.error or "")
    assert cross_tenant_ref in (res_scope.error or "")

    # API-path-shaped Vault path
    res_api = await dispatch(
        operator=_operator(tenant_id=_TENANT_A),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run",
        target=seeded_linux_target,
        params={"script": "true", "secret_env": {"DB_PASS": "secret/data/app/db#password"}},
        _approved=False,
    )
    assert res_api.status == "denied"
    assert res_api.extras["error_code"] == "refused_before_approval"
    assert "DB_PASS" in (res_api.error or "")
    assert "secret/data/app/db#password" in (res_api.error or "")
    assert await _approval_count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_snippet"),
    [
        (
            lambda p: TargetSecretForbiddenError(target_name=_TARGET_NAME, secret_ref=p),
            "Vault refused to read that path",
        ),
        (
            lambda p: TargetSecretNotFoundError(target_name=_TARGET_NAME, secret_ref=p),
            "Vault has no secret at that path",
        ),
        (
            lambda _p: VaultClientError(f"https://vault.internal.test {_CANARY_STORE_SECRET}"),
            "MEHO could not read the secret from the secret store",
        ),
    ],
    ids=["forbidden", "not_found", "vault_client_error"],
)
async def test_secret_env_runtime_failure_names_key_and_path_never_withheld(
    seeded_linux_target: TargetORM,
    exc_factory: Any,
    expected_snippet: str,
) -> None:
    """Approved runtime secret_env failure surfaces key + path and never leaks store text."""
    secret_env_path = f"tenants/{_TENANT_A}/app/db"

    async def _fake_resolve(_self: Any, target: Any, _operator: Any) -> dict[str, Any]:
        if getattr(target, "secret_ref", None) == secret_env_path:
            raise exc_factory(secret_env_path)
        return {"username": "ops", "password": "target-password"}

    with (
        patch.object(LinuxSshConnector, "_resolve_secret", _fake_resolve),
        capture_logs() as logs,
    ):
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run",
            target=seeded_linux_target,
            params={
                "script": "true",
                "secret_env": {"ROOTPW": f"{secret_env_path}#password"},
            },
            _approved=True,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "error", dumped
    assert dumped["extras"].get("message_source") == "meho", dumped
    exc_msg = str(dumped["extras"].get("exception_message") or "")
    assert "vendor text withheld" not in repr(dumped)
    assert "ROOTPW" in exc_msg
    assert f"{secret_env_path}#password" in exc_msg
    assert expected_snippet in exc_msg
    assert _TARGET_SECRET_REF not in exc_msg
    assert _CANARY_STORE_SECRET not in repr(dumped)
    async with get_sessionmaker()() as session:
        audit_rows = (await session.scalars(select(AuditLog))).all()
    assert audit_rows
    assert _CANARY_STORE_SECRET not in repr([row.payload for row in audit_rows])
    assert not [e for e in logs if _CANARY_STORE_SECRET in repr(e)]


# ---------------------------------------------------------------------------
# #6073 — Root ops on a key-only target: pre-approval refusal + runtime clarity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_id", "params"),
    [
        ("linux.script.run_as_root", {"script": "id"}),
        ("linux.file.write", {"path": "/etc/example.conf", "content": "ok=1\n"}),
        ("linux.service.control", {"unit": "nginx.service", "action": "reload"}),
    ],
    ids=["script-run-sudo", "file-write", "service-control"],
)
@pytest.mark.parametrize(
    "secret_payload",
    [
        {"username": "ops", "private_key": _CANARY_KEY},
        {"username": "ops", "private_key": _CANARY_KEY, "sudo_password": "   \n"},
    ],
    ids=["key-only", "whitespace-sudo-password"],
)
async def test_root_op_on_key_only_target_is_refused_before_approval(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    params: dict[str, Any],
    secret_payload: dict[str, str],
) -> None:
    """Root Linux ops refuse before approval when target secret has no sudo_password/password."""
    install_fake_client(monkeypatch, secret=secret_payload)

    with capture_logs() as logs:
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id=op_id,
            target=seeded_linux_target,
            params=params,
            _approved=False,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "denied", dumped
    assert dumped["extras"]["error_code"] == "refused_before_approval"
    assert _NO_SUDO_CREDENTIAL_MESSAGE in dumped["error"]
    assert "vendor text withheld" not in repr(dumped)
    assert await _approval_count() == 0
    assert _CANARY_KEY not in repr(dumped)
    assert not [e for e in logs if _CANARY_KEY in repr(e)]


@pytest.mark.asyncio
async def test_non_root_script_run_on_key_only_target_still_parks_for_approval(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """linux.script.run does not require sudo_password and still parks."""
    install_fake_client(
        monkeypatch,
        secret={"username": "ops", "private_key": _CANARY_KEY},
    )
    res = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run",
        target=seeded_linux_target,
        params={"script": "id"},
        _approved=False,
    )
    assert res.status == "awaiting_approval"
    assert await _approval_count() == 1


@pytest.mark.asyncio
async def test_approved_root_op_on_key_only_target_surfaces_meho_reason_never_withheld(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approved execution on a key-only target shows MEHO's own sudo error, never withheld text."""
    install_fake_client(
        monkeypatch,
        secret={"username": "ops", "private_key": _CANARY_KEY},
    )
    sudo_mock = AsyncMock()
    with (
        patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo_mock),
        capture_logs() as logs,
    ):
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run_as_root",
            target=seeded_linux_target,
            params={"script": "id"},
            _approved=True,
        )

    sudo_mock.assert_not_awaited()
    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "error", dumped
    assert dumped["extras"].get("message_source") == "meho", dumped
    exc_msg = str(dumped["extras"].get("exception_message") or "")
    assert _NO_SUDO_CREDENTIAL_MESSAGE in exc_msg
    assert "vendor text withheld" not in repr(dumped)
    assert _CANARY_KEY not in repr(dumped)
    assert not [e for e in logs if _CANARY_KEY in repr(e)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_exc", "expected_snippet"),
    [
        (
            hvac.exceptions.Forbidden(f"permission denied {_CANARY_STORE_SECRET}"),
            "Vault refused to read that path",
        ),
        (
            hvac.exceptions.InvalidPath(f"no secret {_CANARY_STORE_SECRET}"),
            "Vault has no secret at that path",
        ),
        (
            hvac.exceptions.VaultDown(f"vault down {_CANARY_STORE_SECRET}"),
            "MEHO could not read the secret from the secret store",
        ),
        (
            hvac.exceptions.InternalServerError(f"500 internal {_CANARY_STORE_SECRET}"),
            "MEHO could not read the secret from the secret store",
        ),
        (
            hvac.exceptions.RateLimitExceeded(f"429 rate limited {_CANARY_STORE_SECRET}"),
            "MEHO could not read the secret from the secret store",
        ),
    ],
    ids=["forbidden", "invalid_path", "vault_down", "internal_server_error", "rate_limit_exceeded"],
)
async def test_secret_env_runtime_hvac_read_errors_surface_meho_message_without_leak(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    read_exc: Exception,
    expected_snippet: str,
) -> None:
    """Real hvac KV-read errors through load_vault_secret_data wrap cleanly with zero log leaks."""
    secret_env_path = f"tenants/{_TENANT_A}/app/db"
    install_fake_client(monkeypatch, read_exc=read_exc)

    with capture_logs() as logs:
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run",
            target=seeded_linux_target,
            params={
                "script": "true",
                "secret_env": {"ROOTPW": f"{secret_env_path}#password"},
            },
            _approved=True,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "error", dumped
    assert dumped["extras"].get("message_source") == "meho", dumped
    exc_msg = str(dumped["extras"].get("exception_message") or "")
    assert "vendor text withheld" not in repr(dumped)
    assert "ROOTPW" in exc_msg
    assert f"{secret_env_path}#password" in exc_msg
    assert expected_snippet in exc_msg
    assert _CANARY_STORE_SECRET not in repr(dumped)
    async with get_sessionmaker()() as session:
        audit_rows = (await session.scalars(select(AuditLog))).all()
    assert audit_rows
    assert _CANARY_STORE_SECRET not in repr([row.payload for row in audit_rows])
    assert not [e for e in logs if _CANARY_STORE_SECRET in repr(e)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_exc",
    [
        hvac.exceptions.VaultDown("vault sealed during park"),
        hvac.exceptions.InternalServerError("vault 500 during park"),
        hvac.exceptions.RateLimitExceeded("vault 429 during park"),
    ],
    ids=["vault_down", "internal_server_error", "rate_limit_exceeded"],
)
async def test_sudo_precheck_fails_soft_on_hvac_outage_then_runtime_fails_closed(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    read_exc: Exception,
) -> None:
    """Transient hvac KV-read outage fails soft at park time; approved run still fails closed."""
    fake = install_fake_client(
        monkeypatch,
        secret={"username": "ops", "private_key": _CANARY_KEY},
        read_exc=read_exc,
    )

    from meho_backplane.operations._request_preview import preview_dispatch

    envelope = await preview_dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run_as_root",
        target=seeded_linux_target,
        params={"script": "id"},
    )
    assert envelope["status"] == "ok", envelope
    parked = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run_as_root",
        target=seeded_linux_target,
        params={"script": "id"},
        _approved=False,
        preview_hash=envelope["preview_hash"],
    )
    assert parked.status == "awaiting_approval", parked
    assert await _approval_count() == 1

    # Vault recovers before approved execution, returning the key-only secret.
    fake.secrets.kv.v2.read_exc = None
    sudo_mock = AsyncMock()
    with (
        patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo_mock),
        capture_logs() as logs,
    ):
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run_as_root",
            target=seeded_linux_target,
            params={"script": "id"},
            _approved=True,
        )

    sudo_mock.assert_not_awaited()
    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "error", dumped
    assert dumped["extras"].get("message_source") == "meho", dumped
    assert _NO_SUDO_CREDENTIAL_MESSAGE in str(dumped["extras"].get("exception_message") or "")
    assert "vendor text withheld" not in repr(dumped)
    assert _CANARY_KEY not in repr(dumped)
    assert not [e for e in logs if _CANARY_KEY in repr(e)]


@pytest.mark.asyncio
async def test_sudo_precheck_fails_soft_on_outage_and_continuing_outage_fails_closed(
    seeded_linux_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a park-time Vault outage persists into execution, the run fails closed with no SSH."""
    install_fake_client(
        monkeypatch,
        secret={"username": "ops", "private_key": _CANARY_KEY},
        read_exc=hvac.exceptions.VaultDown("vault still sealed"),
    )
    from meho_backplane.operations._request_preview import preview_dispatch

    envelope = await preview_dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run_as_root",
        target=seeded_linux_target,
        params={"script": "id"},
    )
    assert envelope["status"] == "ok", envelope
    parked = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id="linux.script.run_as_root",
        target=seeded_linux_target,
        params={"script": "id"},
        _approved=False,
        preview_hash=envelope["preview_hash"],
    )
    assert parked.status == "awaiting_approval", parked

    sudo_mock = AsyncMock()
    with patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo_mock):
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="linux.script.run_as_root",
            target=seeded_linux_target,
            params={"script": "id"},
            _approved=True,
        )

    sudo_mock.assert_not_awaited()
    assert res.status == "error"
    assert _CANARY_KEY not in repr(res.model_dump(mode="json"))
