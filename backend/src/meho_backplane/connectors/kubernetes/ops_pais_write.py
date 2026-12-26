# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Change AI model endpoints of Private AI Services on a Supervisor.

* ``k8s.pais.model_endpoint.set`` (``dangerous``) creates a ``ModelEndpoint``
  or changes the named fields of one. Fields the call leaves out stay as they
  are, also those MEHO does not show (``inferenceServerCustomization``).
* ``k8s.pais.model_endpoint.delete`` (``destructive``) deletes one.

Both only start the work: the vendor's controller builds or removes the
virtual machines afterwards. ``k8s.pais.model_endpoint.list`` shows the state.

:mod:`_pais_changes` keeps an approval tied to one state of one object.

The route to a model needs no call: the vendor's controller makes the
``InferenceGatewayRoute`` of a model endpoint in its own namespace.

https://developer.broadcom.com/xapis/vmware-private-ai-service-kubernetes-api/latest/api-docs.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from kubernetes_asyncio import client

from meho_backplane.connectors.kubernetes._pais_changes import (
    PaisChangeError,
    PaisObject,
    PaisSet,
    SpecField,
    answer_schema,
    card_object,
    identity_of,
    place_of,
    preview_api,
    read_object,
    register_set,
    run_set,
    set_answer_schema,
    text_schema,
    write_object,
)
from meho_backplane.connectors.kubernetes._vks_api import VksApi
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.connectors.kubernetes.ops_pais import MODEL_ENDPOINT, model_endpoint_row
from meho_backplane.operations._preview import PreviewContext, register_preview_builder

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = [
    "OPS",
    "k8s_pais_model_endpoint_delete",
    "k8s_pais_model_endpoint_set",
]

SET_OP_ID: Final[str] = "k8s.pais.model_endpoint.set"
DELETE_OP_ID: Final[str] = "k8s.pais.model_endpoint.delete"
_LIST_OP_ID: Final[str] = "k8s.pais.model_endpoint.list"

_ENDPOINT: Final = PaisObject(MODEL_ENDPOINT, "model endpoint", _LIST_OP_ID)


def _login_name(value: Any) -> str | None:
    # The vendor allows at most one entry.
    first = value[0] if isinstance(value, list) and value else None
    name = first.get("name") if isinstance(first, dict) else None
    return name if isinstance(name, str) else None


_FIELDS: Final[dict[str, SpecField]] = {
    "model": SpecField(("model", "ociRef")),
    "registry_login": SpecField(
        ("model", "pullSecrets"), write=lambda name: [{"name": name}], read=_login_name
    ),
    "model_id": SpecField(("routingName",)),
    "model_type": SpecField(("type",)),
    "engine": SpecField(("engine",)),
    "replicas": SpecField(("replicas",)),
    "vm_class": SpecField(("virtualMachineClassName",)),
    "storage_class": SpecField(("storageClassName",)),
    "zone": SpecField(("failureDomain",)),
}

#: What a new endpoint needs. The vendor has a default for the rest.
_NEEDED_TO_CREATE: Final[tuple[str, ...]] = (
    "model",
    "model_id",
    "model_type",
    "engine",
    "vm_class",
    "storage_class",
)


def _set_effect(plan: dict[str, Any]) -> str:
    effects = {
        "create": "Private AI Services builds virtual machines of this VM class for the model.",
        "change": (
            "The model can stop answering while Private AI Services applies the change. "
            "Every other setting of the endpoint stays as it is."
        ),
        "none": "The endpoint already has these values. The call changes nothing.",
    }
    effect = effects[plan["action"]]
    if plan["changes"].get("replicas", (None, None))[1] == 0:
        effect = "With 0 replicas no server runs the model, so it gives no answers. " + effect
    return effect


_SET: Final = PaisSet(
    op_id=SET_OP_ID,
    what=_ENDPOINT,
    fields=_FIELDS,
    missing=lambda given: [param for param in _NEEDED_TO_CREATE if param not in given],
    effect=_set_effect,
)


