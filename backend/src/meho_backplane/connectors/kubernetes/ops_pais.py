# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Private AI Services reads on a Supervisor: ``k8s.pais.*``.

* ``k8s.pais.status``: the ``PAISConfiguration`` of a namespace. One object
  turns Private AI Services on in its namespace.
* ``k8s.pais.model_endpoint.list``: the ``ModelEndpoint`` objects. Each one is
  an AI model that runs on one or more virtual machines.

:mod:`_vks_api` finds the served API version and reads every page.

``state`` follows the vendor's ``Ready`` condition. The vendor keeps an old
status until its controller has read a changed object, so a status of an older
generation gives ``updating``, never ``ready``. No condition gives ``unknown``.

Only named fields are copied. The specs also name logins, secrets and
environment variables.

https://developer.broadcom.com/xapis/vmware-private-ai-service-kubernetes-api/latest/api-docs.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from meho_backplane.connectors.kubernetes._vks_api import VksApi, VksKind
from meho_backplane.connectors.kubernetes._vks_rows import condition_rows
from meho_backplane.connectors.kubernetes._vks_schemas import CLUSTER_LIST_PARAMS
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.operations import register_untrusted_text_fields

if TYPE_CHECKING:
    from collections.abc import Callable

    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = [
    "MODEL_ENDPOINT",
    "OPS",
    "PAIS_CONFIGURATION",
    "k8s_pais_model_endpoint_list",
    "k8s_pais_status",
    "model_endpoint_row",
    "pais_configuration_row",
]

_GROUP = "pais.vmware.com"
PAIS_CONFIGURATION = VksKind("PAISConfiguration", _GROUP, ("v1alpha1",), "paisconfigurations")
MODEL_ENDPOINT = VksKind("ModelEndpoint", _GROUP, ("v1alpha1",), "modelendpoints")

_NEEDS = (
    "The Private AI Services operations need a vSphere Supervisor target where Private AI "
    "Services is installed."
)


def _part(value: Any, key: str) -> dict[str, Any]:
    part = value.get(key) if isinstance(value, dict) else None
    return part if isinstance(part, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _state(item: dict[str, Any], ready: dict[str, Any]) -> str:
    """One word. *ready* is the raw ``Ready`` condition, empty when there is none."""
    metadata = _part(item, "metadata")
    if metadata.get("deletionTimestamp"):
        return "deleting"
    wanted = _number(metadata.get("generation"))
    for source in (_part(item, "status"), ready):
        seen = _number(source.get("observedGeneration"))
        if wanted is not None and seen is not None and seen < wanted:
            return "updating"
    return {"True": "ready", "False": "not_ready"}.get(str(ready.get("status")), "unknown")


def _common(item: dict[str, Any]) -> dict[str, Any]:
    """The fields that both kinds have."""
    metadata, status = _part(item, "metadata"), _part(item, "status")
    raw = status.get("conditions")
    found = [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
    ready: dict[str, Any] = next((c for c in found if c.get("type") == "Ready"), {})
    return {
        "name": _text(metadata.get("name")),
        "namespace": _text(metadata.get("namespace")),
        "state": _state(item, ready),
        "reason": _text(ready.get("reason")),
        "message": _text(ready.get("message")),
        "conditions": condition_rows(item),
        "controller_version": _text(status.get("controllerVersion")),
        "created_at": _text(metadata.get("creationTimestamp")),
    }


def pais_configuration_row(item: dict[str, Any]) -> dict[str, Any]:
    """The row of one ``PAISConfiguration``."""
    spec, status = _part(item, "spec"), _part(item, "status")
    planned = status.get("plannedComponents")
    needs_database = status.get("databaseRequired")
    return {
        **_common(item),
        # The vendor leaves the list out in older releases: null is "does not say".
        "planned_components": (
            [name for name in planned if isinstance(name, str)]
            if isinstance(planned, list)
            else None
        ),
        "database_required": needs_database if isinstance(needs_database, bool) else None,
        "ingress_service": _text(_part(status, "ingressServiceRef").get("name")),
        "default_storage_class": _text(spec.get("defaultStorageClassName")),
    }


def model_endpoint_row(item: dict[str, Any]) -> dict[str, Any]:
    """The row of one ``ModelEndpoint``."""
    spec = _part(item, "spec")
    return {
        **_common(item),
        "model": _text(_part(spec, "model").get("ociRef")),
        "model_id": _text(spec.get("routingName")),
        "model_type": _text(spec.get("type")),
        "engine": _text(spec.get("engine")),
        "replicas_wanted": _number(spec.get("replicas")),
        "vm_class": _text(spec.get("virtualMachineClassName")),
        "storage_class": _text(spec.get("storageClassName")),
        "zone": _text(spec.get("failureDomain")),
    }


async def _list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
    kind: VksKind,
    row: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    api = VksApi(await connector._get_api_client(target, operator))
    await api.require(kind, needs=_NEEDS)
    rows = [row(item) for item in await api.list_all(kind, namespace=params.get("namespace"))]
    return {"rows": rows, "total": len(rows)}


async def k8s_pais_status(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.status``."""
    return await _list(
        connector, target, operator, params, PAIS_CONFIGURATION, pais_configuration_row
    )


async def k8s_pais_model_endpoint_list(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.model_endpoint.list``."""
    return await _list(connector, target, operator, params, MODEL_ENDPOINT, model_endpoint_row)


def _field(kind: str, description: str) -> dict[str, Any]:
    return {"type": [kind, "null"], "description": description}


def _response(properties: dict[str, Any]) -> dict[str, Any]:
    fields = {**_COMMON_FIELDS, **properties}
    row = {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "rows": {"type": "array", "items": row, "description": "One row per object."},
            "total": {"type": "integer", "description": "Number of rows. The list is complete."},
        },
        "required": ["rows", "total"],
        "additionalProperties": False,
    }


_CONDITION = {
    "type": _field("string", "Name of the condition."),
    "status": _field("string", "True, False or Unknown."),
    "reason": _field("string", "The vendor's short reason."),
    "message": _field("string", "The vendor's text."),
    "last_transition_time": _field("string", "Since when (UTC, ISO 8601)."),
}

_COMMON_FIELDS: dict[str, Any] = {
    "name": _field("string", "Name of the object."),
    "namespace": _field("string", "vSphere namespace of the object."),
    "state": {
        "type": "string",
        "enum": ["ready", "not_ready", "updating", "deleting", "unknown"],
        "description": (
            "ready: it works. not_ready: it does not work, or not yet. updating: the object was "
            "changed and the vendor's status is still about the version before. deleting: it is "
            "going away. unknown: the object does not say."
        ),
    },
    "reason": _field("string", "The vendor's short reason for the state."),
    "message": _field("string", "The vendor's text for the state."),
    "conditions": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": _CONDITION,
            "required": list(_CONDITION),
            "additionalProperties": False,
        },
        "description": "Every condition the vendor reports.",
    },
    "controller_version": _field("string", "Version of the vendor's controller."),
    "created_at": _field("string", "When the object was created (UTC, ISO 8601)."),
}


