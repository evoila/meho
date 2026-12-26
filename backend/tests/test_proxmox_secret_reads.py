# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``proxmox.api.get`` never reads a secret; ``proxmox.api.get_secret`` does, and says so.

``proxmox.api.get`` declares no credential read, so it refuses every path
whose answer can hold a secret: a read inside a guest, cloud-init data, a
console, and the stored logins of ACME plugins, webhooks, metric servers,
IPAM and DNS servers, auth realms and the subscription. It refuses them in
the params check (before the policy gate) and again in the handler.

``proxmox.api.get_secret`` reads only those paths. Its row declares the
credential read, so the rule table gives it ``dangerous``, every call waits
for a person, and no standing grant, agent grant or run approval covers it.
By default the caller gets the keys of its answer and no value; the audit
row keeps fingerprints. The approval card shows the path and the query with
Proxmox ticket keys, secret-named keys, value-shaped secrets, and tenant
redaction rules applied.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.checks.service import SensorRequiresSafeOperationError, _require_read
from meho_backplane.connectors.proxmox import ProxmoxConnector
from meho_backplane.connectors.proxmox.connector import _LEFT_OUT
from meho_backplane.connectors.proxmox.op_classes import (
    path_reads_guest_or_secret,
    path_waits_for_a_person,
)
from meho_backplane.connectors.proxmox.ops import (
    PROXMOX_READ_OPS,
    ProxmoxPathError,
    check_api_get_path,
    check_api_get_secret_path,
)
from meho_backplane.connectors.proxmox.session import ProxmoxCredentials
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    DispatchTrace,
    DispatchTraceSpan,
    EndpointDescriptor,
    PermissionVerdict,
    ServicePrincipalGrant,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES, declared_op_class
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
from meho_backplane.operations._preview import (
    _PARAM_REDACTED,
    PreviewContext,
    build_proposed_effect,
)
from meho_backplane.operations._secret_values import (
    SECRET_VALUE_PLACEHOLDER,
    hide_secret_values,
)
from meho_backplane.operations.attribute_rules import facts_of, lowest_level
from meho_backplane.operations.dispatcher import set_default_reducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.operations.run_approval_schemas import RunApprovalCreate, RunApprovalEntry
from meho_backplane.operations.run_approvals import (
    RunApprovalService,
    RunApprovalValidationError,
)
from meho_backplane.operations.service_grant_schemas import ServiceGrantCreate
from meho_backplane.operations.service_grants import (
    GrantValidationError,
    ServicePrincipalGrantService,
    cover_refusal_by_level,
    credential_grant_reason,
)
from meho_backplane.redaction import clear_overrides, parse_policy, register_policy
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target
from tests.test_credential_calls_always_wait import _register_all
from tests.test_guest_reads_and_pod_applies_wait import _LOGINS, _row, _verdict

_CONNECTOR_ID = "proxmox-api-8.x"
_TARGET_NAME = "pve-secret-reads"
_TENANT_A = uuid.UUID("00000000-0000-0000-0000-0000000007a1")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-0000000007b2")
#: Each tenant has its own Proxmox host under the same target name.
_HOSTS = {
    _TENANT_A: "pve-a-secret-reads.test.invalid",
    _TENANT_B: "pve-b-secret-reads.test.invalid",
}
_PVE_BASE_URL = f"https://{_HOSTS[_TENANT_A]}:8006"


def _base_url(tenant_id: uuid.UUID) -> str:
    return f"https://{_HOSTS[tenant_id]}:8006"


# Made-up values, built from parts so no scanner reads them as real credentials.
_MADE_UP_SECRET = "made-up" + "-acme-api-key-31"
_MADE_UP_VNC_TICKET = "PVEVNC:" + "6767ABCD::madeup-console-ticket-signature-99"
_MADE_UP_BEARER_SIG = "sig" + "1234567890"
_MADE_UP_BEARER = "Bearer " + ".".join(
    (
        "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "eyJ" + "zdWIiOiJ0ZXN0In0",
        _MADE_UP_BEARER_SIG,
    )
)
_MADE_UP_TENANT_UUID = "11111111-2222-3333-4444-555555555555"

#: Paths whose answer can hold a secret, as the Proxmox VE 8.4 API
#: reference describes them.
_SECRET_PATHS = [
    "nodes/pve1/qemu/100/agent/file-read",
    "nodes/pve1/qemu/100/agent/some-new-read",
    "nodes/pve1/qemu/100/cloudinit/dump",
    "nodes/pve1/qemu/100/vncwebsocket",
    "nodes/pve1/lxc/200/mtunnelwebsocket",
    "cluster/acme/plugins",
    "cluster/acme/plugins/dns-a",
    "cluster/notifications/endpoints/webhook/hook-a",
    "cluster/metrics/server/influx-a",
    "cluster/sdn/ipams/ipam-a",
    "cluster/sdn/dns/dns-a",
    "access/domains/ldap-a",
    "nodes/pve1/subscription",
    "nodes/pve1/vzdump/extractconfig",
    "NODES/pve1/QEMU/100/AGENT/FILE-READ",
    "nodes/pve1/qemu/100/agent/file-read/",
]

