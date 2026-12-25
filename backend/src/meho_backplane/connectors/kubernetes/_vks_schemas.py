# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Parameter and answer schemas of the VKS reads (:mod:`ops_vks`)."""

from __future__ import annotations

from typing import Any

from meho_backplane.connectors.kubernetes.ops_listparams import (
    ALL_NAMESPACES_PARAM,
    NAMESPACE_XOR_ALL_NAMESPACES,
)

__all__ = [
    "CLUSTER_CLASS_LIST_PARAMS",
    "CLUSTER_CLASS_LIST_RESPONSE",
    "CLUSTER_INFO_PARAMS",
    "CLUSTER_INFO_RESPONSE",
    "CLUSTER_LIST_PARAMS",
    "CLUSTER_LIST_RESPONSE",
    "MACHINE_LIST_PARAMS",
    "MACHINE_LIST_RESPONSE",
    "RELEASE_LIST_PARAMS",
    "RELEASE_LIST_RESPONSE",
]


def _text(description: str) -> dict[str, Any]:
    return {"type": ["string", "null"], "description": description}


def _number(description: str) -> dict[str, Any]:
    return {"type": ["integer", "null"], "description": description}


def _yes_no(description: str) -> dict[str, Any]:
    return {"type": ["boolean", "null"], "description": f"{description} Null when not known."}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _array(properties: dict[str, Any], description: str) -> dict[str, Any]:
    return {"type": "array", "items": _object(properties), "description": description}


def _rows(properties: dict[str, Any], description: str) -> dict[str, Any]:
    return _object(
        {
            "rows": _array(properties, description),
            "total": {"type": "integer", "description": "Number of rows. The list is complete."},
        }
    )


_CREATED_AT = _text("When the object was created (UTC, ISO 8601).")

_FAILURE: dict[str, Any] = {
    "failing_conditions": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Names of the conditions that are not met or not known.",
    },
    "failure_reason": _text("Short reason of the first problem."),
    "failure_message": _text("The vendor's text for the first problem."),
}

_CLUSTER: dict[str, Any] = {
    "name": _text("Cluster name."),
    "namespace": _text("vSphere namespace of the cluster."),
    "health": {
        "type": "string",
        "enum": ["healthy", "degraded", "unhealthy", "unknown"],
        "description": (
            "healthy: works and nothing fails. degraded: works, but a condition fails or "
            "workers are missing. unhealthy: does not work. unknown: the cluster does not say."
        ),
    },
    "phase": _text("Vendor phase, for example Provisioned or Deleting."),
    "kubernetes_version": _text("Kubernetes version the cluster asks for."),
    "cluster_class": _text("Cluster class the cluster is built from."),
    "control_plane_ready": _yes_no("Whether the control plane works now."),
    "control_plane_nodes_wanted": _number("Control plane nodes in the spec."),
    "workers_wanted": _number("Worker nodes wanted, over all node pools."),
    "workers_ready": _number("Worker nodes ready, over all node pools; null when not known."),
    **_FAILURE,
    "made_with": {
        "type": "string",
        "enum": ["Cluster", "TanzuKubernetesCluster"],
        "description": "The kind the cluster was made with. Change the cluster through this kind.",
    },
    "api_version": _text("API version the row was read from."),
    "created_at": _CREATED_AT,
}

_MACHINE: dict[str, Any] = {
    "name": _text("Machine name."),
    "namespace": _text("vSphere namespace of the machine."),
    "cluster_name": _text("Cluster the machine belongs to."),
    "role": {
        "type": "string",
        "enum": ["control-plane", "worker"],
        "description": "What the node is for.",
    },
    "node_pool": _text("Node pool of a worker; null for a control plane node."),
    "phase": _text("Vendor phase, for example Running, Provisioning or Failed."),
    "ready": _yes_no("Whether the machine is ready."),
    "kubernetes_version": _text("Kubernetes version of the node."),
    "node_name": _text("Name of the Kubernetes node; null until it has joined."),
    "ip_address": _text("First internal IP address, else the first external one."),
    "provider_id": _text("Id of the virtual machine behind the node."),
    **_FAILURE,
    "created_at": _CREATED_AT,
}

_NODE_POOL: dict[str, Any] = {
    "name": _text("Node pool name."),
    "class": _text("Worker class from the cluster class."),
    "vm_class": _text("VM class of the nodes."),
    "storage_class": _text("Storage class of the nodes."),
    "nodes_wanted": _number("Nodes wanted."),
    "nodes_ready": _number("Nodes ready; null when not known."),
    "phase": _text("Vendor phase of the pool, for example Running or ScalingUp."),
}

