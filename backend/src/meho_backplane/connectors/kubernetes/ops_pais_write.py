# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Change AI model endpoints of Private AI Services on a Supervisor.

* ``k8s.pais.model_endpoint.set`` (``dangerous``) creates a ``ModelEndpoint``
  or changes the named fields of one. Fields the call leaves out stay as they
  are, also those MEHO does not show (``inferenceServerCustomization``).
* ``k8s.pais.model_endpoint.delete`` (``destructive``) deletes one.

Both only start the work: the vendor's controller builds or removes the
virtual machines afterwards. ``k8s.pais.model_endpoint.list`` shows the state.

**An approval belongs to one state of one object.** The card holds the ``uid``
and the ``generation`` of the object, or says that there is none yet. An
approved run that finds anything else changes nothing. Every write carries the
``resourceVersion`` MEHO has just read, so the API server refuses it when the
object changed in between. MEHO then reads and compares again.

The route to a model needs no call: the vendor's controller makes the
``InferenceGatewayRoute`` of a model endpoint in its own namespace.

https://developer.broadcom.com/xapis/vmware-private-ai-service-kubernetes-api/latest/api-docs.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from kubernetes_asyncio import client

from meho_backplane.connectors.kubernetes._vks_api import (
    VksAnswerError,
    VksApi,
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.connectors.kubernetes.ops_pais import (
    MODEL_ENDPOINT,
    PAIS_NEEDS,
    model_endpoint_row,
)
from meho_backplane.connectors.kubernetes.ops_write_dangerous import FIELD_MANAGER
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.operations._preview import (
    PreviewContext,
    approved_preview,
    register_preview_builder,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = [
    "OPS",
    "ModelEndpointError",
    "k8s_pais_model_endpoint_delete",
    "k8s_pais_model_endpoint_set",
]

SET_OP_ID: Final[str] = "k8s.pais.model_endpoint.set"
DELETE_OP_ID: Final[str] = "k8s.pais.model_endpoint.delete"
_LIST_OP_ID: Final[str] = "k8s.pais.model_endpoint.list"

#: How often MEHO reads the object again when it changed before the write.
_ATTEMPTS: Final[int] = 5

#: Parameter -> its place in the ``spec``.
_SPEC_PATHS: Final[dict[str, tuple[str, ...]]] = {
    "model": ("model", "ociRef"),
    "registry_login": ("model", "pullSecrets"),
    "model_id": ("routingName",),
    "model_type": ("type",),
    "engine": ("engine",),
    "replicas": ("replicas",),
    "vm_class": ("virtualMachineClassName",),
    "storage_class": ("storageClassName",),
    "zone": ("failureDomain",),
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


class ModelEndpointError(ValueError):
    """The call cannot run as asked. Nothing was changed."""


def _label(params: dict[str, Any]) -> str:
    return f"model endpoint {params['namespace']}/{params['name']}"


def _current(spec: dict[str, Any], param: str) -> Any:
    """The value the object holds for *param*, in the form the parameter has."""
    value: Any = spec
    for key in _SPEC_PATHS[param]:
        value = value.get(key) if isinstance(value, dict) else None
    if param == "registry_login":
        # The vendor allows at most one entry.
        first = value[0] if isinstance(value, list) and value else None
        value = first.get("name") if isinstance(first, dict) else None
    return value if isinstance(value, str | int) else None


def _spec_patch(values: dict[str, Any]) -> dict[str, Any]:
    """The part of the ``spec`` that holds *values*. ``None`` takes a field away."""
    patch: dict[str, Any] = {}
    for param, value in values.items():
        if param == "registry_login" and value is not None:
            value = [{"name": value}]
        *parents, last = _SPEC_PATHS[param]
        place = patch
        for key in parents:
            place = place.setdefault(key, {})
        place[last] = value
    return patch


def _identity(obj: dict[str, Any], label: str) -> dict[str, Any]:
    """``uid``, ``generation`` and ``resourceVersion``, which every stored object has."""
    metadata = obj["metadata"]
    uid, version = metadata.get("uid"), metadata.get("resourceVersion")
    generation = metadata.get("generation")
    if not (isinstance(uid, str) and uid and isinstance(version, str) and version) or not (
        isinstance(generation, int) and not isinstance(generation, bool)
    ):
        raise VksAnswerError(f"The API server sent {label} without its uid, version or generation.")
    return {"uid": uid, "generation": generation, "resource_version": version}


async def _read(api: VksApi, params: dict[str, Any]) -> dict[str, Any] | None:
    await api.require(MODEL_ENDPOINT, needs=PAIS_NEEDS)
    return await api.get(MODEL_ENDPOINT, namespace=params["namespace"], name=params["name"])


def _place(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "group": MODEL_ENDPOINT.group,
        "version": MODEL_ENDPOINT.versions[0],
        "namespace": params["namespace"],
        "plural": MODEL_ENDPOINT.plural,
    }


async def _plan_set(api: VksApi, params: dict[str, Any]) -> dict[str, Any]:
    """Read the object and say what the call will do. Changes nothing."""
    label = _label(params)
    wanted = {param: params[param] for param in _SPEC_PATHS if param in params}
    found = await _read(api, params)
    if found is None:
        missing = [param for param in _NEEDED_TO_CREATE if param not in wanted]
        if missing:
            raise ModelEndpointError(
                f"There is no {label} yet. A new one also needs: {', '.join(missing)}."
            )
        changes = {param: (None, value) for param, value in wanted.items() if value is not None}
        return {"action": "create", "identity": None, "changes": changes}
    identity = _identity(found, label)
    if found["metadata"].get("deletionTimestamp"):
        raise ModelEndpointError(f"The {label} is being deleted. Wait until it is gone.")
    spec = found.get("spec")
    if not isinstance(spec, dict):
        raise VksAnswerError(f"The API server sent {label} without a spec.")
    changes = {
        param: (old, value)
        for param, value in wanted.items()
        if (old := _current(spec, param)) != value
    }
    return {"action": "change" if changes else "none", "identity": identity, "changes": changes}


async def _plan_delete(api: VksApi, params: dict[str, Any]) -> dict[str, Any]:
    """Read the object to delete, with what its approval card shows."""
    label = _label(params)
    found = await _read(api, params)
    if found is None:
        raise ModelEndpointError(f"There is no {label}, so nothing was deleted.")
    identity = _identity(found, label)
    if found["metadata"].get("deletionTimestamp"):
        raise ModelEndpointError(f"The {label} is already being deleted.")
    return {"action": "delete", "identity": identity, "found": found}


def _card_object(plan: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """The object as the approval card names it. The approved run compares it."""
    identity = plan["identity"] or {}
    return {
        "kind": MODEL_ENDPOINT.kind,
        "namespace": params["namespace"],
        "name": params["name"],
        "uid": identity.get("uid"),
        "generation": identity.get("generation"),
    }


def _check_card(op_id: str, plan: dict[str, Any], params: dict[str, Any]) -> None:
    """Stop an approved run when the object is not the one on its approval card."""
    card = approved_preview(op_id)
    if card is None:
        return
    shown = card.get("object") or (card.get("blast_radius") or {}).get("object")
    live = _card_object(plan, params)
    if not isinstance(shown, dict) or any(
        key not in shown or shown[key] != value for key, value in live.items()
    ):
        raise ModelEndpointError(
            f"The {_label(params)} is not in the state that the approval request shows, so "
            "MEHO changed nothing. Send a new request."
        )


async def _write(
    op_id: str,
    params: dict[str, Any],
    plan: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[Any]],
) -> tuple[dict[str, Any], Any]:
    """Plan, compare with the approval, send. Once more when the object changed meanwhile.

    HTTP 409 means that the API server changed nothing: the object is newer
    than the one MEHO read, or somebody else has just created it.
    """
    for _ in range(_ATTEMPTS):
        planned = await plan()
        _check_card(op_id, planned, params)
        if planned["action"] == "none":
            return planned, None
        try:
            return planned, await send(planned)
        except client.ApiException as exc:
            if exc.status != 409:
                raise
            conflict = exc
    raise ModelEndpointError(
        f"The {_label(params)} changed each time before MEHO could write "
        f"({_ATTEMPTS} times), so nothing was changed. Call again."
    ) from conflict


def _shown_changes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"field": param, "from": old, "to": new} for param, (old, new) in plan["changes"].items()
    ]


async def k8s_pais_model_endpoint_set(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.model_endpoint.set``."""
    api_client = await connector._get_api_client(target, operator)
    custom = client.CustomObjectsApi(api_client)

    async def _send(plan: dict[str, Any]) -> Any:
        spec = _spec_patch({param: new for param, (_, new) in plan["changes"].items()})
        # Strict: a field this release does not know is an error, never dropped.
        options: dict[str, Any] = {"field_manager": FIELD_MANAGER, "field_validation": "Strict"}
        if plan["action"] == "create":
            body = {
                "apiVersion": f"{MODEL_ENDPOINT.group}/{MODEL_ENDPOINT.versions[0]}",
                "kind": MODEL_ENDPOINT.kind,
                "metadata": {"name": params["name"], "namespace": params["namespace"]},
                "spec": spec,
            }
            return await custom.create_namespaced_custom_object(
                **_place(params), body=body, **options
            )
        options["_content_type"] = "application/merge-patch+json"
        return await custom.patch_namespaced_custom_object(
            **_place(params),
            name=params["name"],
            body={
                "metadata": {"resourceVersion": plan["identity"]["resource_version"]},
                "spec": spec,
            },
            **options,
        )

    plan, stored = await _write(
        SET_OP_ID, params, lambda: _plan_set(VksApi(api_client), params), _send
    )
    identity = plan["identity"]
    if plan["action"] != "none":
        try:
            identity = _identity(stored, _label(params))
        except (VksAnswerError, AttributeError, KeyError, TypeError) as exc:
            raise VksAnswerError(
                f"The API server took the {_label(params)} but sent no valid object back. The "
                f"change may have been made: read {_LIST_OP_ID} before you call again."
            ) from exc
    return {
        "namespace": params["namespace"],
        "name": params["name"],
        "action": {"create": "created", "change": "changed", "none": "unchanged"}[plan["action"]],
        "changes": _shown_changes(plan),
        "uid": identity["uid"],
        "generation": identity["generation"],
        "status_read": _LIST_OP_ID,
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
            **_place(params),
            name=params["name"],
            body=client.V1DeleteOptions(
                preconditions=client.V1Preconditions(
                    uid=identity["uid"], resource_version=identity["resource_version"]
                )
            ),
        )

    plan, _ = await _write(
        DELETE_OP_ID, params, lambda: _plan_delete(VksApi(api_client), params), _send
    )
    return {
        "namespace": params["namespace"],
        "name": params["name"],
        "uid": plan["identity"]["uid"],
        "accepted": True,
        "status_read": _LIST_OP_ID,
    }


async def _preview_api(ctx: PreviewContext) -> VksApi | None:
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector

    if not isinstance(ctx.connector_instance, KubernetesConnector) or ctx.target is None:
        return None
    return VksApi(await ctx.connector_instance._get_api_client(ctx.target, ctx.operator))


async def _set_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """The approval card of ``set``: old and new value of each field that changes."""
    api = await _preview_api(ctx)
    if api is None:
        return None
    plan = await _plan_set(api, ctx.params)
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
    return {
        "resource": "model_endpoint",
        "action": plan["action"],
        "object": _card_object(plan, ctx.params),
        "changes": _shown_changes(plan),
        "effect": effect,
    }


async def _set_park_check(ctx: PreviewContext) -> ValueError | None:
    """Refuse a call that can only fail before a person has to approve it."""
    api = await _preview_api(ctx)
    if api is None:
        return ModelEndpointError("MEHO has no connection to the target, so it cannot check it.")
    try:
        await _plan_set(api, ctx.params)
    except (ModelEndpointError, VksNameError) as exc:
        return exc
    except (VksNotServedError, VksAnswerError) as exc:
        return ModelEndpointError(str(exc))
    except client.ApiException as exc:
        return ModelEndpointError(
            f"The API server answered HTTP {exc.status} when MEHO read the "
            f"{_label(ctx.params)}, so MEHO cannot say what the call would change."
        )
    return None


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
    api = await _preview_api(ctx)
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
            "object": {**_card_object(plan, ctx.params), **{key: row[key] for key in shown}},
            "children": children,
            "irreversibility": "permanent",
            "recovery": (
                "Create the endpoint again. MEHO does not keep the extra settings of the model "
                "server (command line, environment, image)."
            ),
        },
    }


register_preview_builder(SET_OP_ID, _set_preview)
register_park_check(SET_OP_ID, _set_park_check)
register_preview_builder(DELETE_OP_ID, _delete_preview, blast_radius=True)


def _text(description: str, *, null: bool = False, longest: int = 253) -> dict[str, Any]:
    return {
        "type": ["string", "null"] if null else "string",
        "minLength": 1,
        "maxLength": longest,
        "pattern": r"^\S+\Z",
        "description": description,
    }


_ENDPOINT_NAME: Final[dict[str, Any]] = {
    "namespace": _text("vSphere namespace of the endpoint.", longest=63),
    "name": _text("Name of the endpoint object, as k8s.pais.model_endpoint.list shows it."),
}

_SET_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        **_ENDPOINT_NAME,
        "model": {
            **_text("The model's place in the registry: host, path and tag.", longest=1024),
            # No scheme and no login: "@" only starts a digest.
            "pattern": r"^(?!.*://)[^\s@]+(@sha256:[0-9a-f]{64})?\Z",
            "x-meho-caller-address": True,
        },
        "registry_login": _text(
            "Name of the Kubernetes Secret in this namespace with the registry login. Only the "
            "name, never a password. null: no login.",
            null=True,
        ),
        "model_id": _text("The model name that clients use in API calls."),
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
        "vm_class": _text("VM class of its nodes, often a GPU class."),
        "storage_class": _text("Storage class of its nodes."),
        "zone": _text("vSphere Zone. null: the default of the namespace.", null=True),
    },
    "required": ["namespace", "name"],
    "anyOf": [{"required": [param]} for param in _SPEC_PATHS],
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


def _answer(properties: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "namespace": {"type": "string", "description": "vSphere namespace of the endpoint."},
        "name": {"type": "string", "description": "Name of the endpoint."},
        "uid": {"type": "string", "description": "Kubernetes id of the object."},
        **properties,
        "status_read": {
            "type": "string",
            "const": _LIST_OP_ID,
            "description": "The operation that shows how far the vendor is.",
        },
    }
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


_VALUE: Final[dict[str, Any]] = {"type": ["string", "integer", "null"]}
_SET_ANSWER = _answer(
    {
        "action": {
            "type": "string",
            "enum": ["created", "changed", "unchanged"],
            "description": "What the call did to the object. The model is not ready yet.",
        },
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string", "description": "The parameter."},
                    "from": {**_VALUE, "description": "The value before. Null: not set."},
                    "to": {**_VALUE, "description": "The value now. Null: not set."},
                },
                "required": ["field", "from", "to"],
                "additionalProperties": False,
            },
            "description": "One entry per field that changed.",
        },
        "generation": {"type": "integer", "description": "Version of the spec after the call."},
    }
)
_DELETE_ANSWER = _answer(
    {
        "accepted": {
            "type": "boolean",
            "description": "The delete has started. The endpoint can still be there for a while.",
        }
    }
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