_PLAIN_PATHS = [
    "version",
    "nodes",
    "cluster/resources",
    "nodes/pve1/qemu/100/status/current",
    "nodes/pve1/qemu/100/agent/get-osinfo",
    "access/domains",
    "cluster/acme/account",
]

#: Paths where the node fetches a caller-chosen address (no secret returned;
#: refused by proxmox.api.get_secret and still wait on proxmox.api.get).
_CALLER_ADDRESS_PATHS = [
    "nodes/pve1/scan/nfs",
    "nodes/pve1/query-url-metadata",
    "cluster/acme/meta",
    "cluster/acme/tos",
]

#: The three paths whose GET changes something: both operations refuse them.
_STATE_CHANGING_PATHS = [
    "nodes/pve1/qemu/100/agent/exec-status",
    "nodes/pve1/storage/backup/file-restore/list",
    "nodes/pve1/storage/backup/file-restore/download",
]


def _op(op_id: str) -> Any:
    return next(op for op in PROXMOX_READ_OPS if op.op_id == op_id)


def _operator(tenant_id: uuid.UUID, kind: PrincipalKind = PrincipalKind.USER) -> Operator:
    return Operator(
        sub=f"proxmox-secret-reads-{kind.value}-{tenant_id.hex[-3:]}",
        name="Proxmox Secret Reads Operator",
        email=None,
        raw_jwt="<proxmox-secret-reads-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


def _token_loader(_target: Any, _operator: Operator) -> Any:
    async def _load() -> ProxmoxCredentials:
        return ProxmoxCredentials(
            mode="token",
            token_id="root@pam!mehotest",
            token_secret="00000000-0000-0000-0000-000000000000",
        )

    return _load()


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_overrides()
    yield
    clear_overrides()
    reset_dispatcher_caches()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Declared facts
# ---------------------------------------------------------------------------


def test_api_get_declares_no_credential_and_is_safe_by_the_rule_table() -> None:
    op = _op("proxmox.api.get")
    assert op.credential == "none"
    assert declared_op_class("proxmox.api.get") not in CREDENTIAL_OP_CLASSES
    assert (op.safety_level, op.requires_approval) == ("safe", False)


def test_get_secret_declares_a_credential_read() -> None:
    op = _op("proxmox.api.get_secret")
    assert (op.effect, op.credential) == ("read", "read")
    assert declared_op_class("proxmox.api.get_secret") == "credential_read"
    assert (op.safety_level, op.requires_approval) == ("dangerous", True)
    # Only GET: the schema takes no method.
    assert "method" not in op.parameter_schema["properties"]


@pytest.mark.asyncio
async def test_stored_rows_give_the_levels_of_the_rule_table() -> None:
    rows = await _register_all()
    plain = lowest_level(facts_of(_row(rows, "proxmox.api.get")))
    secret = lowest_level(facts_of(_row(rows, "proxmox.api.get_secret")))
    assert (plain.level, plain.rule) == ("safe", "read")
    assert (secret.level, secret.rule) == ("dangerous", "credential")
    assert _row(rows, "proxmox.api.get_secret").credential == "read"
    assert _row(rows, "proxmox.api.get").credential == "none"


# ---------------------------------------------------------------------------
# Params checks: which operation reads which path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", _SECRET_PATHS)
def test_api_get_refuses_a_path_that_can_hold_a_secret(path: str) -> None:
    problem = check_api_get_path({"path": path})
    assert problem is not None
    assert problem["path"] == "path"
    assert "proxmox.api.get_secret" in problem["remediation"]
    assert check_api_get_secret_path({"path": path}) is None


@pytest.mark.parametrize("path", _PLAIN_PATHS)
def test_get_secret_refuses_a_plain_path(path: str) -> None:
    assert check_api_get_path({"path": path}) is None
    problem = check_api_get_secret_path({"path": path})
    assert problem is not None
    assert "proxmox.api.get" in problem["remediation"]


@pytest.mark.parametrize("path", _CALLER_ADDRESS_PATHS)
def test_caller_address_paths_stay_on_api_get_and_still_wait(path: str) -> None:
    assert check_api_get_path({"path": path}) is None
    assert path_waits_for_a_person({"path": path}) is True
    problem = check_api_get_secret_path({"path": path})
    assert problem is not None
    assert "proxmox.api.get" in problem["remediation"]


@pytest.mark.parametrize("path", _STATE_CHANGING_PATHS)
def test_both_refuse_a_path_whose_get_changes_something(path: str) -> None:
    for check in (check_api_get_path, check_api_get_secret_path):
        problem = check({"path": path})
        assert problem is not None
        assert "changes nothing" in problem["expected"]


@pytest.mark.parametrize("path", ["cluster//resources", "cluster//acme/plugins", "nodes//pve1"])
def test_both_refuse_an_empty_double_slash_segment_before_policy(path: str) -> None:
    for check in (check_api_get_path, check_api_get_secret_path):
        problem = check({"path": path})
        assert problem is not None
        assert problem["path"] == "path"
        assert "//" in problem["expected"]


@pytest.mark.parametrize(
    "path",
    [
        "./version",
        "nodes/./status",
        "nodes/pve1/qemu/100/./agent/file-read",
        ".",
    ],
)
def test_both_refuse_a_single_dot_segment_before_policy(path: str) -> None:
    for check in (check_api_get_path, check_api_get_secret_path):
        problem = check({"path": path})
        assert problem is not None
        assert problem["path"] == "path"
        assert "'.'" in problem["expected"]


@pytest.mark.parametrize("path", [None, 42, ["nodes"], {"p": 1}])
def test_a_path_of_the_wrong_type_is_left_to_the_schema(path: Any) -> None:
    # The schema check refuses it first; the params checks do not crash on it.
    assert check_api_get_path({"path": path}) is None
    assert check_api_get_secret_path({"path": path}) is None
    assert check_api_get_path({}) is None
    assert check_api_get_secret_path({}) is None


def test_no_path_is_read_by_both_or_by_neither() -> None:
    for path in [*_SECRET_PATHS, *_PLAIN_PATHS, *_CALLER_ADDRESS_PATHS]:
        plain_ok = check_api_get_path({"path": path}) is None
        secret_ok = check_api_get_secret_path({"path": path}) is None
        assert plain_ok != secret_ok, path
        assert secret_ok is path_reads_guest_or_secret({"path": path})


# ---------------------------------------------------------------------------
# Handlers check the path again
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["cluster/acme/plugins", "nodes/pve1/qemu/100/agent/file-read"])
async def test_api_get_handler_refuses_a_secret_path_before_any_request(path: str) -> None:
    connector = ProxmoxConnector(credentials_loader=_token_loader)
    try:
        with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
            route = mock.route().respond(200, json={"data": {}})
            with pytest.raises(ProxmoxPathError, match=r"proxmox\.api\.get_secret"):
                await connector.api_get(_operator(_TENANT_A), cast(Any, None), {"path": path})
        assert route.call_count == 0
    finally:
        await connector.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "cluster/resources",
        "nodes/pve1/scan/nfs",
        "nodes/pve1/qemu/100/agent/exec-status",
        "a/../b",
        "",
    ],
)
async def test_get_secret_handler_refuses_other_paths_before_any_request(path: str) -> None:
    connector = ProxmoxConnector(credentials_loader=_token_loader)
    try:
        with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
            route = mock.route().respond(200, json={"data": {}})
            with pytest.raises(ProxmoxPathError):
                await connector.api_get_secret(
                    _operator(_TENANT_A), cast(Any, None), {"path": path}
                )
        assert route.call_count == 0
    finally:
        await connector.aclose()