def _read_op(
    op_id: str,
    handler_attr: str,
    *,
    summary: str,
    description: str,
    response: dict[str, Any],
    llm_instructions: dict[str, Any],
) -> KubernetesOp:
    """A row of :data:`OPS`. Both operations are safe reads in the same group."""
    return KubernetesOp(
        op_id=op_id,
        handler_attr=handler_attr,
        summary=summary,
        description=description,
        parameter_schema=CLUSTER_LIST_PARAMS,
        response_schema=_response(response),
        group_key="pais",
        tags=("read-only", "private-ai", "supervisor"),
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


_NAMESPACE_HINT = (
    "The target is the Supervisor. When all_namespaces is refused, name one namespace."
)

#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = (
    _read_op(
        "k8s.pais.status",
        "k8s_pais_status",
        summary="Show where Private AI Services is turned on, and whether it works.",
        description=(
            "Reads the PAISConfiguration objects of a vSphere Supervisor, in one namespace or in "
            "all. One row per object: state, why, the planned components, the ingress service "
            "and the controller version."
        ),
        response={
            "planned_components": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Parts the vendor plans to run. Null when it does not say.",
            },
            "database_required": _field("boolean", "Needs PostgreSQL. Null when not known."),
            "ingress_service": _field("string", "Kubernetes service that clients connect to."),
            "default_storage_class": _field("string", "Storage class of its parts."),
        },
        llm_instructions={
            "when_to_call": (
                "Call to see whether VMware Private AI Services runs in a namespace, and why "
                "not. " + _NAMESPACE_HINT
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}. No row: Private AI Services is not turned on "
                "there. state is ready, not_ready, updating, deleting or unknown."
            ),
            "next_step": (
                "Ready: call k8s.pais.model_endpoint.list for the models, or k8s.service.list "
                "for the address of ingress_service. Not ready: read conditions, then call "
                "k8s.event.list in the namespace."
            ),
        },
    ),
    _read_op(
        "k8s.pais.model_endpoint.list",
        "k8s_pais_model_endpoint_list",
        summary="List the AI models that run on Private AI Services, with state and VM class.",
        description=(
            "Reads the ModelEndpoint objects of a vSphere Supervisor, in one namespace or in "
            "all. One row per endpoint: state, why, model, engine, replicas wanted, VM class, "
            "storage class and zone."
        ),
        response={
            "model": _field("string", "The model's place in the registry."),
            "model_id": _field("string", "The model name that clients use in API calls."),
            "model_type": _field("string", "Completions or Embeddings."),
            "engine": _field("string", "What runs the model, for example vLLM or Infinity."),
            "replicas_wanted": _field("integer", "How many instances the spec asks for."),
            "vm_class": _field("string", "VM class of its nodes, often a GPU class."),
            "storage_class": _field("string", "Storage class of its nodes."),
            "zone": _field("string", "vSphere Zone. Null: the default of the namespace."),
        },
        llm_instructions={
            "when_to_call": (
                "Call to see which AI models run, on which VM class, and why one does not come "
                "up. " + _NAMESPACE_HINT
            ),
            "output_shape": (
                "{'rows': [...], 'total': <int>}, one row per endpoint. The object holds no "
                "address and no count of ready replicas, so the row has none."
            ),
            "next_step": (
                "Not ready: read conditions, then call k8s.event.list in the namespace. For the "
                "address, call k8s.pais.status."
            ),
        },
    ),
)

# Any controller can write these texts.
register_untrusted_text_fields("k8s.pais.status", ("message",))
register_untrusted_text_fields("k8s.pais.model_endpoint.list", ("message",))
