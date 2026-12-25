# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the VKS reads (``k8s.vks.*``) on the Kubernetes connector.

The real ``kubernetes_asyncio`` API classes run here. Only the network call
(``ApiClient.call_api``) is replaced, by :class:`_FakeSupervisor`, so the
tests see the real paths, the paging and the label selector. The objects are
written by hand from the vendor's API reference, with made-up names.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote
from uuid import UUID, uuid4

import jsonschema
import pytest
from aiohttp import web
from kubernetes_asyncio import client

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.kubernetes import KUBERNETES_OPS, KubernetesConnector
from meho_backplane.connectors.kubernetes._vks_api import (
    VKS_KINDS,
    VksAnswerError,
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes._wire_span import instrument_api_client
from meho_backplane.connectors.kubernetes.ops_vks import OPS, VksClusterNotFoundError
from meho_backplane.connectors.kubernetes.redaction import (
    LAST_APPLIED_ANNOTATION,
    REDACTED_PREFIX,
)
from meho_backplane.flight_recorder import capture
from meho_backplane.settings import get_settings

_CONNECTOR = "meho_backplane.connectors.kubernetes.connector"
_CAPI = "cluster.x-k8s.io"
_TANZU = "run.tanzu.vmware.com/v1alpha3"
_RELEASES = "kubernetes.vmware.com/v1alpha1"
_CAPI_PLURALS = ("clusters", "machines", "machinedeployments", "clusterclasses")
_SHARED = "vmware-system-vks-public"
_MADE_UP_SECRET = "made-up-proxy-password"
_TENANT = UUID(int=1)

#: What each kind of Supervisor serves.
_OLD = {
    f"{_CAPI}/v1beta1": _CAPI_PLURALS,
    _TANZU: ("tanzukubernetesclusters", "tanzukubernetesreleases"),
}
_BOTH = {
    f"{_CAPI}/v1beta1": _CAPI_PLURALS,
    f"{_CAPI}/v1beta2": _CAPI_PLURALS,
    _TANZU: ("tanzukubernetesclusters", "tanzukubernetesreleases"),
    _RELEASES: ("kubernetesreleases",),
}
_NEW = {f"{_CAPI}/v1beta2": _CAPI_PLURALS, _RELEASES: ("kubernetesreleases",)}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _FakeSupervisor(client.ApiClient):
    """An API client whose requests are answered from *objects* in this process."""

    def __init__(
        self,
        served: dict[str, tuple[str, ...]],
        objects: dict[str, list[dict[str, Any]]] | None = None,
        *,
        page_size: int = 500,
        errors: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(configuration=client.Configuration(host="https://supervisor.test"))
        self.served = served
        self.objects = objects or {}
        self.page_size = page_size
        self.errors = errors or {}
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def call_api(self, resource_path: str, method: str, *args: Any, **kwargs: Any) -> Any:
        assert method == "GET", "a read must not change anything"
        path_params, query_params = args[0], args[1]
        path = resource_path.format(**path_params)
        query = dict(query_params)
        self.requests.append((path, query))
        body: Any = None
        for part, error in self.errors.items():
            if part in path:
                if isinstance(error, Exception):
                    raise error
                body = error
                break
        else:
            body = self._answer(path, query)
        wanted = kwargs["response_types_map"][200]
        if wanted == "object":
            return body
        return self.deserialize(SimpleNamespace(data=json.dumps(body)), wanted)

    def _answer(self, path: str, query: dict[str, Any]) -> Any:
        if path == "/apis/":
            groups: dict[str, list[str]] = {}
            for group_version in self.served:
                group, version = group_version.split("/")
                groups.setdefault(group, []).append(version)
            return {
                "groups": [
                    {
                        "name": group,
                        "versions": [
                            {"groupVersion": f"{group}/{v}", "version": v} for v in versions
                        ],
                    }
                    for group, versions in groups.items()
                ]
            }
        _, _, group, version, *rest = path.split("/")
        plurals = self.served.get(f"{group}/{version}")
        if plurals is None:
            raise client.ApiException(status=404, reason="Not Found")
        if not rest or rest == [""]:
            return {
                "groupVersion": f"{group}/{version}",
                "resources": [
                    {
                        "name": plural,
                        "singularName": "",
                        "namespaced": True,
                        "kind": "K",
                        "verbs": ["get", "list"],
                    }
                    for plural in plurals
                ],
            }
        namespace = None
        if rest[0] == "namespaces":
            namespace, rest = rest[1], rest[2:]
        if rest[0] not in plurals:
            raise client.ApiException(status=404, reason="Not Found")
        found = [
            item
            for item in self.objects.get(rest[0], [])
            if namespace is None or item["metadata"].get("namespace") == namespace
        ]
        if len(rest) == 2:
            for item in found:
                if item["metadata"]["name"] == rest[1]:
                    return item
            raise client.ApiException(status=404, reason="Not Found")
        if "labelSelector" in query:
            key, value = query["labelSelector"].split("=")
            found = [i for i in found if i["metadata"].get("labels", {}).get(key) == value]
        start = int(query.get("continue", 0))
        end = start + min(self.page_size, query["limit"])
        more = {"continue": str(end)} if end < len(found) else {}
        return {"items": found[start:end], "metadata": more}


@dataclass
class _Target:
    name: str = "supervisor-test"
    host: str = "supervisor.test.invalid"
    port: int | None = 6443
    secret_ref: str = "k8s/supervisor-test"
    id: object = field(default_factory=uuid4)
    tenant_id: object = field(default_factory=lambda: _TENANT)


def _operator(tenant: UUID = _TENANT) -> Operator:
    return Operator(
        sub=f"op-{tenant.int}",
        name="VKS Test Operator",
        email=None,
        raw_jwt=f"jwt-{tenant.int}",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
    )


async def _run(api: _FakeSupervisor, op_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run one operation, and check its answer against its own response schema."""
    op = next(op for op in OPS if op.op_id == op_id)
    jsonschema.validate(params, op.parameter_schema)
    connector = KubernetesConnector()
    with patch.object(connector, "_get_api_client", AsyncMock(return_value=api)):
        answer: dict[str, Any] = await getattr(connector, op.handler_attr)(
            _operator(), _Target(), params
        )
    jsonschema.validate(answer, op.response_schema)
    return answer


def _condition(name: str, status: str = "True", **more: str) -> dict[str, str]:
    return {"type": name, "status": status, "lastTransitionTime": "2026-12-01T10:00:00Z", **more}


def _cluster(
    name: str = "demo-a",
    namespace: str = "team-a",
    *,
    conditions: list[dict[str, str]] | None = None,
    v1beta1: bool = False,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    class_ref = (
        {"class": "builtin-generic-v3.4.0"}
        if v1beta1
        else {"classRef": {"name": "builtin-generic-v3.6.0", "namespace": _SHARED}}
    )
    summary = "Ready" if v1beta1 else "Available"
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "creationTimestamp": "2026-12-01T09:00:00Z",
        },
        "spec": {
            "topology": {
                **class_ref,
                "version": "v1.34.1+vmware.1",
                "controlPlane": {
                    "replicas": 3,
                    "variables": {"overrides": [{"name": "vmClass", "value": "large"}]},
                },
                "variables": [
                    {"name": "vmClass", "value": "medium"},
                    {"name": "storageClass", "value": "gold"},
                    {"name": "proxy", "value": {"password": _MADE_UP_SECRET}},
                ],
                "workers": {
                    "machineDeployments": [
                        {"name": "pool-1", "class": "node-pool", "replicas": 2},
                        {
                            "name": "pool-2",
                            "class": "node-pool",
                            "replicas": 1,
                            "variables": {"overrides": [{"name": "vmClass", "value": "gpu"}]},
                        },
                    ]
                },
            }
        },
        "status": {
            "phase": "Provisioned",
            "conditions": conditions if conditions is not None else [_condition(summary)],
            **(status or {}),
        },
    }


def _deployment(
    pool: str, ready: int | None, wanted: int = 2, *, cluster: str = "demo-a", ns: str = "team-a"
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": f"{cluster}-{pool}-x1",
            "namespace": ns,
            "labels": {
                "cluster.x-k8s.io/cluster-name": cluster,
                "topology.cluster.x-k8s.io/deployment-name": pool,
            },
        },
        "spec": {"clusterName": cluster, "replicas": wanted},
        # The API leaves readyReplicas out when it is zero.
        "status": {"phase": "Running", **({} if ready is None else {"readyReplicas": ready})},
    }


_ALL_READY = [_deployment("pool-1", 2), _deployment("pool-2", 1, 1)]


def _machine(name: str, *, cluster: str = "demo-a", ok: bool = True, **more: Any) -> dict[str, Any]:
    ready = _condition("Ready") if ok else _condition("Ready", "False", reason="NodeNotReady")
    return {
        "metadata": {
            "name": name,
            "namespace": "team-a",
            "labels": {
                "cluster.x-k8s.io/cluster-name": cluster,
                "topology.cluster.x-k8s.io/deployment-name": "pool-1",
            },
        },
        "spec": {"clusterName": cluster, "version": "v1.34.1", "providerID": f"vsphere://{name}"},
        "status": {
            "phase": "Running",
            "nodeRef": {"name": name},
            "addresses": [
                {"type": "ExternalIP", "address": "203.0.113.7"},
                {"type": "InternalIP", "address": "192.0.2.7"},
            ],
            "conditions": [ready],
            **more,
        },
    }


def _tanzu_cluster(name: str = "demo-old") -> dict[str, Any]:
    return {
        "metadata": {"name": name, "namespace": "team-a"},
        "spec": {
            "topology": {
                "controlPlane": {
                    "replicas": 1,
                    "vmClass": "small",
                    "storageClass": "gold",
                    "tkr": {"reference": {"name": "v1.32.0---vmware.1"}},
                },
                "nodePools": [
                    {"name": "np-1", "vmClass": "medium", "storageClass": "gold", "replicas": 2}
                ],
            }
        },
        "status": {
            "conditions": [_condition("Ready"), _condition("UpdatesAvailable", "False")],
        },
    }


# ---------------------------------------------------------------------------
# Registration and the vendor kinds
# ---------------------------------------------------------------------------


def test_every_operation_is_a_safe_read_in_the_vks_group() -> None:
    assert {op.op_id for op in OPS} == {
        "k8s.vks.cluster.list",
        "k8s.vks.cluster.info",
        "k8s.vks.machine.list",
        "k8s.vks.release.list",
        "k8s.vks.cluster_class.list",
    }
    registered = {op.op_id: op for op in KUBERNETES_OPS}
    for op in OPS:
        assert registered[op.op_id] is op
        assert (op.group_key, op.safety_level, op.requires_approval) == ("vks", "safe", False)


def test_vendor_kinds_are_the_ones_in_the_vendor_reference() -> None:
    """Pinned by hand from the vendor's API reference (VKS 3.4.1 and 3.8.0).

    https://developer.broadcom.com/xapis/vmware-vsphere-kubernetes-service/latest/api-docs.html
    """
    both = ("v1beta2", "v1beta1")
    assert {(k.kind, k.group, k.versions, k.plural) for k in VKS_KINDS} == {
        ("Cluster", "cluster.x-k8s.io", both, "clusters"),
        ("Machine", "cluster.x-k8s.io", both, "machines"),
        ("MachineDeployment", "cluster.x-k8s.io", both, "machinedeployments"),
        ("ClusterClass", "cluster.x-k8s.io", both, "clusterclasses"),
        (
            "TanzuKubernetesCluster",
            "run.tanzu.vmware.com",
            ("v1alpha3",),
            "tanzukubernetesclusters",
        ),
        (
            "TanzuKubernetesRelease",
            "run.tanzu.vmware.com",
            ("v1alpha3",),
            "tanzukubernetesreleases",
        ),
        ("KubernetesRelease", "kubernetes.vmware.com", ("v1alpha1",), "kubernetesreleases"),
    }


# ---------------------------------------------------------------------------
# k8s.vks.cluster.list
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("served", "version"), [(_OLD, "v1beta1"), (_BOTH, "v1beta2"), (_NEW, "v1beta2")]
)
async def test_cluster_list_reads_the_newest_served_version(
    served: dict[str, tuple[str, ...]], version: str
) -> None:
    old = version == "v1beta1"
    api = _FakeSupervisor(
        served, {"clusters": [_cluster(v1beta1=old)], "machinedeployments": _ALL_READY}
    )
    answer = await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})
    assert answer["total"] == 1
    row = answer["rows"][0]
    assert row["api_version"] == f"cluster.x-k8s.io/{version}"
    assert row["cluster_class"] == ("builtin-generic-v3.4.0" if old else "builtin-generic-v3.6.0")
    assert row["health"] == "healthy"
    assert (row["workers_wanted"], row["workers_ready"]) == (3, 3)
    assert row["control_plane_nodes_wanted"] == 3
    assert row["made_with"] == "Cluster"


async def test_cluster_list_ignores_the_build_time_ready_flag() -> None:
    """``controlPlaneReady`` stays true for ever, so a dead control plane must not use it."""
    cluster = _cluster(
        v1beta1=True,
        conditions=[
            _condition("Ready", "False", reason="NoQuorum", message="etcd has no leader"),
            _condition("ControlPlaneReady", "False", reason="NoQuorum"),
        ],
        status={"controlPlaneReady": True, "infrastructureReady": True},
    )
    api = _FakeSupervisor(_OLD, {"clusters": [cluster], "machinedeployments": _ALL_READY})
    row = (await _run(api, "k8s.vks.cluster.list", {"namespace": "team-a"}))["rows"][0]
    assert row["control_plane_ready"] is False
    assert row["health"] == "unhealthy"
    assert row["failing_conditions"] == ["Ready", "ControlPlaneReady"]
    assert (row["failure_reason"], row["failure_message"]) == ("NoQuorum", "etcd has no leader")


@pytest.mark.parametrize(
    ("conditions", "ready", "health"),
    [
        # False is the normal state of these, so the cluster is healthy.
        ([_condition("Available"), _condition("Paused", "False")], 2, "healthy"),
        ([_condition("Available"), _condition("ScalingUp", "False")], 2, "healthy"),
        ([_condition("Available"), _condition("WorkersAvailable", "False")], 2, "degraded"),
        ([_condition("Available"), _condition("WorkersAvailable", "Unknown")], 2, "degraded"),
        ([_condition("Available")], None, "degraded"),
        ([_condition("Available", "Unknown")], 2, "unknown"),
        ([_condition("InfrastructureReady")], 2, "unknown"),
        ([], 2, "unknown"),
    ],
)
async def test_cluster_health(
    conditions: list[dict[str, str]], ready: int | None, health: str
) -> None:
    api = _FakeSupervisor(
        _NEW,
        {
            "clusters": [_cluster(conditions=conditions)],
            "machinedeployments": [_deployment("pool-1", ready), _deployment("pool-2", 1, 1)],
        },
    )
    row = (await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True}))["rows"][0]
    assert row["health"] == health


async def test_cluster_list_reads_every_page() -> None:
    clusters = [_cluster(f"demo-{number}") for number in range(5)]
    api = _FakeSupervisor(_NEW, {"clusters": clusters}, page_size=2)
    answer = await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})
    assert [row["name"] for row in answer["rows"]] == [f"demo-{number}" for number in range(5)]
    tokens = [query.get("continue") for path, query in api.requests if path.endswith("/clusters")]
    assert tokens == [None, "2", "4"]


async def test_cluster_list_one_row_for_a_cluster_with_both_kinds() -> None:
    api = _FakeSupervisor(
        _BOTH,
        {
            "clusters": [_cluster("demo-a"), _cluster("demo-old")],
            "tanzukubernetesclusters": [_tanzu_cluster("demo-old"), _tanzu_cluster("demo-only")],
        },
    )
    rows = (await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True}))["rows"]
    assert [(row["name"], row["made_with"]) for row in rows] == [
        ("demo-a", "Cluster"),
        ("demo-old", "TanzuKubernetesCluster"),
        ("demo-only", "TanzuKubernetesCluster"),
    ]
    only = rows[2]
    # It does not say how many workers are ready, so the answer must not claim a number.
    assert (only["workers_wanted"], only["workers_ready"]) == (2, None)
    assert only["health"] == "healthy"
    assert only["kubernetes_version"] == "v1.32.0---vmware.1"


async def test_cluster_list_one_namespace_keeps_same_named_clusters_apart() -> None:
    api = _FakeSupervisor(
        _NEW,
        {
            "clusters": [_cluster("demo-a", "team-a"), _cluster("demo-a", "team-b")],
            "machinedeployments": [*_ALL_READY, _deployment("pool-1", 0, ns="team-b")],
        },
    )
    one = await _run(api, "k8s.vks.cluster.list", {"namespace": "team-b"})
    assert [row["namespace"] for row in one["rows"]] == ["team-b"]
    both = await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})
    assert [(row["namespace"], row["workers_ready"]) for row in both["rows"]] == [
        ("team-a", 3),
        ("team-b", 0),
    ]


async def test_cluster_list_empty_and_broken_objects() -> None:
    assert await _run(_FakeSupervisor(_NEW), "k8s.vks.cluster.list", {"all_namespaces": True}) == {
        "rows": [],
        "total": 0,
    }
    broken = {
        "metadata": {"name": "demo-x", "namespace": "team-a"},
        "spec": {"topology": "not-an-object"},
        "status": {"conditions": [None, "text", {"type": "Available", "status": 1}], "phase": 7},
    }
    api = _FakeSupervisor(_NEW, {"clusters": [broken]})
    row = (await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True}))["rows"][0]
    assert (row["health"], row["phase"], row["control_plane_ready"]) == ("unknown", None, None)


# ---------------------------------------------------------------------------
# Errors never read as "there are none"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op_id", [op.op_id for op in OPS])
async def test_a_cluster_that_is_not_a_supervisor_gets_a_clear_error(op_id: str) -> None:
    api = _FakeSupervisor({"apps/v1": ("deployments",)})
    params: dict[str, dict[str, Any]] = {
        "k8s.vks.cluster.list": {"all_namespaces": True},
        "k8s.vks.release.list": {},
        "k8s.vks.cluster_class.list": {"namespace": "team-a"},
    }
    with pytest.raises(VksNotServedError, match="Supervisor"):
        await _run(api, op_id, params.get(op_id, {"cluster_name": "demo-a", "namespace": "team-a"}))


@pytest.mark.parametrize(
    "part",
    [
        "/apis/",
        "cluster.x-k8s.io/v1beta2",
        "/clusters",
        "/tanzukubernetesclusters",
        "/machinedeployments",
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        client.ApiException(status=403, reason="Forbidden"),
        client.ApiException(status=404, reason="Not Found"),
        client.ApiException(status=503, reason="Service Unavailable"),
        TimeoutError(),
    ],
    ids=["403", "404", "503", "timeout"],
)
async def test_cluster_list_passes_every_error_on(part: str, error: Exception) -> None:
    api = _FakeSupervisor(_BOTH, {"clusters": [_cluster()]}, errors={part: error})
    with pytest.raises(type(error)):
        await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})


@pytest.mark.parametrize(
    "answer",
    [
        "<html>",
        None,
        {},
        {"items": None},
        {"items": ["text"]},
        {"items": [{"metadata": "text"}]},
        {"items": [{"metadata": {"name": ["demo-a"]}}]},
        {"items": [], "metadata": "text"},
        {"items": [], "metadata": ["continue"]},
        {"items": [], "metadata": {"continue": ["2"]}},
        {"items": [], "metadata": {"continue": {"token": "2"}}},
        {"items": [], "metadata": {"continue": 0}},
    ],
    ids=[
        "text",
        "nothing",
        "no-items",
        "null-items",
        "text-items",
        "text-metadata",
        "list-name",
        "text-list-metadata",
        "list-list-metadata",
        "list-token",
        "object-token",
        "number-token",
    ],
)
async def test_a_list_that_is_not_a_list_is_an_error(answer: Any) -> None:
    api = _FakeSupervisor(_NEW, errors={"/clusters": answer})
    with pytest.raises(VksAnswerError):
        await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})


async def test_a_page_that_repeats_is_an_error() -> None:
    page = {"items": [_cluster()], "metadata": {"continue": "same"}}
    api = _FakeSupervisor(_NEW, errors={"/clusters": page})
    with pytest.raises(VksAnswerError, match="twice"):
        await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})


async def test_a_list_that_never_ends_is_an_error_and_not_a_cut_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meho_backplane.connectors.kubernetes._vks_api._MAX_PAGES", 3)
    fits = _FakeSupervisor(_NEW, {"clusters": [_cluster(f"c-{n}") for n in range(3)]}, page_size=1)
    assert (await _run(fits, "k8s.vks.cluster.list", {"all_namespaces": True}))["total"] == 3
    api = _FakeSupervisor(_NEW, {"clusters": [_cluster(f"c-{n}") for n in range(4)]}, page_size=1)
    with pytest.raises(VksAnswerError, match="3 pages"):
        await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})
    assert len([path for path, _ in api.requests if path.endswith("/clusters")]) == 3


@pytest.mark.parametrize(
    ("part", "answer"),
    [
        ("/apis/", {"groups": None}),
        ("/apis/", {}),
        ("/apis/", {"groups": [{"name": _CAPI, "versions": None}]}),
        ("/apis/cluster.x-k8s.io/v1beta2/", {"groupVersion": f"{_CAPI}/v1beta2"}),
        (
            "/apis/cluster.x-k8s.io/v1beta2/",
            {"groupVersion": f"{_CAPI}/v1beta2", "resources": None},
        ),
    ],
)
async def test_a_broken_list_of_served_kinds_does_not_read_as_not_served(
    part: str, answer: dict[str, Any]
) -> None:
    api = _FakeSupervisor(_NEW, errors={part: answer})
    with pytest.raises(VksAnswerError, match="no valid list"):
        await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True})


async def test_wrong_types_inside_an_object_do_not_break_the_list() -> None:
    odd = _cluster(conditions=[_condition("Available"), {"status": "False", "reason": "NoType"}])
    odd["status"]["conditions"].append({"type": ["list"], "status": "False"})
    odd["spec"]["topology"]["workers"]["machineDeployments"] = [{"name": ["list"], "replicas": 1}]
    deployment = _deployment("pool-1", 1, 1)
    deployment["metadata"]["labels"]["topology.cluster.x-k8s.io/deployment-name"] = ["list"]
    broken = {"metadata": {"name": "x", "namespace": ["list"]}, "spec": "text"}
    api = _FakeSupervisor(_NEW, {"clusters": [odd], "machinedeployments": [deployment, broken]})
    row = (await _run(api, "k8s.vks.cluster.list", {"all_namespaces": True}))["rows"][0]
    # The conditions without a usable name still count as a fault, but give no made-up name.
    assert (row["health"], row["failing_conditions"]) == ("degraded", [])
    assert row["failure_reason"] == "NoType"


# ---------------------------------------------------------------------------
# k8s.vks.cluster.info and k8s.vks.machine.list
# ---------------------------------------------------------------------------

_ONE = {"cluster_name": "demo-a", "namespace": "team-a"}


async def test_cluster_info_shows_pools_classes_and_machines() -> None:
    api = _FakeSupervisor(
        _NEW,
        {
            "clusters": [_cluster()],
            "machinedeployments": [_deployment("pool-1", 2)],
            "machines": [_machine("m-1"), _machine("m-2", ok=False), _machine("x", cluster="b")],
        },
    )
    info = await _run(api, "k8s.vks.cluster.info", _ONE)
    assert (info["control_plane_vm_class"], info["control_plane_storage_class"]) == (
        "large",
        "gold",
    )
    pools = {pool["name"]: pool for pool in info["node_pools"]}
    assert (pools["pool-1"]["vm_class"], pools["pool-1"]["nodes_ready"]) == ("medium", 2)
    # pool-2 has its own VM class and no MachineDeployment yet: no node is ready.
    assert (pools["pool-2"]["vm_class"], pools["pool-2"]["nodes_ready"]) == ("gpu", 0)
    assert info["health"] == "degraded"
    assert [machine["name"] for machine in info["machines"]] == ["m-2", "m-1"]
    assert info["conditions"][0]["type"] == "Available"
    assert _MADE_UP_SECRET not in json.dumps(info)


async def test_cluster_info_of_an_older_cluster() -> None:
    api = _FakeSupervisor(_OLD, {"tanzukubernetesclusters": [_tanzu_cluster()]})
    info = await _run(
        api, "k8s.vks.cluster.info", {"cluster_name": "demo-old", "namespace": "team-a"}
    )
    assert info["made_with"] == "TanzuKubernetesCluster"
    assert info["control_plane_vm_class"] == "small"
    assert [(p["name"], p["vm_class"], p["nodes_ready"]) for p in info["node_pools"]] == [
        ("np-1", "medium", None)
    ]


async def test_cluster_info_says_when_it_cuts_the_machines() -> None:
    machines = [_machine(f"m-{number}") for number in range(60)]
    machines.append(_machine("m-broken", ok=False))
    api = _FakeSupervisor(_NEW, {"clusters": [_cluster()], "machines": machines})
    info = await _run(api, "k8s.vks.cluster.info", _ONE)
    assert (len(info["machines"]), info["machines_total"]) == (50, 61)
    assert info["machines_truncated"] is True
    assert info["machines"][0]["name"] == "m-broken"


@pytest.mark.parametrize("op_id", ["k8s.vks.cluster.info", "k8s.vks.machine.list"])
async def test_an_unknown_cluster_is_an_error_and_not_an_empty_answer(op_id: str) -> None:
    api = _FakeSupervisor(_BOTH, {"clusters": [_cluster("demo-a", "team-b")]})
    with pytest.raises(VksClusterNotFoundError, match="demo-a"):
        await _run(api, op_id, _ONE)


async def test_cluster_info_passes_a_refused_read_on() -> None:
    refused = client.ApiException(status=403, reason="Forbidden")
    api = _FakeSupervisor(_NEW, {"clusters": [_cluster()]}, errors={"/clusters/demo-a": refused})
    with pytest.raises(client.ApiException):
        await _run(api, "k8s.vks.cluster.info", _ONE)


async def test_machine_list_rows() -> None:
    control_plane = _machine("cp-1")
    control_plane["metadata"]["labels"] = {
        "cluster.x-k8s.io/cluster-name": "demo-a",
        "cluster.x-k8s.io/control-plane": "",
    }
    failed = _machine(
        "m-2",
        ok=False,
        deprecated={"v1beta1": {"failureReason": "CreateError", "failureMessage": "no capacity"}},
        addresses=[],
        nodeRef=None,
    )
    api = _FakeSupervisor(_NEW, {"clusters": [_cluster()], "machines": [control_plane, failed]})
    rows = (await _run(api, "k8s.vks.machine.list", _ONE))["rows"]
    assert (rows[0]["role"], rows[0]["node_pool"], rows[0]["ready"]) == (
        "control-plane",
        None,
        True,
    )
    assert (rows[0]["ip_address"], rows[0]["provider_id"]) == ("192.0.2.7", "vsphere://cp-1")
    assert (rows[1]["role"], rows[1]["node_pool"], rows[1]["ready"]) == ("worker", "pool-1", False)
    assert (rows[1]["failure_reason"], rows[1]["failure_message"]) == ("CreateError", "no capacity")
    assert (rows[1]["ip_address"], rows[1]["node_name"]) == (None, None)
    selectors = [q["labelSelector"] for path, q in api.requests if path.endswith("/machines")]
    assert selectors == ["cluster.x-k8s.io/cluster-name=demo-a"]


async def test_machine_list_of_a_cluster_without_machines_is_empty() -> None:
    api = _FakeSupervisor(_NEW, {"clusters": [_cluster()]})
    assert await _run(api, "k8s.vks.machine.list", _ONE) == {"rows": [], "total": 0}


_ALL_PARAMS: dict[str, dict[str, Any]] = {
    "k8s.vks.cluster.list": {"namespace": "team-a"},
    "k8s.vks.cluster.info": _ONE,
    "k8s.vks.machine.list": _ONE,
    "k8s.vks.cluster_class.list": {"namespace": "team-a"},
}
_NAME_FIELDS = [(op_id, name) for op_id, params in _ALL_PARAMS.items() for name in params]
_BAD_NAMES = [
    "",
    "a,b=c",
    "a=b",
    "../x",
    "..",
    "a/b",
    "a\\b",
    "a%2fb",
    "a%2eb",
    "a%252fb",
    "a\r\nb",
    "a\x00",
    "A",
    "-a",
]


@pytest.mark.parametrize("name", [*_BAD_NAMES, "a" * 64, None, 7])
@pytest.mark.parametrize(("op_id", "field_name"), _NAME_FIELDS)
def test_a_name_that_could_change_the_request_is_refused(
    op_id: str, field_name: str, name: Any
) -> None:
    op = next(op for op in OPS if op.op_id == op_id)
    jsonschema.validate(_ALL_PARAMS[op_id], op.parameter_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**_ALL_PARAMS[op_id], field_name: name}, op.parameter_schema)


# A Python pattern lets one line break at the end through, so the handler checks too.
@pytest.mark.parametrize("name", [*_BAD_NAMES, "a..b/", "a\n", "a" * 254])
@pytest.mark.parametrize(("op_id", "field_name"), _NAME_FIELDS)
async def test_the_handler_itself_sends_no_request_with_a_bad_name(
    op_id: str, field_name: str, name: str
) -> None:
    api = _FakeSupervisor(_BOTH, {"clusters": [_cluster()]})
    op = next(op for op in OPS if op.op_id == op_id)
    connector = KubernetesConnector()
    with (
        patch.object(connector, "_get_api_client", AsyncMock(return_value=api)),
        pytest.raises(VksNameError, match="no request"),
    ):
        await getattr(connector, op.handler_attr)(
            _operator(), _Target(), {**_ALL_PARAMS[op_id], field_name: name}
        )
    # Only "what do you serve" was asked: nothing about a namespace or an object.
    assert not [path for path, _ in api.requests if "/namespaces/" in path]


# ---------------------------------------------------------------------------
# k8s.vks.release.list and k8s.vks.cluster_class.list
# ---------------------------------------------------------------------------


def _release(name: str, *conditions: dict[str, str], legacy: bool = False) -> dict[str, Any]:
    labels = {"run.tanzu.vmware.com/legacy-tkr": ""} if legacy else {}
    return {
        "metadata": {"name": name, "labels": labels},
        "spec": {"version": f"{name}+vmware.1", "kubernetes": {"version": name}},
        "status": {"conditions": list(conditions)},
    }


async def test_release_list_joins_both_kinds() -> None:
    usable = (_condition("Ready"), _condition("Compatible"))
    blocked = _condition("Compatible", "False", reason="TooNew", message="update the Supervisor")
    api = _FakeSupervisor(
        _BOTH,
        {
            "kubernetesreleases": [_release("v1.34.1", *usable)],
            "tanzukubernetesreleases": [
                _release("v1.34.1", *usable),
                _release("v1.35.0", _condition("Ready"), blocked),
                _release("v1.23.8", legacy=True),
            ],
        },
    )
    rows = (await _run(api, "k8s.vks.release.list", {}))["rows"]
    assert [(r["name"], r["kind"], r["ready"], r["compatible"], r["legacy"]) for r in rows] == [
        ("v1.34.1", "KubernetesRelease", True, True, False),
        ("v1.35.0", "TanzuKubernetesRelease", True, False, False),
        ("v1.23.8", "TanzuKubernetesRelease", None, None, True),
    ]
    assert rows[1]["failure_message"] == "update the Supervisor"


async def test_cluster_class_list_reads_own_and_shared_namespace() -> None:
    def _class(name: str, namespace: str, **parts: Any) -> dict[str, Any]:
        return {"metadata": {"name": name, "namespace": namespace}, **parts}

    schema = {"openAPIV3Schema": {"type": "string", "default": _MADE_UP_SECRET}}
    api = _FakeSupervisor(
        _NEW,
        {
            "clusterclasses": [
                _class(
                    "own",
                    "team-a",
                    spec={"variables": [{"name": "vmClass", "required": True, "schema": schema}]},
                ),
                _class(
                    "builtin-generic-v3.6.0",
                    _SHARED,
                    spec={"workers": {"machineDeployments": [{"class": "node-pool"}]}},
                    status={
                        "variables": [
                            {
                                "name": "storageClass",
                                "definitions": [{"required": True, "schema": schema}],
                            }
                        ]
                    },
                ),
                _class("other", "team-b"),
            ]
        },
    )
    answer = await _run(api, "k8s.vks.cluster_class.list", {"namespace": "team-a"})
    assert [(row["name"], row["namespace"]) for row in answer["rows"]] == [
        ("own", "team-a"),
        ("builtin-generic-v3.6.0", _SHARED),
    ]
    assert answer["rows"][0]["variables"] == [
        {"name": "vmClass", "type": "string", "required": True}
    ]
    assert answer["rows"][1]["variables"][0]["name"] == "storageClass"
    assert answer["rows"][1]["worker_classes"] == ["node-pool"]
    assert _MADE_UP_SECRET not in json.dumps(answer)

    own = await _run(
        api, "k8s.vks.cluster_class.list", {"namespace": "team-a", "include_shared": False}
    )
    assert [row["name"] for row in own["rows"]] == ["own"]
    shared = await _run(api, "k8s.vks.cluster_class.list", {"namespace": _SHARED})
    assert shared["total"] == 1


async def test_a_refused_shared_namespace_is_an_error() -> None:
    refused = client.ApiException(status=403, reason="Forbidden")
    api = _FakeSupervisor(_NEW, errors={f"/namespaces/{_SHARED}/": refused})
    with pytest.raises(client.ApiException):
        await _run(api, "k8s.vks.cluster_class.list", {"namespace": "team-a"})


# ---------------------------------------------------------------------------
# The recorded trace
# ---------------------------------------------------------------------------


@pytest.fixture
def scope() -> Iterator[capture._CaptureScope]:
    """Record a trace, as the dispatcher does for a call."""
    recording = capture._CaptureScope(audit_id=uuid4(), tenant_id=_TENANT, target_id=None)
    context = capture._OpContext(
        op_id="k8s.vks.cluster.info",
        connector_id="kubernetes",
        impl_id="kubernetes-1",
        product="kubernetes",
        tags=(),
        body_paths=(),
        delete_shaped_patterns=(),
    )
    capture_token = capture._active_capture_var.set(recording)
    context_token = capture._op_context_var.set(context)
    try:
        yield recording
    finally:
        capture._op_context_var.reset(context_token)
        capture._active_capture_var.reset(capture_token)


def _with_manifest_annotation(obj: dict[str, Any]) -> dict[str, Any]:
    """*obj* as ``kubectl apply`` leaves it: the whole manifest is in an annotation."""
    annotations = {LAST_APPLIED_ANNOTATION: json.dumps(obj)}
    return {**obj, "metadata": {**obj["metadata"], "annotations": annotations}}


@pytest.fixture
async def recorded_client() -> AsyncIterator[client.ApiClient]:
    """The real client with trace recording, against a small HTTP server."""
    schema = {"openAPIV3Schema": {"type": "string", "default": _MADE_UP_SECRET}}
    cluster_class = {
        "metadata": {"name": "own", "namespace": "team-a"},
        "spec": {"variables": [{"name": "proxyPassword", "required": True, "schema": schema}]},
        "status": {
            "variables": [
                {"name": "proxyPassword", "definitions": [{"required": True, "schema": schema}]}
            ]
        },
    }
    tanzu = _tanzu_cluster("demo-a")
    tanzu["spec"]["settings"] = {"network": {"proxy": {"httpProxy": _MADE_UP_SECRET}}}
    supervisor = _FakeSupervisor(
        _BOTH,
        {
            "clusters": [_with_manifest_annotation(_cluster())],
            "clusterclasses": [_with_manifest_annotation(cluster_class)],
            "tanzukubernetesclusters": [_with_manifest_annotation(tanzu)],
        },
    )
    kinds = {kind.plural: kind.kind for kind in VKS_KINDS}
    async with _recorded(supervisor, kinds) as api:
        yield api


@asynccontextmanager
async def _recorded(
    supervisor: _FakeSupervisor, kinds: dict[str, str]
) -> AsyncIterator[client.ApiClient]:
    """The real client with trace recording. *kinds* gives the kind of each plural."""

    async def _handle(request: web.Request) -> web.Response:
        path = unquote(request.path)
        try:
            body = supervisor._answer(path, {**request.query, **_limit(request)})
        except client.ApiException as exc:
            return web.json_response({"kind": "Status", "code": exc.status}, status=exc.status)
        # The API server names the kind and the version on every answer.
        parts = path.split("/")
        for plural in set(parts) & set(kinds):
            about = {"apiVersion": "/".join(parts[2:4])}
            kind = kinds[plural]
            if "items" in body:
                items = [{**about, "kind": kind, **item} for item in body["items"]]
                body = {**about, "kind": f"{kind}List", **body, "items": items}
            else:
                body = {**about, "kind": kind, **body}
        return web.json_response(body)

    def _limit(request: web.Request) -> dict[str, int]:
        return {"limit": int(request.query["limit"])} if "limit" in request.query else {}

    app = web.Application()
    app.router.add_get("/{path:.*}", _handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    api = instrument_api_client(
        client.ApiClient(configuration=client.Configuration(host=f"http://127.0.0.1:{port}"))
    )
    try:
        yield api
    finally:
        await api.close()
        await supervisor.close()
        await runner.cleanup()


@pytest.mark.parametrize(("op_id", "params"), list(_ALL_PARAMS.items()))
async def test_the_trace_of_a_read_holds_no_secret(
    recorded_client: client.ApiClient,
    scope: capture._CaptureScope,
    op_id: str,
    params: dict[str, Any],
) -> None:
    op = next(op for op in OPS if op.op_id == op_id)
    connector = KubernetesConnector()
    with patch.object(connector, "_get_api_client", AsyncMock(return_value=recorded_client)):
        await getattr(connector, op.handler_attr)(_operator(), _Target(), params)
    recorded = json.dumps([dict(span.attributes) for span in scope.spans])
    assert _MADE_UP_SECRET not in recorded
    if op_id != "k8s.vks.machine.list":
        # The objects were recorded, with the values masked: not just left out.
        assert REDACTED_PREFIX in recorded
        assert LAST_APPLIED_ANNOTATION in recorded


# ---------------------------------------------------------------------------
# A second tenant
# ---------------------------------------------------------------------------


async def test_a_second_tenant_with_the_same_target_name_sees_only_its_own_clusters() -> None:
    supervisors = {
        str(number): _FakeSupervisor(_NEW, {"clusters": [_cluster(f"tenant-{number}")]})
        for number in (1, 2)
    }

    async def _loader(target: Any, operator: Operator) -> dict[str, Any]:
        assert target.tenant_id == operator.tenant_id
        return {"tenant": str(operator.tenant_id.int)}

    connector = KubernetesConnector(kubeconfig_loader=_loader)
    build = AsyncMock(side_effect=lambda config: supervisors[config["tenant"]])
    targets = {number: _Target(tenant_id=UUID(int=number)) for number in (1, 2)}
    with (
        patch(f"{_CONNECTOR}.new_passive_api_client", build),
        patch(f"{_CONNECTOR}.check_api_client_dials", AsyncMock()),
    ):
        for number in (1, 2, 1):
            answer = await connector.k8s_vks_cluster_list(
                _operator(UUID(int=number)), targets[number], {"all_namespaces": True}
            )
            assert [row["name"] for row in answer["rows"]] == [f"tenant-{number}"]
    assert build.await_count == 2