# ---------------------------------------------------------------------------
# Dispatch: recorded answers, two tenants
# ---------------------------------------------------------------------------


async def _seed_target(tenant_id: uuid.UUID) -> None:
    async with get_sessionmaker()() as session:
        session.add(
            TargetORM(
                tenant_id=tenant_id,
                name=_TARGET_NAME,
                aliases=[],
                product="proxmox",
                host=_HOSTS[tenant_id],
                port=8006,
                fqdn=None,
                secret_ref="site/proxmox/token",
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": "8.x"},
                preferred_impl_id="proxmox-api",
                notes="seeded by test_proxmox_secret_reads",
            )
        )
        await session.commit()


@pytest.fixture
async def two_tenants() -> AsyncIterator[ProxmoxConnector]:
    set_default_reducer(PassThroughReducer())
    await ProxmoxConnector.register_operations()
    await _seed_target(_TENANT_A)
    await _seed_target(_TENANT_B)
    connector = ProxmoxConnector(credentials_loader=_token_loader)
    _CONNECTOR_INSTANCE_CACHE[ProxmoxConnector] = connector
    yield connector
    await connector.aclose()


async def _target(tenant_id: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session:
        with bound_target_view(WHOLE_TENANT):
            return await resolve_target(session, tenant_id, _TARGET_NAME)


async def _dispatch(
    tenant_id: uuid.UUID,
    op_id: str,
    params: dict[str, Any],
    *,
    approved: bool,
    operator: Operator | None = None,
) -> dict[str, Any]:
    target = await _target(tenant_id)
    result = await dispatch(
        operator=operator or _operator(tenant_id),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=target,
        params=params,
        _approved=approved,
    )
    dumped: dict[str, Any] = result.model_dump(mode="json")
    return dumped


#: The answer shape of ``GET /cluster/acme/plugins`` (Proxmox VE 8.4): the
#: ``data`` field of a DNS plugin holds its API login.
_ACME_PLUGINS_ANSWER = {
    "data": [
        {
            "plugin": "dns-a",
            "type": "dns",
            "api": "cf",
            "data": f"CF_Token={_MADE_UP_SECRET}",
            "digest": "0123456789abcdef",
        }
    ]
}

#: The answer shape of ``GET .../agent/file-read`` (Proxmox VE 8.4): the
#: file text under ``content``, with no secret-shaped name.
_FILE_READ_ANSWER = {"data": {"content": f"db_login={_MADE_UP_SECRET}\n", "truncated": False}}


async def _audit_text(tenant_id: uuid.UUID) -> str:
    """Every column of every audit row of *tenant_id*, as one text."""
    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.tenant_id == tenant_id)))
            .scalars()
            .all()
        )
    assert rows, "no audit row was written"
    return json.dumps(
        [{c.name: getattr(row, c.name) for c in AuditLog.__table__.columns} for row in rows],
        default=str,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_id", [_TENANT_A, _TENANT_B], ids=["tenant-a", "tenant-b"])
async def test_api_get_refuses_a_secret_path_at_dispatch_and_sends_nothing(
    two_tenants: ProxmoxConnector, tenant_id: uuid.UUID
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json=_ACME_PLUGINS_ANSWER)
        result = await _dispatch(
            tenant_id, "proxmox.api.get", {"path": "cluster/acme/plugins"}, approved=True
        )
    assert result["status"] != "ok", result
    assert result["extras"]["error_code"] == "invalid_params", result
    assert route.call_count == 0
    assert _MADE_UP_SECRET not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_id", [_TENANT_A, _TENANT_B], ids=["tenant-a", "tenant-b"])
async def test_get_secret_waits_for_a_person_and_sends_nothing(
    two_tenants: ProxmoxConnector, tenant_id: uuid.UUID
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json=_ACME_PLUGINS_ANSWER)
        result = await _dispatch(
            tenant_id, "proxmox.api.get_secret", {"path": "cluster/acme/plugins"}, approved=False
        )
    assert result["status"] == "awaiting_approval", result
    assert route.call_count == 0
    assert _MADE_UP_SECRET not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tenant_id", "other"), [(_TENANT_A, _TENANT_B), (_TENANT_B, _TENANT_A)], ids=["a", "b"]
)
async def test_approved_get_secret_reads_its_own_tenants_host_and_hides_every_value(
    two_tenants: ProxmoxConnector, tenant_id: uuid.UUID, other: uuid.UUID
) -> None:
    path = "/api2/json/cluster/acme/plugins"
    with respx.mock(assert_all_called=False) as mock:
        own = mock.get(f"{_base_url(tenant_id)}{path}").respond(200, json=_ACME_PLUGINS_ANSWER)
        foreign = mock.get(f"{_base_url(other)}{path}").respond(200, json=_ACME_PLUGINS_ANSWER)
        result = await _dispatch(
            tenant_id, "proxmox.api.get_secret", {"path": "cluster/acme/plugins"}, approved=True
        )
    assert result["status"] == "ok", result
    assert (own.call_count, foreign.call_count) == (1, 0)
    assert own.calls.last.request.method == "GET"
    # The keys stay, so the caller sees the shape; no value is shown.
    (plugin,) = result["result"]["data"]
    assert set(plugin) == {"plugin", "type", "api", "data", "digest"}
    assert set(plugin.values()) == {SECRET_VALUE_PLACEHOLDER}
    assert _MADE_UP_SECRET not in json.dumps(result)
    assert _MADE_UP_SECRET not in await _audit_text(tenant_id)