async def k8s_pais_model_endpoint_set(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.model_endpoint.set``."""
    return await run_set(_SET, connector, target, operator, params)


async def _plan_delete(api: VksApi, params: dict[str, Any]) -> dict[str, Any]:
    """Read the object to delete, with what its approval card shows."""
    label = _ENDPOINT.label(params)
    found = await read_object(api, _ENDPOINT, params)
    if found is None:
        raise PaisChangeError(f"There is no {label}, so nothing was deleted.")
    identity = identity_of(found, label)
    if found["metadata"].get("deletionTimestamp"):
        raise PaisChangeError(f"The {label} is already being deleted.")
    return {
        "action": "delete",
        "identity": identity,
        "found": found,
        "version": await api.served_version(_ENDPOINT.kind),
    }


async def k8s_pais_model_endpoint_delete(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.model_endpoint.delete``."""
    api_client = await connector._get_api_client(target, operator)
    custom = client.CustomObjectsApi(api_client)

    async def _send(plan: dict[str, Any]) -> Any:
        identity = plan["identity"]
        return await custom.delete_namespaced_custom_object(
            **place_of(_ENDPOINT, plan, params),
            name=params["name"],
            body=client.V1DeleteOptions(
                preconditions=client.V1Preconditions(
                    uid=identity["uid"], resource_version=identity["resource_version"]
                )
            ),
        )

    plan, _ = await write_object(
        DELETE_OP_ID, _ENDPOINT, params, lambda: _plan_delete(VksApi(api_client), params), _send
    )
    return {
        "namespace": params["namespace"],
        "name": params["name"],
        "uid": plan["identity"]["uid"],
        "accepted": True,
        "status_read": _LIST_OP_ID,
    }


def _children(found: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The objects the vendor says belong to the endpoint, and whether that is all of them."""
    status = found.get("status")
    raw = status.get("children") if isinstance(status, dict) else None
    if not isinstance(raw, list):
        return [], False
    named = [item for item in raw if isinstance(item, dict) and isinstance(item.get("name"), str)]
    rows = [{key: item.get(key) for key in ("kind", "name")} for item in named]
    return rows, len(named) == len(raw)


async def _delete_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """The approval card of ``delete``. A refusal raises, so nothing waits for approval."""
    api = await preview_api(ctx)
    if api is None:
        return None
    plan = await _plan_delete(api, ctx.params)
    row = model_endpoint_row(plan["found"])
    children, complete = _children(plan["found"])
    shown = ("state", "model", "model_id", "engine", "replicas_wanted", "vm_class")
    warning = "The virtual machines of the model go away, and clients get no more answers from it."
    if not complete:
        warning += " Private AI Services does not name every object that belongs to it."
    return {
        "resource": "model_endpoint",
        "warning": warning,
        "blast_radius": {
            "object": {
                **card_object(_ENDPOINT, plan, ctx.params),
                **{key: row[key] for key in shown},
            },
            "children": children,
            "irreversibility": "permanent",
            "recovery": (
                "Create the endpoint again. MEHO does not keep the extra settings of the model "
                "server (command line, environment, image)."
            ),
        },
    }


register_set(_SET)
register_preview_builder(DELETE_OP_ID, _delete_preview, blast_radius=True)


_ENDPOINT_NAME: Final[dict[str, Any]] = {
    "namespace": text_schema("vSphere namespace of the endpoint.", longest=63),
    "name": text_schema("Name of the endpoint object, as k8s.pais.model_endpoint.list shows it."),
}

_SET_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        **_ENDPOINT_NAME,
        "model": {
            **text_schema("The model's place in the registry: host, path and tag.", longest=1024),
            # No scheme and no login: "@" only starts a digest.
            "pattern": r"^(?!.*://)[^\s@]+(@sha256:[0-9a-f]{64})?\Z",
            "x-meho-caller-address": True,
        },
        "registry_login": text_schema(
            "Name of the Kubernetes Secret in this namespace with the registry login. Only the "
            "name, never a password. null: no login.",
            null=True,
        ),
        "model_id": text_schema("The model name that clients use in API calls."),
        "model_type": {
            "type": "string",
            "enum": ["Completions", "Embeddings"],
            "description": "What the model does.",
        },
        "engine": {
            "type": "string",
            "enum": ["vLLM", "Infinity", "LlamaCPP"],
            "description": "What runs the model.",
        },
        "replicas": {
            "type": "integer",
            "minimum": 0,
            "maximum": 2147483647,
            "description": "How many instances run. A new endpoint gets 1. 0 stops the model.",
        },
        "vm_class": text_schema("VM class of its nodes, often a GPU class."),
        "storage_class": text_schema("Storage class of its nodes."),
        "zone": text_schema("vSphere Zone. null: the default of the namespace.", null=True),
    },
    "required": ["namespace", "name"],
    "anyOf": [{"required": [param]} for param in _FIELDS],
    "additionalProperties": False,
    "examples": [
        {
            "namespace": "<namespace>",
            "name": "<endpoint-name>",
            "model": "<registry-host>/<path>:<tag>",
            "model_id": "<model-name-for-clients>",
            "model_type": "Completions",
            "engine": "vLLM",
            "vm_class": "<vm-class>",
            "storage_class": "<storage-class>",
        }
    ],
}

_DELETE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": _ENDPOINT_NAME,
    "required": ["namespace", "name"],
    "additionalProperties": False,
    "examples": [{"namespace": "<namespace>", "name": "<endpoint-name>"}],
}


_SET_ANSWER = set_answer_schema(
    _ENDPOINT, done="What the call did to the object. The model is not ready yet."
)
_DELETE_ANSWER = answer_schema(
    _ENDPOINT,
    {
        "accepted": {
            "type": "boolean",
            "description": "The delete has started. The endpoint can still be there for a while.",
        }
    },
)

_LOST_ANSWER = (
    f"No answer, or an HTTP 5xx: the change may have been made. Read {_LIST_OP_ID} before you "
    "call again."
)

#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = (
    KubernetesOp(
        op_id=SET_OP_ID,
        handler_attr="k8s_pais_model_endpoint_set",
        summary="Create an AI model endpoint on Private AI Services, or change one.",
        description=(
            "Creates a ModelEndpoint on a vSphere Supervisor, or changes the given fields of "
            "one: model, engine, replicas, VM class, storage class, zone. Fields left out stay. "
            "Returns when the Supervisor took the change, not when the model is ready. Waits "
            "for approval."
        ),
        parameter_schema=_SET_SCHEMA,
        response_schema=_SET_ANSWER,
        group_key="pais",
        tags=("write", "private-ai", "supervisor"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        # Fewer replicas: their virtual machines go away. A later call brings them back.
        deletes=True,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=True,
        credential="none",
        changes_rights=False,
        # The Supervisor loads the model from the registry host in ``model``.
        caller_address=True,
        llm_instructions={
            "when_to_call": (
                "Call to run an AI model on Private AI Services, or to change its model, size "
                "or number of replicas. The target is the Supervisor."
            ),
            "preconditions": (
                "k8s.pais.status shows ready for the namespace. A new endpoint needs model, "
                "model_id, model_type, engine, vm_class and storage_class."
            ),
            "output_shape": (
                "{namespace, name, action, changes: [{field, from, to}], uid, generation, "
                "status_read}. action is created, changed or unchanged."
            ),
            "next_step": (
                f"Call {_LIST_OP_ID} until state is ready or not_ready. To go back, call again "
                f"with the 'from' values. {_LOST_ANSWER}"
            ),
        },
    ),
    KubernetesOp(
        op_id=DELETE_OP_ID,
        handler_attr="k8s_pais_model_endpoint_delete",
        summary="Delete one AI model endpoint of Private AI Services.",
        description=(
            "Deletes one ModelEndpoint on a vSphere Supervisor. Its virtual machines go away and "
            "clients get no more answers from the model. Destructive: preview first, then call "
            "with the preview_hash; a second person must approve."
        ),
        parameter_schema=_DELETE_SCHEMA,
        response_schema=_DELETE_ANSWER,
        group_key="pais",
        tags=("write", "delete", "destructive", "private-ai", "supervisor"),
        safety_level="destructive",
        requires_approval=True,
        effect="change",
        deletes=True,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=True,
        credential="none",
        changes_rights=False,
        caller_address=False,
        hard_to_undo="deletes",
        llm_instructions={
            "when_to_call": (
                "Call to remove an AI model that nobody uses any more. To stop a model and keep "
                f"its settings, call {SET_OP_ID} with replicas 0. The target is the Supervisor."
            ),
            "preconditions": (
                "Call preview_operation first, then call_operation with its preview_hash."
            ),
            "output_shape": "{namespace, name, uid, accepted, status_read}.",
            "next_step": (
                f"Call {_LIST_OP_ID}: the state is deleting, then the row is gone. {_LOST_ANSWER}"
            ),
        },
    ),
)
