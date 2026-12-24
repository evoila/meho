# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Regression tests for preview redaction (#6567), k8s.secret.delete (#5411),
and bind9.record.add pre-approval zone/view checks (#6316).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes_asyncio import client as k8s
from kubernetes_asyncio.client.exceptions import ApiException
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.bind9 import Bind9Connector
from meho_backplane.connectors.bind9 import ops_record_delete_preview as _bind9_preview  # noqa: F401
from meho_backplane.connectors.kubernetes import KubernetesConnector
from meho_backplane.connectors.kubernetes import ops_secret_write_preview as _k8s_preview
from meho_backplane.connectors.registry import (
    clear_registry,
    register_connector,
    register_connector_v2,
)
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
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.dispatcher import set_default_reducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000006567")
_CANARY_KUBECONFIG_MARKER = "canary-" + "kubeconfig-marker-" + "6567-91827"
_CANARY_NESTED_MARKER = "canary-" + "nested-marker-" + "6567-44551"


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


def _operator(
    *,
    kind: PrincipalKind = PrincipalKind.USER,
    role: TenantRole = TenantRole.OPERATOR,
) -> Operator:
    return Operator(
        sub=f"op-6567-{kind.value}",
        name="Test Operator",
        email=None,
        raw_jwt="header.payload.sig",
        tenant_id=_TENANT_A,
        tenant_role=role,
        principal_kind=kind,
    )


# ---------------------------------------------------------------------------
# #6567 — ConfigMap & cert-manager Certificate privateKey: false redaction
# ---------------------------------------------------------------------------


def test_configmap_and_certificate_private_key_settings_are_not_redacted() -> None:
    """Multi-doc manifest with ConfigMap and Certificate privateKey settings stays readable."""
    manifest = (
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: app-config\n"
        "  namespace: apps\n"
        "data:\n"
        "  APP_MODE: production\n"
        "---\n"
        "apiVersion: cert-manager.io/v1\n"
        "kind: Certificate\n"
        "metadata:\n"
        "  name: app-tls\n"
        "  namespace: cert-manager\n"
        "spec:\n"
        "  secretName: app-tls-secret\n"
        "  privateKey:\n"
        "    algorithm: ECDSA\n"
        "    size: 256\n"
        "    encoding: PKCS1\n"
        "    rotationPolicy: Always\n"
    )
    redacted = redact(manifest, get_default_policy()).redacted
    assert isinstance(redacted, str)
    assert "kind: ConfigMap" in redacted
    assert "[REDACTED:kubeconfig]" not in redacted
    assert "privateKey:\n    algorithm: ECDSA" in redacted
    assert "size: 256" in redacted
    assert "rotationPolicy: Always" in redacted
    assert "[REDACTED:api_key]" not in redacted

    blank_nested = "spec:\n  privateKey:\n\n    algorithm: ECDSA\n"
    assert redact(blank_nested, get_default_policy()).redacted == blank_nested


def test_real_kubeconfig_and_nested_secret_value_are_still_redacted() -> None:
    """Real kubeconfig, blank-line YAML scalars, and nested secrets stay redacted."""
    kubeconfig = (
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: prod\n"
        "  cluster:\n"
        "    server: https://k8s.example.test:6443\n"
        "users:\n"
        "- name: admin\n"
        "  user:\n"
        f"    token: {_CANARY_KUBECONFIG_MARKER}\n"
    )
    redacted_kc = redact(kubeconfig, get_default_policy()).redacted
    assert isinstance(redacted_kc, str)
    assert "[REDACTED:kubeconfig]" in redacted_kc
    assert _CANARY_KUBECONFIG_MARKER not in redacted_kc

    nested_secret = f"spec:\n  privateKey:\n    token: {_CANARY_NESTED_MARKER}\n"
    redacted_nested = redact(nested_secret, get_default_policy()).redacted
    assert isinstance(redacted_nested, str)
    assert _CANARY_NESTED_MARKER not in redacted_nested
    assert "[REDACTED:api_key]" in redacted_nested

    blank_line_scalar = f"password:\n\n  {_CANARY_NESTED_MARKER}\n"
    redacted_blank = redact(blank_line_scalar, get_default_policy()).redacted
    assert isinstance(redacted_blank, str)
    assert _CANARY_NESTED_MARKER not in redacted_blank
    assert "[REDACTED:api_key]" in redacted_blank


# ---------------------------------------------------------------------------
# #5411 — k8s.secret.delete blast_radius on unused TLS Secret, pagination & failure clarity
# ---------------------------------------------------------------------------


@dataclass
class _StubK8sTarget:
    name: str = "cluster-cert"
    host: str = "k8s.test.invalid"
    port: int = 6443
    secret_ref: str = "k8s/cluster-cert"
    product: str = "k8s"
    fingerprint: Any = None
    preferred_impl_id: str | None = None
    auth_model: str = "shared_service_account"
    fqdn: str | None = None
    id: Any = field(default_factory=uuid.uuid4)
    tenant_id: Any = _TENANT_A


@pytest.mark.asyncio
async def test_k8s_secret_delete_unused_tls_secret_parks_with_blast_radius() -> None:
    """cert-manager TLS Secret with zero consumers produces a valid blast_radius and parks."""
    clear_registry()
    register_connector("k8s", KubernetesConnector)
    register_connector_v2(product="k8s", version="1.x", impl_id="k8s", cls=KubernetesConnector)
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await KubernetesConnector.register_operations()

    tls_secret = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name="restore-tls", namespace="cert-manager"),
        type="kubernetes.io/tls",
        data={"tls.crt": "Y2VydA==", "tls.key": "a2V5"},
    )
    empty_list = MagicMock(items=[], metadata=MagicMock(_continue=None))
    core = MagicMock()
    core.read_namespaced_secret = AsyncMock(return_value=tls_secret)
    core.list_namespaced_pod = AsyncMock(return_value=empty_list)
    apps = MagicMock()
    apps.list_namespaced_deployment = AsyncMock(return_value=empty_list)
    apps.list_namespaced_stateful_set = AsyncMock(return_value=empty_list)
    apps.list_namespaced_daemon_set = AsyncMock(return_value=empty_list)
    batch = MagicMock()
    batch.list_namespaced_cron_job = AsyncMock(return_value=empty_list)

    params = {"name": "restore-tls", "namespace": "cert-manager"}
    target = _StubK8sTarget()
    fake_api_client = MagicMock(close=AsyncMock())

    with (
        patch.object(
            KubernetesConnector, "_get_api_client", new=AsyncMock(return_value=fake_api_client)
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch,
        ),
    ):
        preview = await preview_dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
        )
        assert preview["status"] == "ok", preview
        res = await dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
            preview_hash=preview["preview_hash"],
            _approved=False,
        )

    assert res.status == "awaiting_approval", res
    req_id = uuid.UUID(res.extras["approval_request_id"])
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, req_id)
    assert row is not None
    br = row.proposed_effect["blast_radius"]
    assert br["object"]["name"] == "restore-tls"
    assert br["object"]["key_names"] == ["tls.crt", "tls.key"]
    assert br["children"] == []
    reset_dispatcher_caches()
    clear_registry()