@pytest.mark.asyncio
async def test_a_file_read_inside_a_guest_is_hidden_from_the_caller_and_the_audit_row(
    two_tenants: ProxmoxConnector,
) -> None:
    path = "nodes/pve1/qemu/100/agent/file-read"
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get(f"/api2/json/{path}").respond(200, json=_FILE_READ_ANSWER)
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {"path": path, "query": {"file": "/etc/app.conf"}},
            approved=True,
        )
    assert result["status"] == "ok", result
    assert result["result"]["data"]["content"] == SECRET_VALUE_PLACEHOLDER
    assert _MADE_UP_SECRET not in json.dumps(result)
    audit = await _audit_text(_TENANT_A)
    assert _MADE_UP_SECRET not in audit
    assert "FINGERPRINT" in audit


@pytest.mark.asyncio
async def test_get_secret_follows_no_redirect(two_tenants: ProxmoxConnector) -> None:
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        first = mock.get("/api2/json/cluster/acme/plugins").respond(
            302, headers={"Location": "/api2/json/cluster/acme/plugins/other"}
        )
        other = mock.get("/api2/json/cluster/acme/plugins/other").respond(
            200, json=_ACME_PLUGINS_ANSWER
        )
        result = await _dispatch(
            _TENANT_A, "proxmox.api.get_secret", {"path": "cluster/acme/plugins"}, approved=True
        )
    assert first.call_count == 1
    assert other.call_count == 0
    assert result["status"] == "error", result
    assert result["extras"]["error_code"] == "connector_error", result
    assert _MADE_UP_SECRET not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_id", "path"),
    [
        ("proxmox.api.get", "cluster//resources"),
        ("proxmox.api.get_secret", "cluster//acme/plugins"),
        ("proxmox.api.get", "./version"),
        ("proxmox.api.get_secret", "./version"),
        ("proxmox.api.get", "nodes/./status"),
        ("proxmox.api.get_secret", "nodes/./status"),
        ("proxmox.api.get_secret", "nodes/pve1/qemu/100/./agent/file-read"),
    ],
)
async def test_bad_segment_path_is_refused_before_waiting_for_approval(
    two_tenants: ProxmoxConnector, op_id: str, path: str
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json={"data": []})
        result = await _dispatch(_TENANT_A, op_id, {"path": path}, approved=False)
    assert result["status"] != "awaiting_approval", result
    assert result["extras"]["error_code"] == "invalid_params", result
    assert route.call_count == 0


