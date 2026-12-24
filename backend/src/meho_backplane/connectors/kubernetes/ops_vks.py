# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""VKS reads on a Supervisor: clusters, machines, releases, cluster classes.

``k8s.vks.cluster.list``, ``k8s.vks.cluster.info``, ``k8s.vks.machine.list``,
``k8s.vks.release.list`` and ``k8s.vks.cluster_class.list``. All are safe
reads in the ``vks`` group. They run against a vSphere Supervisor, or a
standalone TKG management cluster, which holds the same objects.

:mod:`_vks_api` finds the served API versions and reads every page,
:mod:`_vks_rows` makes the rows, :mod:`_vks_schemas` holds the schemas.

A cluster made with the older ``TanzuKubernetesCluster`` kind can also have
a ``Cluster`` object with the same name. It is one cluster, so it gives one
row, read from the ``Cluster`` object, with ``made_with`` set to the older
kind.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from meho_backplane.connectors.kubernetes import _vks_schemas as schemas
from meho_backplane.connectors.kubernetes._vks_api import (
    CLUSTER,
    CLUSTER_CLASS,
    KUBERNETES_RELEASE,
    MACHINE,
    MACHINE_DEPLOYMENT,
    TANZU_CLUSTER,
    TANZU_RELEASE,
    VksApi,
)
from meho_backplane.connectors.kubernetes._vks_rows import (
    CLUSTER_NAME_LABEL,
    cluster_class_row,
    cluster_row,
    condition_rows,
    control_plane_classes,
    machine_row,
    node_pool_rows,
    release_row,
    tanzu_cluster_row,
    tanzu_node_pool_rows,
)
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.operations import register_untrusted_text_fields

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = [
    "OPS",
    "SHARED_CLASS_NAMESPACE",
    "VKS_INFO_MAX_MACHINES",
    "VksClusterNotFoundError",
    "k8s_vks_cluster_class_list",
    "k8s_vks_cluster_info",
    "k8s_vks_cluster_list",
    "k8s_vks_machine_list",
    "k8s_vks_release_list",
]

#: Most machines ``k8s.vks.cluster.info`` returns. ``k8s.vks.machine.list`` returns all.
VKS_INFO_MAX_MACHINES = 50

#: Where VKS 3.4 and newer keep the cluster classes that every namespace can use.
SHARED_CLASS_NAMESPACE = "vmware-system-vks-public"


class VksClusterNotFoundError(LookupError):
    """No VKS cluster has this name in this namespace."""


def _answer(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"rows": rows, "total": len(rows)}


def _key(obj: dict[str, Any]) -> tuple[Any, Any]:
    metadata = obj.get("metadata") or {}
    return metadata.get("namespace"), metadata.get("name")


def _owner(obj: dict[str, Any]) -> tuple[Any, Any]:
    """Namespace and name of the cluster a machine or a MachineDeployment belongs to."""
    return _key(obj)[0], (obj.get("spec") or {}).get("clusterName")


async def _objects_of_cluster(
    api: VksApi, kind: Any, *, namespace: str, cluster_name: str
) -> list[dict[str, Any]]:
    found = await api.list_all(
        kind, namespace=namespace, label_selector=f"{CLUSTER_NAME_LABEL}={cluster_name}"
    )
    return [item for item in found if _owner(item) == (namespace, cluster_name)]


async def _api(
    connector: KubernetesConnector, target: KubernetesTargetLike, operator: Operator
) -> VksApi:
    return VksApi(await connector._get_api_client(target, operator))


async def k8s_vks_cluster_list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.vks.cluster.list``."""
    namespace: str | None = params.get("namespace")
    api = await _api(connector, target, operator)
    await api.require(CLUSTER, TANZU_CLUSTER)
    clusters = await api.list_all(CLUSTER, namespace=namespace)
    tanzu = {_key(item): item for item in await api.list_all(TANZU_CLUSTER, namespace=namespace)}
    deployments: dict[tuple[Any, Any], list[dict[str, Any]]] = defaultdict(list)
    for item in await api.list_all(MACHINE_DEPLOYMENT, namespace=namespace):
        deployments[_owner(item)].append(item)
    rows = [
        cluster_row(
            cluster,
            deployments[_key(cluster)],
            made_with=(TANZU_CLUSTER if _key(cluster) in tanzu else CLUSTER).kind,
        )
        for cluster in clusters
    ]
    have_cluster = {_key(cluster) for cluster in clusters}
    rows += [tanzu_cluster_row(item) for key, item in tanzu.items() if key not in have_cluster]
    return _answer(rows)


async def k8s_vks_cluster_info(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.vks.cluster.info``."""
    name: str = params["cluster_name"]
    namespace: str = params["namespace"]
    api = await _api(connector, target, operator)
    await api.require(CLUSTER, TANZU_CLUSTER)
    cluster = await api.get(CLUSTER, namespace=namespace, name=name)
    tanzu = await api.get(TANZU_CLUSTER, namespace=namespace, name=name)
    source = cluster if cluster is not None else tanzu
    if source is None:
        raise VksClusterNotFoundError(
            f"No VKS cluster {name!r} in namespace {namespace!r}. "
            "k8s.vks.cluster.list shows the clusters."
        )
    if cluster is not None:
        deployments = await _objects_of_cluster(
            api, MACHINE_DEPLOYMENT, namespace=namespace, cluster_name=name
        )
        made_with = (CLUSTER if tanzu is None else TANZU_CLUSTER).kind
        row = cluster_row(cluster, deployments, made_with=made_with)
        pools = node_pool_rows(cluster, deployments)
    else:
        row = tanzu_cluster_row(source)
        pools = tanzu_node_pool_rows(source)
    machines = [
        machine_row(item)
        for item in await _objects_of_cluster(api, MACHINE, namespace=namespace, cluster_name=name)
    ]
    # A cut list must not lose the machines that matter: those with a problem come first.
    machines.sort(
        key=lambda machine: machine["ready"] is True and not machine["failing_conditions"]
    )
    return {
        **row,
        **control_plane_classes(source),
        "conditions": condition_rows(source),
        "node_pools": pools,
        "machines": machines[:VKS_INFO_MAX_MACHINES],
        "machines_total": len(machines),
        "machines_truncated": len(machines) > VKS_INFO_MAX_MACHINES,
    }


