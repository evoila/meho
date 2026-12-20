# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Kubernetes connector fixes (#5807, #5804, #8243).

Covers:
1. ``#5807``: ``k8s.secret.create`` and ``k8s.secret.update`` preserve exact
   ``string_data_secret_ref`` values (including trailing newlines on PEM certs
   and private keys) so ``k8s.secret.compare_to_ref`` immediately reports
   ``same: true``, while ``data_secret_ref`` still trims stray base64
   whitespace and blank/missing fields still fail closed.
2. ``#5804``: Kubernetes ``ApiException`` HTTP statuses (401/403/404/409/410/422)
   classify as ``connector_http_<status>`` with ``http_status`` and safe
   ``upstream_reason`` (e.g. ``Forbidden``, ``NotFound``, ``AlreadyExists``,
   ``Invalid``) across the error result, audit row, and approval
   ``resume_outcome`` — while secret-sending operations still withhold vendor
   text and free-text ``reason`` values never leak secrets.
3. ``#8243``: ``k8s.cr.list`` and ``k8s.cr.info`` accept safe top-level body
   paths (``endpoints``, ``ports``, ``subsets``, ``addressType``, etc.) for
   ``EndpointSlice`` / ``Endpoints`` while keeping ``metadata`` / ``kind`` /
   ``Secret.data`` blocked and redacting secret-named keys inside top-level
   blocks.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest
from kubernetes_asyncio import client as k8s
from kubernetes_asyncio.client.exceptions import ApiException
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors._shared.k8s_api_error import kubernetes_status_reason
from meho_backplane.connectors.kubernetes import KubernetesConnector
from meho_backplane.connectors.kubernetes.ops_customresource import (
    K8S_CR_INFO_PARAMETER_SCHEMA,
    K8S_CR_INFO_RESPONSE_SCHEMA,
    K8S_CR_LIST_PARAMETER_SCHEMA,
    custom_resource_row,
)
from meho_backplane.connectors.kubernetes.ops_customresource_fields import select_fields
from meho_backplane.connectors.kubernetes.ops_write_dangerous import KubernetesSecretRefError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._vendor_text import VENDOR_TEXT_WITHHELD
from meho_backplane.operations.approval_outcome import resume_outcome_from_envelope
from meho_backplane.operations.dispatcher import set_default_reducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target

from ._vault_fakes import install_fake_client

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000005804")
_CONNECTOR_ID = "k8s-1.x"
_TARGET_NAME = "k8s-test-cluster"
_REF_ROOT = f"tenants/{_TENANT_A}"
_CANARY_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    + "CANARY-CERT-BODY-"
    + "44219\n"
    + "-----END CERTIFICATE-----\n"
)
_CANARY_VENDOR_MARKER = "canary-" + "k8s-vendor-" + "marker-99102"
_CANARY_HEADER_MARKER = "canary-" + "k8s-header-" + "marker-55210"