@pytest.mark.asyncio
async def test_api_get_masks_secret_fields_in_qemu_config_and_trace(
    two_tenants: ProxmoxConnector,
) -> None:
    """proxmox.api.get keeps safe VM config fields and leaves out args/cipassword."""
    reset_flight_recorder_config_cache_for_testing()
    async with get_sessionmaker()() as session:
        session.add(
            Tenant(
                id=_TENANT_A,
                slug=f"pve-cfg-{_TENANT_A.hex[:8]}",
                name="Proxmox config mask",
                flight_recorder_enabled=True,
            )
        )
        await session.commit()

    config_answer = {
        "data": {
            "cores": 4,
            "memory": 4096,
            "scsi0": "local-lvm:vm-100-disk-0,size=32G",
            "args": f"-object secret,id=s0,data={_MADE_UP_SECRET}",
            "cipassword": _MADE_UP_SECRET,
        }
    }
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get("/api2/json/nodes/pve1/qemu/100/config").respond(200, json=config_answer)
        result = await _dispatch(
            _TENANT_A, "proxmox.api.get", {"path": "nodes/pve1/qemu/100/config"}, approved=False
        )
    reset_flight_recorder_config_cache_for_testing()

    assert result["status"] == "ok", result
    data = result["result"]["data"]
    assert data["cores"] == 4
    assert data["memory"] == 4096
    assert data["scsi0"] == "local-lvm:vm-100-disk-0,size=32G"
    assert data["args"] == _LEFT_OUT
    assert data["cipassword"] == "[REDACTED:param_name]"
    assert _MADE_UP_SECRET not in json.dumps(result)
    assert _MADE_UP_SECRET not in await _audit_text(_TENANT_A)

    async with get_sessionmaker()() as session:
        headers = (
            (
                await session.execute(
                    select(DispatchTrace).where(DispatchTrace.tenant_id == _TENANT_A)
                )
            )
            .scalars()
            .all()
        )
        spans = (
            (
                await session.execute(
                    select(DispatchTraceSpan).where(
                        DispatchTraceSpan.trace_id.in_([h.id for h in headers])
                    )
                )
            )
            .scalars()
            .all()
        )
    assert spans
    assert _MADE_UP_SECRET not in json.dumps([s.attributes for s in spans], default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload", "check"),
    [
        (
            "nodes/pve1/qemu/100/pending",
            {
                "data": [
                    {"key": "cores", "value": 4},
                    {
                        "key": "args",
                        "value": f"-object secret,data={_MADE_UP_SECRET}",
                        "pending": f"-object secret,data={_MADE_UP_SECRET}",
                    },
                ]
            },
            "pending",
        ),
        (
            "nodes/pve1/qemu/100/snapshot/snap1/config",
            {"data": {"cores": 2, "args": f"-object secret,data={_MADE_UP_SECRET}"}},
            "dict",
        ),
        (
            "nodes/pve1/lxc/200/config",
            {"data": {"cores": 2, "lxc": [["lxc.environment", f"API_KEY={_MADE_UP_SECRET}"]]}},
            "lxc",
        ),
    ],
    ids=["qemu-pending", "qemu-snapshot-config", "lxc-config"],
)
async def test_api_get_masks_secret_fields_in_other_guest_config_paths(
    two_tenants: ProxmoxConnector, path: str, payload: dict[str, Any], check: str
) -> None:
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get(f"/api2/json/{path}").respond(200, json=payload)
        result = await _dispatch(_TENANT_A, "proxmox.api.get", {"path": path}, approved=False)
    assert result["status"] == "ok", result
    assert _MADE_UP_SECRET not in json.dumps(result)
    assert _MADE_UP_SECRET not in await _audit_text(_TENANT_A)
    if check == "pending":
        args_row = next(r for r in result["result"]["data"] if r["key"] == "args")
        assert args_row["value"] == _LEFT_OUT
        assert args_row["pending"] == _LEFT_OUT
    elif check == "lxc":
        assert result["result"]["data"]["lxc"] == _LEFT_OUT
    else:
        assert result["result"]["data"]["args"] == _LEFT_OUT