async def k8s_vks_machine_list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.vks.machine.list``."""
    name: str = params["cluster_name"]
    namespace: str = params["namespace"]
    api = await _api(connector, target, operator)
    await api.require(MACHINE)
    machines = await _objects_of_cluster(api, MACHINE, namespace=namespace, cluster_name=name)
    # No machines can mean a wrong name. Only a cluster that exists has "none".
    if (
        not machines
        and await api.get(CLUSTER, namespace=namespace, name=name) is None
        and await api.get(TANZU_CLUSTER, namespace=namespace, name=name) is None
    ):
        raise VksClusterNotFoundError(
            f"No VKS cluster {name!r} in namespace {namespace!r}. "
            "k8s.vks.cluster.list shows the clusters."
        )
    return _answer([machine_row(item) for item in machines])


async def k8s_vks_release_list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.vks.release.list``. A release in both kinds gives one row."""
    del params
    api = await _api(connector, target, operator)
    await api.require(KUBERNETES_RELEASE, TANZU_RELEASE)
    rows: dict[Any, dict[str, Any]] = {}
    for kind in (KUBERNETES_RELEASE, TANZU_RELEASE):
        for item in await api.list_all(kind):
            rows.setdefault(_key(item), release_row(item, kind=kind.kind))
    return _answer(list(rows.values()))