@pytest.mark.asyncio
async def test_k8s_secret_delete_builder_403_and_pagination_surface_clear_reason() -> None:
    """When listing a consumer kind returns 403 or paginates across pages, behavior is clear."""
    # First verify multi-page consumer listing finds consumers on page 2.
    pod_p1 = k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(name="pod-1"),
        spec=k8s.V1PodSpec(containers=[k8s.V1Container(name="c")]),
    )
    pod_p2 = k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(name="pod-2"),
        spec=k8s.V1PodSpec(
            containers=[k8s.V1Container(name="c")],
            volumes=[k8s.V1Volume(name="v", secret=k8s.V1SecretVolumeSource(secret_name="s1"))],
        ),
    )
    page1 = MagicMock(items=[pod_p1], metadata=MagicMock(_continue="tok-page-2"))
    page2 = MagicMock(items=[pod_p2], metadata=MagicMock(_continue=None))
    empty = MagicMock(items=[], metadata=MagicMock(_continue=None))

    core = MagicMock()
    core.list_namespaced_pod = AsyncMock(side_effect=[page1, page2])
    apps = MagicMock()
    apps.list_namespaced_deployment = AsyncMock(return_value=empty)
    apps.list_namespaced_stateful_set = AsyncMock(return_value=empty)
    apps.list_namespaced_daemon_set = AsyncMock(return_value=empty)
    batch = MagicMock()
    batch.list_namespaced_cron_job = AsyncMock(return_value=empty)

    with (
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch,
        ),
    ):
        found = await _k8s_preview.list_secret_consumers(
            MagicMock(), namespace="apps", secret_name="s1"
        )
    assert found == [{"kind": "pod", "name": "pod-2", "uses": ["volume"]}]
    assert core.list_namespaced_pod.await_count == 2
    assert core.list_namespaced_pod.await_args_list[0].kwargs.get("_continue") is None
    assert core.list_namespaced_pod.await_args_list[1].kwargs.get("_continue") == "tok-page-2"

    # Next verify 403 on cronjob list surfaces HTTP 403 reason instead of silent "block is absent".
    clear_registry()
    register_connector("k8s", KubernetesConnector)
    register_connector_v2(product="k8s", version="1.x", impl_id="k8s", cls=KubernetesConnector)
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await KubernetesConnector.register_operations()

    tls_secret = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name="restore-tls", namespace="cert-manager"),
        type="kubernetes.io/tls",
        data={"tls.crt": "Y2VydA=="},
    )
    core_ok = MagicMock()
    core_ok.read_namespaced_secret = AsyncMock(return_value=tls_secret)
    core_ok.list_namespaced_pod = AsyncMock(return_value=empty)
    batch_403 = MagicMock()
    batch_403.list_namespaced_cron_job = AsyncMock(
        side_effect=ApiException(status=403, reason="Forbidden")
    )
    params = {"name": "restore-tls", "namespace": "cert-manager"}
    target = _StubK8sTarget()
    with (
        patch.object(
            KubernetesConnector, "_get_api_client", new=AsyncMock(return_value=MagicMock())
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core_ok,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch_403,
        ),
    ):
        preview = await preview_dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
        )
        res = await dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
            preview_hash=preview["preview_hash"],
            _approved=False,
        )

    assert res.status == "denied"
    assert res.extras["error_code"] == "blast_radius_required"
    assert "403" in (res.error or "")
    assert "block is absent" not in (res.error or "")
    reset_dispatcher_caches()
    clear_registry()