_CONDITION: dict[str, Any] = {
    "type": _text("Condition name."),
    "status": _text("True, False or Unknown."),
    "reason": _text("Short reason."),
    "message": _text("The vendor's text."),
    "last_transition_time": _text("When the status last changed (UTC, ISO 8601)."),
}

_RELEASE: dict[str, Any] = {
    "name": _text("Release name."),
    "version": _text("Full version. Use it as the version of a new or upgraded cluster."),
    "kubernetes_version": _text("Kubernetes version in the release."),
    "ready": _yes_no("Whether the release and its images are here."),
    "compatible": _yes_no("Whether this Supervisor can run the release."),
    "legacy": {
        "type": "boolean",
        "description": "True for a release from vSphere 7, kept only as an upgrade step.",
    },
    **_FAILURE,
    "kind": {
        "type": "string",
        "enum": ["KubernetesRelease", "TanzuKubernetesRelease"],
        "description": "The kind the row was read from.",
    },
    "created_at": _CREATED_AT,
}

_CLUSTER_CLASS: dict[str, Any] = {
    "name": _text("Cluster class name."),
    "namespace": _text("Namespace that holds the class."),
    "worker_classes": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Worker classes a node pool can use.",
    },
    "variables": _array(
        {
            "name": _text("Variable name."),
            "type": _text("Type of the value."),
            "required": {"type": "boolean", "description": "True when a cluster must set it."},
        },
        "Variables a cluster can set.",
    ),
    **_FAILURE,
    "created_at": _CREATED_AT,
}

_NAME_PATTERN = r"^[a-z0-9]([-.a-z0-9]*[a-z0-9])?$"


def _namespace(description: str) -> dict[str, Any]:
    """A namespace goes into the request path, so only a real namespace name fits."""
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 63,
        "pattern": r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$",
        "description": description,
    }


#: The cluster name goes into a label selector, so the pattern keeps out a
#: comma or an equals sign that would change the selector.
_ONE_CLUSTER: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cluster_name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 63,
            "pattern": _NAME_PATTERN,
            "description": "Exact cluster name, from k8s.vks.cluster.list.",
        },
        "namespace": _namespace("vSphere namespace of the cluster."),
    },
    "required": ["cluster_name", "namespace"],
    "additionalProperties": False,
    "examples": [{"cluster_name": "<cluster-name>", "namespace": "<vsphere-namespace>"}],
}

CLUSTER_LIST_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "namespace": _namespace("Namespace to list in. Required unless all_namespaces is true."),
        "all_namespaces": ALL_NAMESPACES_PARAM,
    },
    "oneOf": NAMESPACE_XOR_ALL_NAMESPACES,
    "additionalProperties": False,
    "examples": [{"all_namespaces": True}, {"namespace": "<vsphere-namespace>"}],
}
CLUSTER_INFO_PARAMS = _ONE_CLUSTER
MACHINE_LIST_PARAMS = _ONE_CLUSTER
RELEASE_LIST_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
    "examples": [{}],
}
CLUSTER_CLASS_LIST_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "namespace": _namespace("vSphere namespace whose own cluster classes to list."),
        "include_shared": {
            "type": "boolean",
            "default": True,
            "description": (
                "Also list the shared classes in vmware-system-vks-public. Set false on a "
                "Supervisor older than VKS 3.4, which keeps the classes in each namespace."
            ),
        },
    },
    "required": ["namespace"],
    "additionalProperties": False,
    "examples": [{"namespace": "<vsphere-namespace>"}],
}

CLUSTER_LIST_RESPONSE = _rows(_CLUSTER, "One row per VKS cluster.")
MACHINE_LIST_RESPONSE = _rows(_MACHINE, "One row per machine.")
RELEASE_LIST_RESPONSE = _rows(_RELEASE, "One row per Kubernetes release.")
CLUSTER_CLASS_LIST_RESPONSE = _rows(_CLUSTER_CLASS, "One row per cluster class.")
CLUSTER_INFO_RESPONSE = _object(
    {
        **_CLUSTER,
        "control_plane_vm_class": _text("VM class of the control plane nodes."),
        "control_plane_storage_class": _text("Storage class of the control plane nodes."),
        "conditions": _array(_CONDITION, "Every condition of the cluster."),
        "node_pools": _array(_NODE_POOL, "One row per node pool."),
        "machines": _array(_MACHINE, "Machines, those with a problem first; at most 50."),
        "machines_total": {"type": "integer", "description": "Number of machines."},
        "machines_truncated": {
            "type": "boolean",
            "description": "True when there are more machines than listed here.",
        },
    }
)