class _FakeHttpResp:
    def __init__(
        self, status: int, reason: str, data: bytes, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self.reason = reason
        self.data = data
        self._headers = headers or {}

    def getheaders(self) -> dict[str, str]:
        return self._headers


def _k8s_status_exc(
    status: int,
    http_reason: str,
    *,
    k8s_reason: str | None = None,
    message: str = "denied",
    headers: dict[str, str] | None = None,
) -> ApiException:
    body: dict[str, Any] = {
        "kind": "Status",
        "apiVersion": "v1",
        "status": "Failure",
        "message": message,
        "code": status,
    }
    if k8s_reason is not None:
        body["reason"] = k8s_reason
    return ApiException(
        http_resp=_FakeHttpResp(
            status=status,
            reason=http_reason,
            data=json.dumps(body).encode("utf-8"),
            headers=headers
            or {
                "Set-Cookie": f"sid={_CANARY_HEADER_MARKER}; HttpOnly",
                "Content-Type": "application/json",
            },
        )
    )


def _operator() -> Operator:
    return Operator(
        sub="op-k8s-test",
        name="K8s Test Operator",
        email=None,
        raw_jwt="header.payload.sig",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


def _kubeconfig_dict() -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "default",
        "contexts": [{"name": "default", "context": {"cluster": "c1", "user": "u1"}}],
        "clusters": [{"name": "c1", "cluster": {"server": "https://k8s.test.invalid:6443"}}],
        "users": [{"name": "u1", "user": {"token": "stub-token"}}],
    }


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
async def seeded_k8s_target() -> AsyncIterator[TargetORM]:
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await KubernetesConnector.register_operations()

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            TargetORM(
                tenant_id=_TENANT_A,
                name=_TARGET_NAME,
                aliases=[],
                product="k8s",
                host="k8s.test.invalid",
                port=6443,
                fqdn=None,
                secret_ref=f"{_REF_ROOT}/k8s-test-cluster",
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


def _make_connector() -> KubernetesConnector:
    async def _loader(_target: Any, _operator: Operator) -> dict[str, Any]:
        return _kubeconfig_dict()

    return KubernetesConnector(kubeconfig_loader=_loader)


# ---------------------------------------------------------------------------
# #5807 — Preserve trailing newline in k8s.secret.create / k8s.secret.update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secret_create_preserves_trailing_newline_and_compare_to_ref_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """string_data_secret_ref keeps trailing newline intact so compare_to_ref reports same=True."""
    install_fake_client(monkeypatch, secret={"tls.crt": _CANARY_PEM})
    conn = _make_connector()
    op = _operator()
    target = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        name="cluster-a",
        host="k8s.test.invalid",
        port=6443,
        secret_ref="k8s/cluster-a",
    )

    created_bodies: list[k8s.V1Secret] = []

    async def _capture_create(namespace: str, body: k8s.V1Secret) -> None:
        _ = namespace
        created_bodies.append(body)

    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.ops_write_dangerous.client.CoreV1Api") as c1,
    ):
        c1.return_value.create_namespaced_secret = AsyncMock(side_effect=_capture_create)
        res = await conn.k8s_secret_create(
            operator=op,
            target=target,
            params={
                "name": "app-tls",
                "namespace": "apps",
                "type": "kubernetes.io/tls",
                "string_data_secret_ref": {"tls.crt": f"{_REF_ROOT}/tls/app#tls.crt"},
            },
        )

    assert len(created_bodies) == 1
    written_value = created_bodies[0].string_data["tls.crt"]
    assert written_value == _CANARY_PEM
    assert written_value.endswith("\n")
    assert _CANARY_PEM not in repr(res)

    # Simulate Kubernetes storing stringData as base64 in Secret.data, then verify compare_to_ref.
    stored_secret = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name="app-tls", namespace="apps", resource_version="12"),
        data={"tls.crt": base64.b64encode(written_value.encode("utf-8")).decode("ascii")},
    )
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.ops_secret_compare.client.CoreV1Api") as c2,
    ):
        c2.return_value.read_namespaced_secret = AsyncMock(return_value=stored_secret)
        cmp_res = await conn.k8s_secret_compare_to_ref(
            operator=op,
            target=target,
            params={
                "name": "app-tls",
                "namespace": "apps",
                "key": "tls.crt",
                "ref": {"path": f"{_REF_ROOT}/tls/app", "key": "tls.crt"},
            },
        )

    assert cmp_res["same"] is True, cmp_res
    assert _CANARY_PEM not in repr(cmp_res)


