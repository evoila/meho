# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How MEHO changes one object of Private AI Services on a Supervisor.

:mod:`ops_pais_write` (model endpoints), :mod:`ops_pais_configure` (the
configuration of a namespace) and :mod:`ops_dlvm` (deep learning VMs) say
which fields there are; the work is here.

**An approval belongs to one state of one object.** The card holds the ``uid``
and the ``generation`` of the object, or says that there is none yet. An
approved run that finds anything else changes nothing. Every write carries the
``resourceVersion`` MEHO has just read, so the API server refuses it when the
object changed in between. MEHO then reads and compares again.

A change names only the fields that differ. Every other field stays as it is,
also those MEHO does not show.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from kubernetes_asyncio import client

from meho_backplane.connectors.kubernetes._vks_api import (
    VksAnswerError,
    VksApi,
    VksKind,
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops_pais import PAIS_NEEDS
from meho_backplane.connectors.kubernetes.ops_write_dangerous import FIELD_MANAGER
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.operations._preview import (
    PreviewContext,
    approved_preview,
    register_preview_builder,
)

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = [
    "PaisChangeError",
    "PaisObject",
    "PaisSet",
    "SpecField",
    "answer_schema",
    "card_object",
    "identity_of",
    "place_of",
    "preview_api",
    "read_object",
    "register_set",
    "run_set",
    "set_answer_schema",
    "text_schema",
    "write_object",
]

#: How often MEHO reads the object again when it changed before the write.
_ATTEMPTS: Final[int] = 5


class PaisChangeError(ValueError):
    """The call cannot run as asked. Nothing was changed."""


@dataclass(frozen=True)
class PaisObject:
    """The kind an operation changes, and the read that shows its state."""

    kind: VksKind
    #: What the texts for people call it.
    noun: str
    status_read: str
    #: Which target the kind needs, for the error text.
    needs: str = PAIS_NEEDS

    def label(self, params: dict[str, Any]) -> str:
        return f"{self.noun} {params['namespace']}/{params['name']}"


def _plain(value: Any) -> Any:
    """A single value, as it is. ``None`` for anything else."""
    return value if isinstance(value, str | int) else None


@dataclass(frozen=True)
class SpecField:
    """Where a parameter lives in the ``spec``, and how to turn it into the vendor's form."""

    path: tuple[str, ...]
    write: Callable[[Any], Any] = lambda value: value
    read: Callable[[Any], Any] = _plain

    def current(self, spec: dict[str, Any]) -> Any:
        """The value the object holds, in the form the parameter has. ``None``: not set."""
        value: Any = spec
        for key in self.path:
            if value is None:
                return None
            if not isinstance(value, dict):
                # The write replaces it, so it must not look like "not set".
                raise VksAnswerError(
                    f"The API server sent spec.{'.'.join(self.path)} in a form MEHO cannot read."
                )
            value = value.get(key)
        return None if value is None else self.read(value)


def _nothing_more(params: dict[str, Any]) -> dict[str, Any]:
    return {}


def _nothing_to_refuse(spec: dict[str, Any], wanted: dict[str, Any]) -> None:
    return None


@dataclass(frozen=True)
class PaisSet:
    """One operation that creates an object or changes fields of it."""

    op_id: str
    what: PaisObject
    fields: Mapping[str, SpecField]
    #: The parameters a new object still needs, for the given values.
    missing: Callable[[dict[str, Any]], list[str]]
    #: The approval card's sentence about what the change does.
    effect: Callable[[dict[str, Any]], str]
    #: Raises when the object there cannot take the given values.
    refuse: Callable[[dict[str, Any], dict[str, Any]], None] = _nothing_to_refuse
    #: What a new object gets besides the parameters: ``labels`` and ``spec``.
    start: Callable[[dict[str, Any]], dict[str, Any]] = _nothing_more


def identity_of(obj: dict[str, Any], label: str) -> dict[str, Any]:
    """``uid``, ``generation`` and ``resourceVersion``, which every stored object has."""
    metadata = obj["metadata"]
    uid, version = metadata.get("uid"), metadata.get("resourceVersion")
    generation = metadata.get("generation")
    if not (isinstance(uid, str) and uid and isinstance(version, str) and version) or not (
        isinstance(generation, int) and not isinstance(generation, bool)
    ):
        raise VksAnswerError(f"The API server sent {label} without its uid, version or generation.")
    return {"uid": uid, "generation": generation, "resource_version": version}


async def read_object(
    api: VksApi, what: PaisObject, params: dict[str, Any]
) -> dict[str, Any] | None:
    # ``get`` first: it checks the names before it sends anything.
    found = await api.get(what.kind, namespace=params["namespace"], name=params["name"])
    if found is None:
        await api.require(what.kind, needs=what.needs)
    return found


def place_of(what: PaisObject, plan: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    return {
        "group": what.kind.group,
        "version": plan["version"],
        "namespace": params["namespace"],
        "plural": what.kind.plural,
    }


def card_object(what: PaisObject, plan: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """The object as the approval card names it. The approved run compares it."""
    identity = plan["identity"] or {}
    return {
        "kind": what.kind.kind,
        "namespace": params["namespace"],
        "name": params["name"],
        "uid": identity.get("uid"),
        "generation": identity.get("generation"),
    }


def _check_card(op_id: str, what: PaisObject, plan: dict[str, Any], params: dict[str, Any]) -> None:
    """Stop an approved run when the object is not the one on its approval card."""
    card = approved_preview(op_id)
    if card is None:
        return
    shown = card.get("object") or (card.get("blast_radius") or {}).get("object")
    live = card_object(what, plan, params)
    if not isinstance(shown, dict) or any(
        key not in shown or shown[key] != value for key, value in live.items()
    ):
        raise PaisChangeError(
            f"The {what.label(params)} is not in the state that the approval request shows, so "
            "MEHO changed nothing. Send a new request."
        )


async def write_object(
    op_id: str,
    what: PaisObject,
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
        _check_card(op_id, what, planned, params)
        if planned["action"] == "none":
            return planned, None
        try:
            return planned, await send(planned)
        except client.ApiException as exc:
            if exc.status != 409:
                raise
            conflict = exc
    raise PaisChangeError(
        f"The {what.label(params)} changed each time before MEHO could write "
        f"({_ATTEMPTS} times), so nothing was changed. Call again."
    ) from conflict


async def preview_api(ctx: PreviewContext) -> VksApi | None:
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector

    if not isinstance(ctx.connector_instance, KubernetesConnector) or ctx.target is None:
        return None
    return VksApi(await ctx.connector_instance._get_api_client(ctx.target, ctx.operator))


# ---------------------------------------------------------------------------
# Create or change
# ---------------------------------------------------------------------------


def _spec_patch(setting: PaisSet, changes: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Add the fields that change to *patch*. ``None`` takes a field away."""
    for param, (_, value) in changes.items():
        spec_field = setting.fields[param]
        *parents, last = spec_field.path
        place = patch
        for key in parents:
            place = place.setdefault(key, {})
        place[last] = None if value is None else spec_field.write(value)
    return patch


async def _plan(setting: PaisSet, api: VksApi, params: dict[str, Any]) -> dict[str, Any]:
    """Read the object and say what the call will do. Changes nothing."""
    label = setting.what.label(params)
    wanted = {param: params[param] for param in setting.fields if param in params}
    found = await read_object(api, setting.what, params)
    version = await api.served_version(setting.what.kind)
    if found is None:
        given = {param: value for param, value in wanted.items() if value is not None}
        if missing := setting.missing(given):
            raise PaisChangeError(
                f"There is no {label} yet. A new one also needs: {', '.join(missing)}."
            )
        changes = {param: (None, value) for param, value in given.items()}
        return {"action": "create", "identity": None, "changes": changes, "version": version}
    identity = identity_of(found, label)
    if found["metadata"].get("deletionTimestamp"):
        raise PaisChangeError(f"The {label} is being deleted. Wait until it is gone.")
    spec = found.get("spec")
    if not isinstance(spec, dict):
        raise VksAnswerError(f"The API server sent {label} without a spec.")
    setting.refuse(spec, wanted)
    changes = {
        param: (old, value)
        for param, value in wanted.items()
        if (old := setting.fields[param].current(spec)) != value
    }
    return {
        "action": "change" if changes else "none",
        "identity": identity,
        "changes": changes,
        "version": version,
    }


def _shown_changes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"field": param, "from": old, "to": new} for param, (old, new) in plan["changes"].items()
    ]


async def run_set(
    setting: PaisSet,
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Create the object, or change the fields that differ."""
    what = setting.what
    api_client = await connector._get_api_client(target, operator)
    custom = client.CustomObjectsApi(api_client)

    async def _send(plan: dict[str, Any]) -> Any:
        # Strict: a field this release does not know is an error, never dropped.
        options: dict[str, Any] = {"field_manager": FIELD_MANAGER, "field_validation": "Strict"}
        if plan["action"] == "create":
            start = setting.start(params)
            metadata = {"name": params["name"], "namespace": params["namespace"]}
            body = {
                "apiVersion": f"{what.kind.group}/{plan['version']}",
                "kind": what.kind.kind,
                "metadata": metadata | ({"labels": start["labels"]} if "labels" in start else {}),
                "spec": _spec_patch(setting, plan["changes"], start.get("spec", {})),
            }
            return await custom.create_namespaced_custom_object(
                **place_of(what, plan, params), body=body, **options
            )
        options["_content_type"] = "application/merge-patch+json"
        return await custom.patch_namespaced_custom_object(
            **place_of(what, plan, params),
            name=params["name"],
            body={
                "metadata": {"resourceVersion": plan["identity"]["resource_version"]},
                "spec": _spec_patch(setting, plan["changes"], {}),
            },
            **options,
        )

    plan, stored = await write_object(
        setting.op_id, what, params, lambda: _plan(setting, VksApi(api_client), params), _send
    )
    identity = plan["identity"]
    if plan["action"] != "none":
        try:
            identity = identity_of(stored, what.label(params))
        except (VksAnswerError, AttributeError, KeyError, TypeError) as exc:
            raise VksAnswerError(
                f"The API server took the {what.label(params)} but sent no valid object back. The "
                f"change may have been made: read {what.status_read} before you call again."
            ) from exc
    return {
        "namespace": params["namespace"],
        "name": params["name"],
        "action": {"create": "created", "change": "changed", "none": "unchanged"}[plan["action"]],
        "changes": _shown_changes(plan),
        "uid": identity["uid"],
        "generation": identity["generation"],
        "status_read": what.status_read,
    }


def register_set(setting: PaisSet, *, fixed: Mapping[str, Any] | None = None) -> None:
    """Give the operation its approval card and its check before the wait.

    *fixed* holds the parameters that the operation itself fills in.
    """

    async def _preview(ctx: PreviewContext) -> dict[str, Any] | None:
        """The approval card: old and new value of each field that changes."""
        api = await preview_api(ctx)
        if api is None:
            return None
        params = {**ctx.params, **(fixed or {})}
        plan = await _plan(setting, api, params)
        return {
            "resource": setting.what.noun.replace(" ", "_"),
            "action": plan["action"],
            "object": card_object(setting.what, plan, params),
            "changes": _shown_changes(plan),
            "effect": setting.effect(plan),
        }

    async def _park_check(ctx: PreviewContext) -> ValueError | None:
        """Refuse a call that can only fail before a person has to approve it."""
        api = await preview_api(ctx)
        if api is None:
            return PaisChangeError("MEHO has no connection to the target, so it cannot check it.")
        params = {**ctx.params, **(fixed or {})}
        try:
            await _plan(setting, api, params)
        except (PaisChangeError, VksNameError) as exc:
            return exc
        except (VksNotServedError, VksAnswerError) as exc:
            return PaisChangeError(str(exc))
        except client.ApiException as exc:
            return PaisChangeError(
                f"The API server answered HTTP {exc.status} when MEHO read the "
                f"{setting.what.label(params)}, so MEHO cannot say what the call would change."
            )
        return None

    register_preview_builder(setting.op_id, _preview)
    register_park_check(setting.op_id, _park_check)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


def text_schema(description: str, *, null: bool = False, longest: int = 253) -> dict[str, Any]:
    """A text parameter without spaces."""
    return {
        "type": ["string", "null"] if null else "string",
        "minLength": 1,
        "maxLength": longest,
        "pattern": r"^\S+\Z",
        "description": description,
    }


def answer_schema(what: PaisObject, properties: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "namespace": {"type": "string", "description": f"vSphere namespace of the {what.noun}."},
        "name": {"type": "string", "description": f"Name of the {what.noun}."},
        "uid": {"type": "string", "description": "Kubernetes id of the object."},
        **properties,
        "status_read": {
            "type": "string",
            "const": what.status_read,
            "description": "The operation that shows how far the vendor is.",
        },
    }
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def set_answer_schema(
    what: PaisObject, *, done: str, actions: tuple[str, ...] = ("created", "changed", "unchanged")
) -> dict[str, Any]:
    """The answer of :func:`run_set`. *done* describes ``action``."""
    value = {
        "type": ["string", "integer", "boolean", "array", "null"],
        "items": {"type": "string"},
    }
    return answer_schema(
        what,
        {
            "action": {
                "type": "string",
                "enum": list(actions),
                "description": done,
            },
            "changes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "description": "The parameter."},
                        "from": {**value, "description": "The value before. Null: not set."},
                        "to": {**value, "description": "The value now. Null: not set."},
                    },
                    "required": ["field", "from", "to"],
                    "additionalProperties": False,
                },
                "description": "One entry per field that changed.",
            },
            "generation": {
                "type": "integer",
                "description": "Version of the spec after the call.",
            },
        },
    )