async def k8s_vks_cluster_class_list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.vks.cluster_class.list``."""
    namespaces = [params["namespace"]]
    if params.get("include_shared", True) and SHARED_CLASS_NAMESPACE not in namespaces:
        namespaces.append(SHARED_CLASS_NAMESPACE)
    api = await _api(connector, target, operator)
    await api.require(CLUSTER_CLASS)
    return _answer(
        [
            cluster_class_row(item)
            for namespace in namespaces
            for item in await api.list_all(CLUSTER_CLASS, namespace=namespace)
        ]
    )


_NAMESPACE_HINT = (
    "A user who is not a vSphere administrator often may not list every namespace. When "
    "all_namespaces is refused, name one namespace."
)


def _read_op(
    op_id: str,
    handler_attr: str,
    *,
    summary: str,
    description: str,
    parameter_schema: dict[str, Any],
    response_schema: dict[str, Any],
    llm_instructions: dict[str, Any],
) -> KubernetesOp:
    """A row of :data:`OPS`. Every operation here is a safe read in the same group."""
    return KubernetesOp(
        op_id=op_id,
        handler_attr=handler_attr,
        summary=summary,
        description=description,
        parameter_schema=parameter_schema,
        response_schema=response_schema,
        group_key="vks",
        tags=("read-only", "vks", "supervisor"),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions=llm_instructions,
    )


#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = (
    _read_op(
        "k8s.vks.cluster.list",
        "k8s_vks_cluster_list",
        summary="List VKS clusters with health, Kubernetes version, control plane and workers.",
        description=(
            "Reads the Cluster and TanzuKubernetesCluster objects of a vSphere Supervisor, in "
            "one namespace or in all. One row per cluster: health, phase, version, control "
            "plane, workers wanted and ready, and what fails."
        ),
        parameter_schema=schemas.CLUSTER_LIST_PARAMS,
        response_schema=schemas.CLUSTER_LIST_RESPONSE,
        llm_instructions={
            "when_to_call": (
                "Call to see which VKS (vSphere Kubernetes Service, also called TKG) clusters "
                "exist and whether they are healthy. The target is the Supervisor, not a VKS "
                "cluster. " + _NAMESPACE_HINT
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}, one flat row per cluster. health is healthy, "
                "degraded, unhealthy or unknown; failing_conditions, failure_reason and "
                "failure_message say why. The list is complete."
            ),
            "next_step": (
                "Call k8s.vks.cluster.info for one cluster that is not healthy, or "
                "k8s.vks.machine.list for its nodes."
            ),
        },
    ),
    _read_op(
        "k8s.vks.cluster.info",
        "k8s_vks_cluster_info",
        summary="One VKS cluster: health, conditions, node pools, VM classes and machines.",
        description=(
            "Reads one VKS cluster from a vSphere Supervisor by exact name, with its conditions, "
            "node pools (VM class, storage class, nodes wanted and ready) and up to 50 machines, "
            "those with a problem first."
        ),
        parameter_schema=schemas.CLUSTER_INFO_PARAMS,
        response_schema=schemas.CLUSTER_INFO_RESPONSE,
        llm_instructions={
            "when_to_call": (
                "Call to find out why one VKS cluster is not healthy, or which node pools, VM "
                "classes and storage classes it uses. The target is the Supervisor."
            ),
            "output_shape": (
                "Flat fields as in k8s.vks.cluster.list, plus conditions, node_pools and "
                "machines. machines_truncated is true when there are more than 50 machines."
            ),
            "next_step": (
                "When machines_truncated is true, call k8s.vks.machine.list. Before an upgrade, "
                "call k8s.vks.release.list."
            ),
            "result_scalars": {
                "keys": [
                    "name",
                    "namespace",
                    "health",
                    "phase",
                    "kubernetes_version",
                    "cluster_class",
                    "control_plane_ready",
                    "control_plane_nodes_wanted",
                    "workers_wanted",
                    "workers_ready",
                    "failure_reason",
                    "failure_message",
                    "made_with",
                    "api_version",
                    "created_at",
                    "control_plane_vm_class",
                    "control_plane_storage_class",
                    "machines_total",
                    "machines_truncated",
                ]
            },
        },
    ),
    _read_op(
        "k8s.vks.machine.list",
        "k8s_vks_machine_list",
        summary="List the machines (nodes) of one VKS cluster with phase, address and failure.",
        description=(
            "Reads the Machine objects of one VKS cluster from a vSphere Supervisor. One row per "
            "machine: role, node pool, phase, ready, version, node name, IP address, provider id "
            "and why it fails."
        ),
        parameter_schema=schemas.MACHINE_LIST_PARAMS,
        response_schema=schemas.MACHINE_LIST_RESPONSE,
        llm_instructions={
            "when_to_call": (
                "Call to see every node of one VKS cluster, for example to find the one that "
                "does not come up. The target is the Supervisor."
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}, one flat row per machine. ready is null when "
                "the machine does not say. The list is complete."
            ),
            "next_step": (
                "For a machine that fails, call k8s.event.list in the same namespace on the "
                "Supervisor."
            ),
        },
    ),
    _read_op(
        "k8s.vks.release.list",
        "k8s_vks_release_list",
        summary="List the Kubernetes releases a Supervisor offers for VKS clusters.",
        description=(
            "Reads the KubernetesRelease and TanzuKubernetesRelease objects of a vSphere "
            "Supervisor. One row per release: version, ready, compatible and, when it cannot be "
            "used, why."
        ),
        parameter_schema=schemas.RELEASE_LIST_PARAMS,
        response_schema=schemas.RELEASE_LIST_RESPONSE,
        llm_instructions={
            "when_to_call": (
                "Call before a new VKS cluster or an upgrade, to see which Kubernetes versions "
                "can be used. The target is the Supervisor."
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}, one flat row per release. Only a release with "
                "ready and compatible both true can be used. null means not known."
            ),
            "next_step": "Call k8s.vks.cluster_class.list to pick the cluster class.",
        },
    ),
    _read_op(
        "k8s.vks.cluster_class.list",
        "k8s_vks_cluster_class_list",
        summary="List the cluster classes a namespace can build VKS clusters from.",
        description=(
            "Reads the ClusterClass objects of one vSphere namespace and the shared ones in "
            "vmware-system-vks-public. One row per class: worker classes and variables with "
            "type and whether they are required."
        ),
        parameter_schema=schemas.CLUSTER_CLASS_LIST_PARAMS,
        response_schema=schemas.CLUSTER_CLASS_LIST_RESPONSE,
        llm_instructions={
            "when_to_call": (
                "Call to see which cluster classes and variables a new VKS cluster can use. The "
                "target is the Supervisor. When the shared namespace is refused, set "
                "include_shared to false."
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}, one row per class, with worker_classes and "
                "variables (name, type, required)."
            ),
            "next_step": "Call k8s.vks.release.list for the Kubernetes versions.",
        },
    ),
)

# Any controller can write these texts.
register_untrusted_text_fields("k8s.vks.cluster.list", ("failure_message",))
register_untrusted_text_fields("k8s.vks.machine.list", ("failure_message",))
register_untrusted_text_fields("k8s.vks.release.list", ("failure_message",))
register_untrusted_text_fields("k8s.vks.cluster_class.list", ("failure_message",))
register_untrusted_text_fields("k8s.vks.cluster.info", ("failure_message", "message"))