# ---------------------------------------------------------------------------
# #6316 — bind9.record.add refuses ambiguous split-horizon zone before approval
# ---------------------------------------------------------------------------


_SPLIT_HORIZON_CHECKCONF = """
view "internal" {
    zone "corp.example.test" {
        type primary;
        file "/etc/bind/zones/db.corp.internal";
    };
};
view "external" {
    zone "corp.example.test" {
        type primary;
        file "/etc/bind/zones/db.corp.external";
    };
};
"""


class _FakeBind9Connector(Bind9Connector):
    async def _resolve_secret(
        self, target: Any, operator: Operator | None = None
    ) -> dict[str, Any]:
        _ = (target, operator)
        return {"username": "root", "password": "fake-unit-password"}  # NOSONAR -- unit stub

    async def _run_command(
        self,
        target: Any,
        cmd: str,
        *,
        operator: Operator | None = None,
        timeout: float = 30.0,
    ) -> Any:
        _ = (target, operator, timeout)
        if "named-checkconf" in cmd:
            return MagicMock(exit_status=0, stdout=_SPLIT_HORIZON_CHECKCONF, stderr="")
        return MagicMock(exit_status=0, stdout="", stderr="")


@pytest.fixture
async def seeded_bind9_target() -> AsyncIterator[TargetORM]:
    clear_registry()
    register_connector("bind9", _FakeBind9Connector)
    register_connector_v2(
        product="bind9", version="9.x", impl_id="bind9-ssh", cls=_FakeBind9Connector
    )
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await Bind9Connector.register_operations()

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        if await session.get(Tenant, _TENANT_A) is None:
            session.add(Tenant(id=_TENANT_A, slug="t-6316", name="Tenant 6316"))
        session.add(
            TargetORM(
                tenant_id=_TENANT_A,
                name="dns-split",
                aliases=[],
                product="bind9",
                host="203.0.113.53",
                port=22,
                fqdn=None,
                secret_ref=f"tenants/{_TENANT_A}/dns-split",
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": "9.18.24"},
            )
        )
        # Grant agent needs_approval on bind9.* so bind9.record.add would park if not refused.
        session.add(
            AgentPermission(
                tenant_id=_TENANT_A,
                principal_sub=f"op-6567-{PrincipalKind.AGENT.value}",
                op_pattern="bind9.*",
                verdict=PermissionVerdict.NEEDS_APPROVAL.value,
                created_by_sub="admin",
            )
        )
        await session.commit()
    async with sessionmaker() as session:
        with bound_target_view(WHOLE_TENANT):
            target = await resolve_target(session, _TENANT_A, "dns-split")
    yield target
    reset_dispatcher_caches()
    clear_registry()