@pytest.mark.asyncio
async def test_parking_ticket_query_uses_encrypted_handoff_and_never_stores_plaintext_params(
    two_tenants: ProxmoxConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ApprovalRequest.params never stores ticket/vncticket in plain text."""
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()

    path = "nodes/pve1/qemu/100/vncwebsocket"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json={"data": {"port": "5900"}})
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {"path": path, "query": {"port": 5900, "vncticket": _MADE_UP_VNC_TICKET}},
            approved=False,
        )
    assert result["status"] == "awaiting_approval", result
    assert route.call_count == 0
    assert _MADE_UP_VNC_TICKET not in json.dumps(result)

    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(ApprovalRequest).where(ApprovalRequest.tenant_id == _TENANT_A)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    req = rows[0]
    assert req.params is None
    assert req.proposed_effect is not None
    assert req.proposed_effect["preview"]["query"]["vncticket"] == _PARAM_REDACTED
    req_dump = json.dumps(
        {c.name: getattr(req, c.name) for c in ApprovalRequest.__table__.columns}, default=str
    )
    assert _MADE_UP_VNC_TICKET not in req_dump
    assert _MADE_UP_VNC_TICKET not in await _audit_text(_TENANT_A)


@pytest.mark.asyncio
async def test_parking_ticket_query_without_handoff_key_fails_closed(
    two_tenants: ProxmoxConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without APPROVAL_HANDOFF_ENCRYPTION_KEY, MEHO refuses to store a ticket query."""
    monkeypatch.delenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", raising=False)
    get_settings.cache_clear()

    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json={"data": {"port": "5900"}})
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {
                "path": "nodes/pve1/lxc/200/mtunnelwebsocket",
                "query": {"port": 5900, "ticket": _MADE_UP_VNC_TICKET},
            },
            approved=False,
        )
    assert result["status"] != "awaiting_approval", result
    assert result["status"] != "ok", result
    assert route.call_count == 0
    assert _MADE_UP_VNC_TICKET not in json.dumps(result)
    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(ApprovalRequest).where(ApprovalRequest.tenant_id == _TENANT_A)
                )
            )
            .scalars()
            .all()
        )
    assert rows == []


@pytest.mark.asyncio
async def test_upstream_error_on_ticket_query_scrubs_ticket_from_result_and_audit(
    two_tenants: ProxmoxConnector,
) -> None:
    """500/501 errors echoing the request URL scrub vncticket via url_secret."""
    path = "nodes/pve1/qemu/100/vncwebsocket"
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get(f"/api2/json/{path}").respond(501, text="not implemented")
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {"path": path, "query": {"port": 5900, "vncticket": _MADE_UP_VNC_TICKET}},
            approved=True,
        )
    assert result["status"] == "error", result
    assert _MADE_UP_VNC_TICKET not in json.dumps(result)
    assert _MADE_UP_VNC_TICKET not in await _audit_text(_TENANT_A)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"data": None}),
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": {"truncated": False}}),
        httpx.Response(200, json={"data": {"content": 123}}),
    ],
    ids=["data-null", "data-empty-object", "missing-content", "non-string-content"],
)
async def test_agent_file_read_fails_closed_on_missing_content(
    two_tenants: ProxmoxConnector, answer: httpx.Response
) -> None:
    path = "nodes/pve1/qemu/100/agent/file-read"
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get(f"/api2/json/{path}").mock(return_value=answer)
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {"path": path, "query": {"file": "/etc/app.conf"}},
            approved=True,
        )
    assert result["status"] != "ok", result
    assert result["result"] is None, result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, json={"errors": {"path": f"no access, token {_MADE_UP_SECRET}"}}),
        httpx.Response(500, text=f"internal error near {_MADE_UP_SECRET}"),
        httpx.Response(200, text=""),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[_MADE_UP_SECRET]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"data": None}),
        httpx.Response(200, json={"error": _MADE_UP_SECRET}),
        httpx.Response(200, text=f'{{"data": "{_MADE_UP_SECRET}'),
        httpx.Response(200, text="not json at all"),
    ],
    ids=[
        "403",
        "500",
        "empty-body",
        "bare-empty-list",
        "bare-secret-list",
        "empty-object-no-data",
        "data-null",
        "object-no-data-secret",
        "cut-json",
        "not-json",
    ],
)
async def test_get_secret_fails_closed_on_an_upstream_error_and_shows_no_secret(
    two_tenants: ProxmoxConnector, answer: httpx.Response
) -> None:
    with respx.mock(base_url=_PVE_BASE_URL, assert_all_called=False) as mock:
        mock.get("/api2/json/cluster/acme/plugins").mock(return_value=answer)
        result = await _dispatch(
            _TENANT_A, "proxmox.api.get_secret", {"path": "cluster/acme/plugins"}, approved=True
        )
    assert result["status"] != "ok", result
    assert result["result"] is None, result
    assert _MADE_UP_SECRET not in json.dumps(result)
    assert _MADE_UP_SECRET not in await _audit_text(_TENANT_A)


@pytest.mark.asyncio
async def test_plain_path_still_runs_at_once_on_api_get(two_tenants: ProxmoxConnector) -> None:
    with respx.mock(base_url=_base_url(_TENANT_B), assert_all_called=False) as mock:
        mock.get("/api2/json/cluster/resources").respond(
            200, json={"data": [{"type": "node", "node": "pve1", "status": "online"}]}
        )
        result = await _dispatch(
            _TENANT_B, "proxmox.api.get", {"path": "cluster/resources"}, approved=False
        )
    assert result["status"] == "ok", result
    assert result["result"]["data"][0]["node"] == "pve1"


