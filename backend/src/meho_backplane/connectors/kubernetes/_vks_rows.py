# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Turn VKS objects into flat rows. Pure functions, no network.

The readiness flags in ``status`` (``controlPlaneReady``,
``initialization``) are set once, when the cluster is built, and are never
updated after that. So every "is it ready" answer here comes from the
conditions. A missing condition gives ``None`` / ``unknown``, never
"ready".

Only named fields are copied. Cluster variables can hold proxy logins and
certificates, so only ``vmClass`` and ``storageClass`` are read from them.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "ObjectKey",
    "cluster_class_row",
    "cluster_row",
    "condition_rows",
    "control_plane_classes",
    "machine_row",
    "node_pool_rows",
    "object_key",
    "owner_key",
    "release_row",
    "tanzu_cluster_row",
    "tanzu_node_pool_rows",
]

#: Namespace and name.
ObjectKey = tuple[str | None, str | None]

_CONTROL_PLANE_LABEL = "cluster.x-k8s.io/control-plane"
_NODE_POOL_LABEL = "topology.cluster.x-k8s.io/deployment-name"
_LEGACY_RELEASE_LABEL = "run.tanzu.vmware.com/legacy-tkr"

#: Conditions that say what is going on, not that something is wrong. For
#: these ``False`` is the normal state, so they never count as failing.
_NOT_A_FAULT = frozenset(
    {
        "Deleting",
        "Paused",
        "Remediating",
        "RollingOut",
        "ScalingDown",
        "ScalingUp",
        "UpdatesAvailable",
    }
)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _total(values: list[int | None]) -> int | None:
    """The sum, or ``None`` when one of the numbers is not known."""
    known = [value for value in values if value is not None]
    return sum(known) if len(known) == len(values) else None


def object_key(obj: dict[str, Any]) -> ObjectKey:
    """Namespace and name of an object."""
    return _str(_meta(obj).get("namespace")), _str(_meta(obj).get("name"))


def owner_key(obj: dict[str, Any]) -> ObjectKey:
    """Namespace and name of the cluster a machine or a MachineDeployment belongs to."""
    return object_key(obj)[0], _str(_dict(obj.get("spec")).get("clusterName"))


def _meta(obj: dict[str, Any]) -> dict[str, Any]:
    return _dict(obj.get("metadata"))


def _labels(obj: dict[str, Any]) -> dict[str, Any]:
    return _dict(_meta(obj).get("labels"))


def _conditions(obj: dict[str, Any]) -> list[dict[str, Any]]:
    return _dicts(_dict(obj.get("status")).get("conditions"))


def _condition(obj: dict[str, Any], *names: str) -> bool | None:
    """The first condition in *names* that exists: true, false, or ``None`` for not known."""
    for name in names:
        for condition in _conditions(obj):
            if condition.get("type") == name:
                return {"True": True, "False": False}.get(str(condition.get("status")))
    return None


def _failing(obj: dict[str, Any]) -> list[dict[str, Any]]:
    failing = [
        condition
        for condition in _conditions(obj)
        if _str(condition.get("type")) not in _NOT_A_FAULT and condition.get("status") != "True"
    ]
    # "False" is a known fault, "Unknown" is not, so the known ones come first.
    return sorted(failing, key=lambda condition: condition.get("status") != "False")


def _failure_columns(obj: dict[str, Any]) -> dict[str, Any]:
    """Which conditions fail, and why: the vendor's final error, else the first of them."""
    status = _dict(obj.get("status"))
    final = status
    if not (status.get("failureReason") or status.get("failureMessage")):
        final = _dict(_dict(status.get("deprecated")).get("v1beta1"))
    failing = _failing(obj)
    first = failing[0] if failing else {}
    if final.get("failureReason") or final.get("failureMessage"):
        reason, message = final.get("failureReason"), final.get("failureMessage")
    else:
        reason, message = first.get("reason"), first.get("message")
    return {
        "failing_conditions": [
            name for condition in failing if (name := _str(condition.get("type")))
        ],
        "failure_reason": _str(reason),
        "failure_message": _str(message),
    }


def _health(obj: dict[str, Any], *, wanted: int | None, ready: int | None) -> str:
    """One word. The vendor's own summary condition decides; other faults lower it.

    ``v1beta2`` clusters sum up in ``Available``, all older ones in ``Ready``.
    """
    summary = _condition(obj, "Available", "Ready")
    if summary is None:
        return "unknown"
    if not summary:
        return "unhealthy"
    nodes_missing = wanted is not None and ready is not None and ready < wanted
    return "degraded" if _failing(obj) or nodes_missing else "healthy"