@pytest.mark.asyncio
async def test_bind9_record_add_refuses_ambiguous_split_horizon_zone_before_approval(
    seeded_bind9_target: TargetORM,
) -> None:
    """Ambiguous split-horizon zone fails before approval and names the candidate views."""
    res = await dispatch(
        operator=_operator(kind=PrincipalKind.AGENT),
        connector_id="bind9-ssh-9.x",
        op_id="bind9.record.add",
        target=seeded_bind9_target,
        params={"fqdn": "web.corp.example.test", "ip": "203.0.113.10"},
        _approved=False,
    )
    assert res.status == "denied", res
    assert res.extras["error_code"] == "refused_before_approval"
    assert "internal" in (res.error or "")
    assert "external" in (res.error or "")

    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(ApprovalRequest))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_bind9_record_add_with_explicit_view_parks_for_approval(
    seeded_bind9_target: TargetORM,
) -> None:
    """Passing explicit view on a split-horizon zone passes the park check and parks cleanly."""
    res = await dispatch(
        operator=_operator(kind=PrincipalKind.AGENT),
        connector_id="bind9-ssh-9.x",
        op_id="bind9.record.add",
        target=seeded_bind9_target,
        params={"fqdn": "web.corp.example.test", "ip": "203.0.113.10", "view": "internal"},
        _approved=False,
    )
    assert res.status == "awaiting_approval", res
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(ApprovalRequest))).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_list_secret_consumers_exact_cap_succeeds_and_overflow_fails_closed() -> None:
    """Exactly 50 pages succeeds; exceeding 50 pages fails closed without partial results."""
    empty = MagicMock(items=[], metadata=MagicMock(_continue=None))
    exact_pages = [
        MagicMock(items=[], metadata=MagicMock(_continue=f"tok-{i}")) for i in range(1, 50)
    ] + [empty]
    core_exact = MagicMock()
    core_exact.list_namespaced_pod = AsyncMock(side_effect=exact_pages)
    apps_empty = MagicMock()
    apps_empty.list_namespaced_deployment = AsyncMock(return_value=empty)
    apps_empty.list_namespaced_stateful_set = AsyncMock(return_value=empty)
    apps_empty.list_namespaced_daemon_set = AsyncMock(return_value=empty)
    batch_empty = MagicMock()
    batch_empty.list_namespaced_cron_job = AsyncMock(return_value=empty)
    with (
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core_exact,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps_empty,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch_empty,
        ),
    ):
        found = await _k8s_preview.list_secret_consumers(
            MagicMock(), namespace="apps", secret_name="s1"
        )
    assert found == []
    assert core_exact.list_namespaced_pod.await_count == 50

    infinite_page = MagicMock(items=[], metadata=MagicMock(_continue="next-tok"))
    core = MagicMock()
    core.list_namespaced_pod = AsyncMock(return_value=infinite_page)
    with (
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps_empty,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch_empty,
        ),
        pytest.raises(RuntimeError, match="within 50 pages"),
    ):
        await _k8s_preview.list_secret_consumers(MagicMock(), namespace="apps", secret_name="s1")