@pytest.mark.asyncio
async def test_secret_update_preserves_trailing_newline_while_data_ref_still_trims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """k8s.secret.update preserves string_data_secret_ref newlines and trims data_secret_ref."""
    b64_payload = base64.b64encode(b'{"auths":{}}').decode("ascii")
    install_fake_client(
        monkeypatch,
        secret={"tls.crt": _CANARY_PEM, "dockercfg": f"{b64_payload}\n"},
    )
    conn = _make_connector()
    target = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        name="cluster-a",
        host="k8s.test.invalid",
        port=6443,
        secret_ref="k8s/cluster-a",
    )
    existing = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name="app-tls", namespace="apps", resource_version="3"),
        type="Opaque",
        data={},
    )
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.ops_secret_write.client.CoreV1Api") as core,
    ):
        core.return_value.read_namespaced_secret = AsyncMock(return_value=existing)
        core.return_value.patch_namespaced_secret = AsyncMock()
        await conn.k8s_secret_update(
            operator=_operator(),
            target=target,
            params={
                "name": "app-tls",
                "namespace": "apps",
                "mode": "patch",
                "string_data_secret_ref": {"tls.crt": f"{_REF_ROOT}/tls/app#tls.crt"},
                "data_secret_ref": {".dockerconfigjson": f"{_REF_ROOT}/tls/app#dockercfg"},
            },
        )
        patch_body = core.return_value.patch_namespaced_secret.call_args.kwargs["body"]
    assert patch_body["stringData"]["tls.crt"] == _CANARY_PEM
    assert patch_body["data"][".dockerconfigjson"] == b64_payload


@pytest.mark.asyncio
async def test_secret_create_rejects_whitespace_only_vault_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whitespace-only Vault field still fails closed with KubernetesSecretRefError."""
    install_fake_client(monkeypatch, secret={"tls.crt": "   \n"})
    conn = _make_connector()
    target = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        name="cluster-a",
        host="k8s.test.invalid",
        port=6443,
        secret_ref="k8s/cluster-a",
    )
    with pytest.raises(KubernetesSecretRefError):
        await conn.k8s_secret_create(
            operator=_operator(),
            target=target,
            params={
                "name": "app-tls",
                "namespace": "apps",
                "string_data_secret_ref": {"tls.crt": f"{_REF_ROOT}/tls/app#tls.crt"},
            },
        )


# ---------------------------------------------------------------------------
# #5804 — Classify Kubernetes ApiException HTTP status + safe Status.reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approved_secret_create_403_keeps_http_403_and_reason_while_withholding_vendor_text(
    seeded_k8s_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approved k8s.secret.create 403 surfaces connector_http_403 in result, audit, and outcome."""
    install_fake_client(monkeypatch, secret={"kubeconfig": json.dumps(_kubeconfig_dict())})
    forbidden = _k8s_status_exc(
        403,
        "Forbidden",
        k8s_reason="Forbidden",
        message=f"secrets is forbidden: cannot create secret ({_CANARY_VENDOR_MARKER})",
    )

    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.ops_write_dangerous.client.CoreV1Api") as core,
        capture_logs() as logs,
    ):
        core.return_value.create_namespaced_secret = AsyncMock(side_effect=forbidden)
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="k8s.secret.create",
            target=seeded_k8s_target,
            params={
                "name": "my-secret",
                "namespace": "apps",
                "string_data": {"token": "made-up-" + "value-5804"},
            },
            _approved=True,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["status"] == "error", dumped
    assert dumped["extras"]["error_code"] == "connector_http_403"
    assert dumped["extras"]["http_status"] == 403
    assert dumped["extras"]["upstream_reason"] == "Forbidden"
    assert dumped["extras"]["exception_class"] == "ApiException"
    # Vendor text is still withheld on secret-sending ops!
    assert dumped["extras"]["upstream_message"] == VENDOR_TEXT_WITHHELD
    assert VENDOR_TEXT_WITHHELD in (dumped["error"] or "")
    assert _CANARY_VENDOR_MARKER not in repr(dumped)
    assert _CANARY_HEADER_MARKER not in repr(dumped)
    assert ("made-up-" + "value-5804") not in repr(dumped)

    # Approval resume_outcome (what `meho approvals show` renders) shows connector_http_403!
    outcome = resume_outcome_from_envelope(dumped)
    assert outcome.error_code == "connector_http_403"

    # Durable audit row also records connector_http_403, http_status=403, upstream_reason=Forbidden.
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(AuditLog))).all()
    assert rows
    err_block = rows[-1].payload.get("error") or {}
    assert err_block["error_code"] == "connector_http_403"
    assert err_block["http_status"] == 403
    assert err_block["upstream_reason"] == "Forbidden"
    assert _CANARY_VENDOR_MARKER not in repr(rows[-1].payload)
    assert _CANARY_HEADER_MARKER not in repr(rows[-1].payload)
    assert not [e for e in logs if _CANARY_HEADER_MARKER in repr(e)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "http_reason", "k8s_reason", "expected_code"),
    [
        (401, "Unauthorized", "Unauthorized", "connector_http_401"),
        (403, "Forbidden", "Forbidden", "connector_http_403"),
        (404, "Not Found", "NotFound", "connector_http_404"),
        (409, "Conflict", "AlreadyExists", "connector_http_409"),
        (410, "Gone", "Gone", "connector_http_410"),
        (422, "Unprocessable Entity", "Invalid", "connector_http_422"),
    ],
    ids=["401", "403", "404", "409", "410", "422"],
)
async def test_k8s_cr_list_api_exception_classifies_http_status_and_reason(
    seeded_k8s_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    http_reason: str,
    k8s_reason: str,
    expected_code: str,
) -> None:
    """k8s.cr.list maps Kubernetes ApiException statuses to connector_http_<status> + reason."""
    install_fake_client(monkeypatch, secret={"kubeconfig": json.dumps(_kubeconfig_dict())})
    exc = _k8s_status_exc(status, http_reason, k8s_reason=k8s_reason, message="cluster denied")

    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.connector.client.CustomObjectsApi") as co,
    ):
        co.return_value.list_namespaced_custom_object = AsyncMock(side_effect=exc)
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="k8s.cr.list",
            target=seeded_k8s_target,
            params={
                "group": "discovery.k8s.io",
                "version": "v1",
                "plural": "endpointslices",
                "namespace": "apps",
            },
            _approved=True,
        )

    assert res.status == "error"
    assert res.extras["error_code"] == expected_code
    assert res.extras["http_status"] == status
    assert res.extras["upstream_reason"] == k8s_reason
    assert res.extras["upstream_message"] == "cluster denied"
    assert _CANARY_HEADER_MARKER not in repr(res.model_dump())