@pytest.mark.asyncio
async def test_get_secret_refuses_a_plain_path_at_dispatch(two_tenants: ProxmoxConnector) -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json={"data": []})
        result = await _dispatch(
            _TENANT_A, "proxmox.api.get_secret", {"path": "cluster/resources"}, approved=True
        )
    assert result["extras"]["error_code"] == "invalid_params", result
    assert route.call_count == 0


# ---------------------------------------------------------------------------
# The default view of an answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (
            {"data": {"content": "x", "size": 3, "ok": True}},
            {"data": {"content": "*", "size": "*", "ok": "*"}},
        ),
        ({"data": [1, "a", None]}, {"data": ["*", "*", "*"]}),
        ({"data": []}, {"data": []}),
        ({"data": {}}, {"data": {}}),
        ("plain text", "*"),
        (None, "*"),
    ],
    ids=["mapping", "list", "empty-list", "empty-mapping", "text", "null"],
)
def test_default_view_keeps_keys_and_list_sizes_and_hides_every_value(
    answer: Any, shown: Any
) -> None:
    expected = json.loads(json.dumps(shown).replace('"*"', json.dumps(SECRET_VALUE_PLACEHOLDER)))
    assert hide_secret_values("proxmox.api.get_secret", answer, raw=answer) == expected


def test_default_view_of_api_get_still_shows_plain_values() -> None:
    answer = {"data": [{"node": "pve1", "status": "online"}]}
    assert hide_secret_values("proxmox.api.get", answer, raw=answer) == answer


# ---------------------------------------------------------------------------
# The approval card
# ---------------------------------------------------------------------------


async def _card(
    params: dict[str, Any], *, tenant_id: uuid.UUID = _TENANT_A
) -> dict[str, Any] | None:
    rows = await _register_all()
    ctx = PreviewContext(
        descriptor=_row(rows, "proxmox.api.get_secret"),
        connector_instance=None,
        operator=_operator(tenant_id),
        target=None,
        params=params,
        connector_id=_CONNECTOR_ID,
    )
    return await build_proposed_effect(ctx)


@pytest.mark.asyncio
async def test_card_shows_the_path_and_the_query_with_secrets_hidden() -> None:
    effect = await _card(
        {
            "path": "nodes/pve1/qemu/100/agent/file-read",
            "query": {"file": "/etc/app.conf", "password": _MADE_UP_SECRET},
        }
    )
    assert effect is not None
    assert effect["op_class"] == "credential_read"
    card = effect["preview"]
    assert card["method"] == "GET"
    assert card["path"] == "nodes/pve1/qemu/100/agent/file-read"
    assert card["query"]["file"] == "/etc/app.conf"
    assert card["query"]["password"] == _PARAM_REDACTED
    assert _MADE_UP_SECRET not in json.dumps(effect)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("nodes/pve1/qemu/100/vncwebsocket", "vncticket"),
        ("nodes/pve1/qemu/100/vncwebsocket", "VNCTicket"),
        ("nodes/pve1/lxc/200/mtunnelwebsocket", "ticket"),
        ("nodes/pve1/lxc/200/mtunnelwebsocket", "Ticket"),
    ],
)
async def test_card_hides_proxmox_ticket_and_vncticket_query_params(path: str, key: str) -> None:
    effect = await _card(
        {
            "path": path,
            "query": {"port": 5900, key: _MADE_UP_VNC_TICKET},
        }
    )
    assert effect is not None
    card = effect["preview"]
    assert card["method"] == "GET"
    assert card["path"] == path
    assert card["query"]["port"] == 5900
    assert card["query"][key] == _PARAM_REDACTED
    assert _MADE_UP_VNC_TICKET not in json.dumps(effect)


@pytest.mark.asyncio
async def test_card_redacts_value_shaped_secrets_and_tenant_rules() -> None:
    tenant_policy = parse_policy(
        """
id: proxmox-card-tenant-a
version: 1
rules:
  - name: redact-uuid
    pattern: uuid
    action: redact
    reason: "tenant override for preview card test"
  - name: redact-bearer
    pattern: bearer_token
    action: redact
    reason: "keep bearer redaction active"
""".strip()
    )
    register_policy(tenant_policy, tenant=str(_TENANT_A))

    effect_a = await _card(
        {
            "path": "nodes/pve1/qemu/100/agent/file-read",
            "query": {
                "file": "/etc/app.conf",
                "note": _MADE_UP_BEARER,
                "label": _MADE_UP_TENANT_UUID,
            },
        },
        tenant_id=_TENANT_A,
    )
    assert effect_a is not None
    dumped_a = json.dumps(effect_a)
    assert _MADE_UP_BEARER not in dumped_a
    assert "sig1234567890" not in dumped_a
    assert _MADE_UP_TENANT_UUID not in dumped_a
    assert effect_a["preview"]["query"]["file"] == "/etc/app.conf"

    # Second tenant does not inherit Tenant A's custom UUID rule, while
    # default value-shape redaction (Bearer/JWT) still runs for Tenant B.
    effect_b = await _card(
        {
            "path": "nodes/pve1/qemu/100/agent/file-read",
            "query": {
                "note": _MADE_UP_BEARER,
                "label": _MADE_UP_TENANT_UUID,
            },
        },
        tenant_id=_TENANT_B,
    )
    assert effect_b is not None
    dumped_b = json.dumps(effect_b)
    assert "sig1234567890" not in dumped_b
    assert _MADE_UP_TENANT_UUID in dumped_b


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [None, "file=/etc/app.conf", ["a"]])
async def test_card_without_a_query_object_shows_no_query(query: Any) -> None:
    effect = await _card({"path": "cluster/acme/plugins", "query": query})
    assert effect is not None
    assert effect["preview"] == {"method": "GET", "path": "cluster/acme/plugins", "query": None}