@pytest.mark.asyncio
async def test_k8s_secret_delete_preview_never_leaks_secret_values() -> None:
    """Secret values stay out of preview output, approval rows, audit rows, and 403 errors."""
    clear_registry()
    register_connector("k8s", KubernetesConnector)
    register_connector_v2(product="k8s", version="1.x", impl_id="k8s", cls=KubernetesConnector)
    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await KubernetesConnector.register_operations()

    canary = "canary-" + "tls-key-value-5411"
    encoded_canary = "Y2FuYXJ5LXRscy1rZXktdmFsdWUtNTQxMQ=="
    tls_secret = k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(name="canary-tls", namespace="apps"),
        type="kubernetes.io/tls",
        data={"tls.key": encoded_canary},
    )
    empty = MagicMock(items=[], metadata=MagicMock(_continue=None))
    core = MagicMock()
    core.read_namespaced_secret = AsyncMock(return_value=tls_secret)
    core.list_namespaced_pod = AsyncMock(return_value=empty)
    apps = MagicMock()
    apps.list_namespaced_deployment = AsyncMock(return_value=empty)
    apps.list_namespaced_stateful_set = AsyncMock(return_value=empty)
    apps.list_namespaced_daemon_set = AsyncMock(return_value=empty)
    batch = MagicMock()
    batch.list_namespaced_cron_job = AsyncMock(return_value=empty)

    target = _StubK8sTarget()
    params = {"name": "canary-tls", "namespace": "apps"}
    with (
        patch.object(
            KubernetesConnector, "_get_api_client", new=AsyncMock(return_value=MagicMock())
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch,
        ),
    ):
        preview = await preview_dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
        )
        res = await dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
            preview_hash=preview["preview_hash"],
            _approved=False,
        )
    assert core.read_namespaced_secret.await_count >= 1
    assert res.status == "awaiting_approval", res
    req_id = uuid.UUID(res.extras["approval_request_id"])
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, req_id)
        audit_rows = (await session.scalars(select(AuditLog))).all()
    assert row is not None
    assert row.proposed_effect["blast_radius"]["object"]["key_names"] == ["tls.key"]
    dumped_all = repr(
        (preview, res.model_dump(mode="json"), row.proposed_effect, [a.payload for a in audit_rows])
    )
    assert canary not in dumped_all
    assert encoded_canary not in dumped_all

    # Secret-bearing 403 error from Kubernetes must stay sanitized and never leak canary text.
    batch_secret_403 = MagicMock()
    batch_secret_403.list_namespaced_cron_job = AsyncMock(
        side_effect=ApiException(status=403, reason=f"Forbidden token={canary}")
    )
    with (
        patch.object(
            KubernetesConnector, "_get_api_client", new=AsyncMock(return_value=MagicMock())
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.CoreV1Api",
            return_value=core,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.AppsV1Api",
            return_value=apps,
        ),
        patch(
            "meho_backplane.connectors.kubernetes.ops_secret_write_preview.client.BatchV1Api",
            return_value=batch_secret_403,
        ),
    ):
        denied_res = await dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
            preview_hash=preview["preview_hash"],
            _approved=False,
        )
    assert denied_res.status == "denied", denied_res
    assert denied_res.extras["error_code"] == "blast_radius_required"
    assert "403" in (denied_res.error or "")
    assert canary not in repr(denied_res.model_dump(mode="json"))

    # Connector resolution failure on a blast-radius op surfaces resolution reason clearly.
    no_connector = AsyncMock(return_value=(None, "no_connector_registered", "k8s-1.x missing"))
    with (
        patch(
            "meho_backplane.operations._dispatch.approval_card._resolve_connector_instance",
            new=no_connector,
        ),
        patch(
            "meho_backplane.operations._dispatch.connector_step._resolve_connector_instance",
            new=no_connector,
        ),
    ):
        res_unavail = await dispatch(
            operator=_operator(),
            connector_id="k8s-1.x",
            op_id="k8s.secret.delete",
            target=target,
            params=params,
            preview_hash=preview["preview_hash"],
            _approved=False,
        )
    assert res_unavail.status == "denied", res_unavail
    assert res_unavail.extras["error_code"] == "blast_radius_required"
    assert "no_connector_registered" in (res_unavail.error or "")
    reset_dispatcher_caches()
    clear_registry()


@pytest.mark.asyncio
async def test_bind9_record_add_ssh_error_in_park_check_fails_soft(
    seeded_bind9_target: TargetORM,
) -> None:
    """An SSH outage during the park check lets the call park instead of crashing."""
    with patch.object(
        _FakeBind9Connector,
        "_run_command",
        new=AsyncMock(side_effect=RuntimeError("ssh unreachable")),
    ):
        res = await dispatch(
            operator=_operator(kind=PrincipalKind.AGENT),
            connector_id="bind9-ssh-9.x",
            op_id="bind9.record.add",
            target=seeded_bind9_target,
            params={"fqdn": "web.corp.example.test", "ip": "203.0.113.10"},
            _approved=False,
        )
    assert res.status == "awaiting_approval", res