def condition_rows(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Every condition of *obj*, with why and since when."""
    return [
        {
            "type": _str(condition.get("type")),
            "status": _str(condition.get("status")),
            "reason": _str(condition.get("reason")),
            "message": _str(condition.get("message")),
            "last_transition_time": _str(condition.get("lastTransitionTime")),
        }
        for condition in _conditions(obj)
    ]


def _variable(name: str, *sources: Any) -> str | None:
    """A text variable from the first of the variable lists *sources* that has it."""
    for source in sources:
        for variable in _dicts(source):
            if variable.get("name") == name:
                return _str(variable.get("value"))
    return None


def _overrides(part: dict[str, Any]) -> Any:
    return _dict(part.get("variables")).get("overrides")


def _topology(cluster: dict[str, Any]) -> dict[str, Any]:
    return _dict(_dict(cluster.get("spec")).get("topology"))


def _topology_pools(cluster: dict[str, Any]) -> list[dict[str, Any]]:
    return _dicts(_dict(_topology(cluster).get("workers")).get("machineDeployments"))


def node_pool_rows(
    cluster: dict[str, Any], deployments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """One row per node pool, from the cluster's spec and its MachineDeployments.

    A pool that is in the spec but has no MachineDeployment yet has no nodes,
    so it counts zero ready nodes.
    """
    variables = _topology(cluster).get("variables")
    planned = {_str(pool.get("name")): pool for pool in _topology_pools(cluster)}
    built = {
        _str(_labels(item).get(_NODE_POOL_LABEL)) or _str(_meta(item).get("name")): item
        for item in deployments
    }
    rows = []
    for name in [*planned, *(name for name in built if name not in planned)]:
        plan, item = _dict(planned.get(name)), _dict(built.get(name))
        status = _dict(item.get("status"))
        # An autoscaler sets the number on the MachineDeployment, not in the plan.
        wanted = _int(_dict(item.get("spec")).get("replicas"))
        rows.append(
            {
                "name": name,
                "class": _str(plan.get("class")),
                "vm_class": _variable("vmClass", _overrides(plan), variables),
                "storage_class": _variable("storageClass", _overrides(plan), variables),
                "nodes_wanted": wanted if wanted is not None else _int(plan.get("replicas")),
                "nodes_ready": _int(status.get("readyReplicas")) or 0,
                "phase": _str(status.get("phase")),
            }
        )
    return rows


def cluster_row(
    cluster: dict[str, Any], deployments: list[dict[str, Any]], *, made_with: str
) -> dict[str, Any]:
    """The list row of a ``Cluster``. *deployments* are this cluster's MachineDeployments."""
    topology = _topology(cluster)
    control_plane = _dict(topology.get("controlPlane"))
    pools = node_pool_rows(cluster, deployments)
    wanted = _total([pool["nodes_wanted"] for pool in pools])
    ready = _total([pool["nodes_ready"] for pool in pools])
    return {
        "name": _str(_meta(cluster).get("name")),
        "namespace": _str(_meta(cluster).get("namespace")),
        "health": _health(cluster, wanted=wanted, ready=ready),
        "phase": _str(_dict(cluster.get("status")).get("phase")),
        "kubernetes_version": _str(topology.get("version")),
        # v1beta1 has the name in ``class``, v1beta2 in ``classRef``.
        "cluster_class": _str(topology.get("class"))
        or _str(_dict(topology.get("classRef")).get("name")),
        "control_plane_ready": _condition(cluster, "ControlPlaneAvailable", "ControlPlaneReady"),
        "control_plane_nodes_wanted": _int(control_plane.get("replicas")),
        "workers_wanted": wanted,
        "workers_ready": ready,
        **_failure_columns(cluster),
        "made_with": made_with,
        "api_version": _str(cluster.get("apiVersion")),
        "created_at": _str(_meta(cluster).get("creationTimestamp")),
    }


def control_plane_classes(cluster: dict[str, Any]) -> dict[str, Any]:
    """VM class and storage class of the control plane, for both cluster kinds."""
    topology = _topology(cluster)
    control_plane = _dict(topology.get("controlPlane"))
    sources = (_overrides(control_plane), topology.get("variables"))
    return {
        "control_plane_vm_class": _str(control_plane.get("vmClass"))
        or _variable("vmClass", *sources),
        "control_plane_storage_class": _str(control_plane.get("storageClass"))
        or _variable("storageClass", *sources),
    }


def tanzu_node_pool_rows(cluster: dict[str, Any]) -> list[dict[str, Any]]:
    """The node pools of a ``TanzuKubernetesCluster``. It does not say how many are ready."""
    return [
        {
            "name": _str(pool.get("name")),
            "class": None,
            "vm_class": _str(pool.get("vmClass")),
            "storage_class": _str(pool.get("storageClass")),
            "nodes_wanted": _int(pool.get("replicas")),
            "nodes_ready": None,
            "phase": None,
        }
        for pool in _dicts(_topology(cluster).get("nodePools"))
    ]


def tanzu_cluster_row(cluster: dict[str, Any]) -> dict[str, Any]:
    """The list row of a ``TanzuKubernetesCluster`` that has no ``Cluster`` object."""
    status = _dict(cluster.get("status"))
    control_plane = _dict(_topology(cluster).get("controlPlane"))
    release = _dict(_dict(control_plane.get("tkr")).get("reference"))
    wanted = _total([pool["nodes_wanted"] for pool in tanzu_node_pool_rows(cluster)])
    return {
        "name": _str(_meta(cluster).get("name")),
        "namespace": _str(_meta(cluster).get("namespace")),
        "health": _health(cluster, wanted=wanted, ready=None),
        "phase": _str(status.get("phase")),
        "kubernetes_version": _str(status.get("version")) or _str(release.get("name")),
        "cluster_class": None,
        "control_plane_ready": _condition(cluster, "ControlPlaneReady"),
        "control_plane_nodes_wanted": _int(control_plane.get("replicas")),
        "workers_wanted": wanted,
        "workers_ready": None,
        **_failure_columns(cluster),
        "made_with": "TanzuKubernetesCluster",
        "api_version": _str(cluster.get("apiVersion")),
        "created_at": _str(_meta(cluster).get("creationTimestamp")),
    }


def machine_row(machine: dict[str, Any]) -> dict[str, Any]:
    """One machine (node) of a cluster."""
    spec, status = _dict(machine.get("spec")), _dict(machine.get("status"))
    addresses = _dicts(status.get("addresses"))
    ip_addresses = [
        _str(entry.get("address"))
        for wanted in ("InternalIP", "ExternalIP")
        for entry in addresses
        if entry.get("type") == wanted
    ]
    return {
        "name": _str(_meta(machine).get("name")),
        "namespace": _str(_meta(machine).get("namespace")),
        "cluster_name": _str(spec.get("clusterName")),
        "role": "control-plane" if _CONTROL_PLANE_LABEL in _labels(machine) else "worker",
        "node_pool": _str(_labels(machine).get(_NODE_POOL_LABEL)),
        "phase": _str(status.get("phase")),
        "ready": _condition(machine, "Ready"),
        "kubernetes_version": _str(spec.get("version")),
        "node_name": _str(_dict(status.get("nodeRef")).get("name")),
        "ip_address": ip_addresses[0] if ip_addresses else None,
        "provider_id": _str(spec.get("providerID")),
        **_failure_columns(machine),
        "created_at": _str(_meta(machine).get("creationTimestamp")),
    }


def release_row(release: dict[str, Any], *, kind: str) -> dict[str, Any]:
    """One Kubernetes release."""
    spec = _dict(release.get("spec"))
    return {
        "name": _str(_meta(release).get("name")),
        "version": _str(spec.get("version")),
        "kubernetes_version": _str(_dict(spec.get("kubernetes")).get("version")),
        "ready": _condition(release, "Ready"),
        "compatible": _condition(release, "Compatible"),
        "legacy": _LEGACY_RELEASE_LABEL in _labels(release),
        **_failure_columns(release),
        "kind": kind,
        "created_at": _str(_meta(release).get("creationTimestamp")),
    }


def _variable_row(variable: dict[str, Any]) -> dict[str, Any]:
    """A variable of a cluster class, from ``status`` (``definitions``) or ``spec``."""
    definitions = _dicts(variable.get("definitions")) or [variable]
    schema = _dict(_dict(definitions[0].get("schema")).get("openAPIV3Schema"))
    return {
        "name": _str(variable.get("name")),
        "type": _str(schema.get("type")),
        "required": any(definition.get("required") is True for definition in definitions),
    }


def cluster_class_row(cluster_class: dict[str, Any]) -> dict[str, Any]:
    """One cluster class with its variables.

    ``status`` lists every variable, also those that come from an extension;
    ``spec`` is used until the controller has filled ``status``.
    """
    spec, status = _dict(cluster_class.get("spec")), _dict(cluster_class.get("status"))
    variables = _dicts(status.get("variables")) or _dicts(spec.get("variables"))
    workers = _dicts(_dict(spec.get("workers")).get("machineDeployments"))
    return {
        "name": _str(_meta(cluster_class).get("name")),
        "namespace": _str(_meta(cluster_class).get("namespace")),
        "worker_classes": [name for worker in workers if (name := _str(worker.get("class")))],
        "variables": [_variable_row(variable) for variable in variables],
        **_failure_columns(cluster_class),
        "created_at": _str(_meta(cluster_class).get("creationTimestamp")),
    }