@pytest.mark.asyncio
async def test_card_with_a_path_of_the_wrong_type_falls_back_to_the_bare_card() -> None:
    assert await _card({"path": 42}) is None


# ---------------------------------------------------------------------------
# Policy: no grant covers it; a sensor never runs it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_secret_waits_for_every_login() -> None:
    rows = await _register_all()
    row: EndpointDescriptor = _row(rows, "proxmox.api.get_secret")
    for operator in _LOGINS:
        verdict, reason = await _verdict(operator, row, {"path": "cluster/acme/plugins"})
        assert verdict is PermissionVerdict.NEEDS_APPROVAL, (operator.principal_kind, reason)


def test_no_grant_and_no_run_approval_can_name_get_secret() -> None:
    reason = credential_grant_reason("proxmox.api.get_secret")
    assert reason is not None
    assert "a person approves each call" in reason
    assert credential_grant_reason("proxmox.api.get") is None


@pytest.mark.asyncio
async def test_the_level_check_refuses_every_cover_of_get_secret() -> None:
    rows = await _register_all()
    refusal = await cover_refusal_by_level(
        _TENANT_A, "proxmox.api.get_secret", _row(rows, "proxmox.api.get_secret")
    )
    assert refusal is not None
    assert "a person approves each call" in refusal
    # proxmox.api.get stays coverable.
    assert (
        await cover_refusal_by_level(_TENANT_A, "proxmox.api.get", _row(rows, "proxmox.api.get"))
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_id", [_TENANT_A, _TENANT_B], ids=["tenant-a", "tenant-b"])
async def test_grant_create_refuses_get_secret(tenant_id: uuid.UUID) -> None:
    await _register_all()
    with pytest.raises(GrantValidationError, match="a person approves each call"):
        await ServicePrincipalGrantService().create(
            tenant_id,
            "proxmox-person",
            ServiceGrantCreate(
                principal_sub="svc-proxmox",
                op_id="proxmox.api.get_secret",
                connector_id=_CONNECTOR_ID,
                reason="read the ACME plugins",
            ),
        )


@pytest.mark.asyncio
async def test_run_approval_request_refuses_get_secret() -> None:
    await _register_all()
    with pytest.raises(RunApprovalValidationError, match="a person approves each call"):
        await RunApprovalService().request(
            _operator(_TENANT_A, PrincipalKind.SERVICE),
            RunApprovalCreate(
                work_ref="run-proxmox-0001",
                entries=[
                    RunApprovalEntry(connector_id=_CONNECTOR_ID, op_id="proxmox.api.get_secret")
                ],
                reason="read the ACME plugins",
            ),
        )


@pytest.mark.asyncio
async def test_a_stored_grant_row_does_not_clear_a_get_secret_call(
    two_tenants: ProxmoxConnector,
) -> None:
    # Written straight to the table, past the create check, as a row stored
    # before the mark would be.
    service = _operator(_TENANT_A, PrincipalKind.SERVICE)
    target = await _target(_TENANT_A)
    async with get_sessionmaker()() as session:
        session.add(
            ServicePrincipalGrant(
                id=uuid.uuid4(),
                tenant_id=_TENANT_A,
                principal_sub=service.sub,
                op_id="proxmox.api.get_secret",
                connector_id=_CONNECTOR_ID,
                target_id=target.id,
                reason="read the ACME plugins",
                created_by_sub="proxmox-person",
                creator_role="Admin",
            )
        )
        await session.commit()
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json=_ACME_PLUGINS_ANSWER)
        result = await _dispatch(
            _TENANT_A,
            "proxmox.api.get_secret",
            {"path": "cluster/acme/plugins"},
            approved=False,
            operator=service,
        )
    assert result["status"] == "awaiting_approval", result
    assert route.call_count == 0


def test_a_sensor_of_get_secret_is_refused() -> None:
    payload = SimpleNamespace(
        connector_id=_CONNECTOR_ID,
        op_id="proxmox.api.get_secret",
        params={"path": "cluster/acme/plugins"},
    )
    descriptor = SimpleNamespace(safety_level="dangerous", op_id="proxmox.api.get_secret")
    with pytest.raises(SensorRequiresSafeOperationError):
        _require_read(payload, descriptor)  # type: ignore[arg-type]