def test_kubernetes_status_reason_allowlist_drops_unknown_or_secret_reasons() -> None:
    """Only allowlisted canonical Kubernetes reasons survive; unknown strings never leak."""
    canary_reason = "CanaryToken" + "UnknownReason"
    bad_body = json.dumps({"reason": canary_reason}).encode()
    assert kubernetes_status_reason(bad_body, fallback_reason="Forbidden") == "Forbidden"
    assert kubernetes_status_reason(bad_body, fallback_reason=canary_reason) is None
    assert (
        kubernetes_status_reason(json.dumps({"reason": "AlreadyExists"}).encode(), "Conflict")
        == "AlreadyExists"
    )
    assert kubernetes_status_reason(b"", fallback_reason="Not Found") == "NotFound"


@pytest.mark.asyncio
async def test_secret_create_403_drops_unknown_vendor_reason_in_both_body_and_http_reason(
    seeded_k8s_target: TargetORM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown short vendor reason strings never bypass withholding on secret-sending ops."""
    install_fake_client(monkeypatch, secret={"kubeconfig": json.dumps(_kubeconfig_dict())})
    body_reason_marker = "BodyReason" + "Marker5804"
    http_reason_marker = "HttpReason" + "Marker5804"
    exc = _k8s_status_exc(
        403,
        http_reason_marker,
        k8s_reason=body_reason_marker,
        message="cluster denied",
    )
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.ops_write_dangerous.client.CoreV1Api") as core,
    ):
        core.return_value.create_namespaced_secret = AsyncMock(side_effect=exc)
        res = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id="k8s.secret.create",
            target=seeded_k8s_target,
            params={
                "name": "my-secret",
                "namespace": "apps",
                "string_data": {"token": "made-up-" + "value-5804"},
            },
            _approved=True,
        )

    dumped = res.model_dump(mode="json")
    assert dumped["extras"]["error_code"] == "connector_http_403"
    assert dumped["extras"]["http_status"] == 403
    assert dumped["extras"]["upstream_reason"] == "Forbidden"
    assert body_reason_marker not in repr(dumped)
    assert http_reason_marker not in repr(dumped)


# ---------------------------------------------------------------------------
# #8243 — EndpointSlice & Endpoints top-level fields in k8s.cr.list / info
# ---------------------------------------------------------------------------


def test_cr_fields_read_endpointslice_and_endpoints_top_level_blocks() -> None:
    """k8s.cr.info / k8s.cr.list read EndpointSlice endpoints/ports and Endpoints subsets."""
    endpoint_slice = {
        "apiVersion": "discovery.k8s.io/v1",
        "kind": "EndpointSlice",
        "metadata": {"name": "web-abc12", "namespace": "apps"},
        "addressType": "IPv4",
        "endpoints": [
            {
                "addresses": ["10.42.0.18"],
                "conditions": {"ready": True, "serving": True, "terminating": False},
                "nodeName": "worker-1",
                "targetRef": {"kind": "Pod", "namespace": "apps", "name": "web-0"},
            }
        ],
        "ports": [{"name": "http", "port": 8080, "protocol": "TCP"}],
    }
    params = {
        "group": "discovery.k8s.io",
        "version": "v1",
        "plural": "endpointslices",
        "namespace": "apps",
        "name": "web-abc12",
        "fields": [
            "addressType",
            "endpoints",
            "endpoints.0.addresses",
            "endpoints.0.conditions.ready",
            "endpoints.0.targetRef.name",
            "ports",
        ],
    }
    jsonschema.validate(params, K8S_CR_INFO_PARAMETER_SCHEMA)
    list_params = {k: v for k, v in params.items() if k != "name"}
    jsonschema.validate(list_params, K8S_CR_LIST_PARAMETER_SCHEMA)

    row = custom_resource_row(endpoint_slice, params["fields"])
    jsonschema.validate(row, K8S_CR_INFO_RESPONSE_SCHEMA)
    assert row["fields"]["addressType"] == "IPv4"
    assert row["fields"]["endpoints.0.addresses"] == ["10.42.0.18"]
    assert row["fields"]["endpoints.0.conditions.ready"] is True
    assert row["fields"]["endpoints.0.targetRef.name"] == "web-0"
    assert row["fields"]["ports"] == [{"name": "http", "port": 8080, "protocol": "TCP"}]
    assert row["fields_missing"] == []

    core_endpoints = {
        "apiVersion": "v1",
        "kind": "Endpoints",
        "metadata": {"name": "web", "namespace": "apps"},
        "subsets": [
            {
                "addresses": [{"ip": "10.42.0.18", "targetRef": {"kind": "Pod", "name": "web-0"}}],
                "ports": [{"port": 8080, "protocol": "TCP"}],
            }
        ],
    }
    ep_row = custom_resource_row(core_endpoints, ["subsets"])
    assert ep_row["fields"]["subsets"][0]["addresses"][0]["ip"] == "10.42.0.18"
    assert ep_row["fields_missing"] == []


def test_cr_top_level_fields_still_block_secret_data_and_redact_secret_keys() -> None:
    """data/stringData/metadata remain rejected; secret keys in top-level blocks are scrubbed."""
    for bad_path in (
        "data.password",
        "stringData.token",
        "binaryData.key",
        "metadata.name",
        "kind",
    ):
        bad_params = {
            "group": "",
            "version": "v1",
            "plural": "secrets",
            "namespace": "apps",
            "name": "s",
            "fields": [bad_path],
        }
        assert not jsonschema.Draft202012Validator(K8S_CR_INFO_PARAMETER_SCHEMA).is_valid(
            bad_params
        )

    secret_obj = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "s"},
        "data": {"password": "raw-secret-never-read"},
        "stringData": {"token": "raw-token-never-read"},
    }
    found, missing = select_fields(
        secret_obj, ["data.password", "stringData.token", "metadata.name"]
    )
    assert found == {}
    assert missing == ["data.password", "stringData.token", "metadata.name"]

    webhook_obj = {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingWebhookConfiguration",
        "metadata": {"name": "hook"},
        "webhooks": [{"name": "w1", "clientConfig": {"caBundle": "ok", "token": "made-up-tok-99"}}],
    }
    row = custom_resource_row(webhook_obj, ["webhooks"])
    assert "made-up-tok-99" not in json.dumps(row)
