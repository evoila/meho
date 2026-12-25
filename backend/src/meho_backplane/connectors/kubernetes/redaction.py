# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Structural read-side redaction of Kubernetes ``Secret`` payloads (#3501).

The connector-boundary Tier-1 engine (``redaction/``) matches only
**labelled** secret shapes inside string leaves (``password=…``,
``Bearer …``). A Kubernetes ``Secret`` object's payload is the opposite
shape: arbitrary, operator-chosen keys (``tls.key``, an app token, a
``.dockerconfigjson`` blob) whose base64 ``data`` values carry no in-leaf
label the pattern engine can key on. So a read that returns a ``Secret``
object would leak every value verbatim unless a value happened to match a
named credential pattern -- exactly the read-side payload gap
that a review of the visitor tenant surfaced.

This module is the k8s per-connector redactor (the same shape as
``connectors/keycloak/redaction.py`` and ``connectors/rabbitmq/redact.py``):
a pure, structural walk that recognises a ``Secret`` by its ``kind`` and
replaces **every** ``data`` / ``stringData`` value with a fixed
placeholder carrying a short keyed fingerprint -- regardless of whether
the value matches any pattern. Key names are preserved so a read still
answers "which keys does this Secret carry?"; the fingerprint lets a
caller correlate two reads of the same value without ever seeing the
bytes. It is the string the redaction engine's ``hash`` action writes
(``hmac-sha256:`` plus 12 hex characters of HMAC-SHA256 under the server
key), so it cannot be computed again from a guessed value.

Where it runs
=============

Applied inside the connector's own read path, before the value reaches
the JSONFlux reducer / result handle, the audit row, or the broadcast
feed. It is wired into ``ops_customresource.custom_resource_row``, which
``k8s.cr.list`` / ``k8s.cr.info`` share, for any object whose ``kind`` is
``Secret``. Those two ops read core objects too: with ``group=""`` they
read the core ``/api/v1`` path, so ``plural="secrets"`` returns core
Secrets, and this walk masks their values. The dedicated way to look at
core Secrets is ``k8s.secret.list`` / ``k8s.secret.info``
(``ops_secret_list.py``). They build their answer from names only and
run this walk over it as a second net.

The flight recorder's Kubernetes transport hook (``_wire_span.py``,
#3841) runs the same walk over every JSON request and response body
before the body reaches the recorder, so a ``k8s.apply`` of a Secret or
a ``k8s.cr.*`` read of one never records a value either. On a Secret
the walk also replaces every ``metadata.annotations`` value (keys kept),
because deploy tools can copy the whole manifest into an annotation.

The walk also masks the values of a ``kind: HelmChart`` object (the k3s /
RKE2 ``helm.cattle.io/v1`` resource, and the items of a ``HelmChartList``).
Its ``spec.valuesContent`` text and every value of its ``spec.set`` map
are the Helm values of an install, which often hold passwords. Each is
replaced by the same placeholder plus fingerprint; the ``set`` keys stay. A
``HelmChart`` made with ``kubectl apply`` also carries its whole manifest,
values included, in the last-applied annotation, so every
``metadata.annotations`` value of a chart is replaced too (keys kept),
as on a Secret. So a ``k8s.meho.release.info`` read of the MEHO chart, or
a ``k8s.cr.info`` of any ``HelmChart``, records and returns no values text.
A ``kind: HelmChartConfig`` object (the same API group: it overrides the
values of a packaged chart) and the items of a ``HelmChartConfigList`` are
masked the same way.

The walk also masks the VKS cluster kinds (Cluster API and the older
``TanzuKubernetesCluster``), which can hold a proxy login. On a ``Cluster``
every topology variable value is replaced, except the names of the VM class
and the storage class. On a ``ClusterClass`` the default and example of each
variable and the values of its patches are replaced, and on a
``TanzuKubernetesCluster`` the proxy settings. Their annotation values are
replaced too, as on a Secret. A ``Cluster`` of another vendor's API group is
not touched.

The two kinds of VMware Private AI Services are masked the same way
(:data:`_PAIS_VALUE_FIELDS`): the database login and the runtime settings of a
``PAISConfiguration``, and the environment variables and command line of the
model server of a ``ModelEndpoint``. The names of the fields and of the
environment variables stay.

A VM Service ``VirtualMachine`` (``vmoperator.vmware.com``) can hold a start
script and settings with passwords in ``spec.bootstrap``. Every value in there
is replaced, and the keys stay.

Note on the current CR projection: ``custom_resource_row`` otherwise
keeps only ``metadata`` + bounded ``.spec`` / ``.status`` excerpts and
drops every other top-level field, and a ``Secret`` has no ``.spec`` --
so before this module a CR read of a ``Secret`` returned no ``data`` at
all. This redactor lets the projection surface the ``data`` /
``stringData`` **key inventory** (values redacted) instead, which is
both safe and more useful than silently dropping it. ``k8s.secret.read_to_ref`` (#3496) is
unaffected: it returns only a Vault ``secret_ref`` + a SHA-256, never a
``data`` map, so there is nothing here for this walk to match.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from meho_backplane.redaction.engine import hash_replacement

__all__ = [
    "HELM_CHART_CONFIG_KIND",
    "HELM_CHART_CONFIG_LIST_KIND",
    "HELM_CHART_KIND",
    "HELM_CHART_KINDS",
    "HELM_CHART_LIST_KIND",
    "HELM_CHART_VALUE_FIELDS",
    "LAST_APPLIED_ANNOTATION",
    "PAIS_KINDS",
    "REDACTED_PREFIX",
    "SECRET_DATA_FIELDS",
    "SECRET_KIND",
    "SECRET_LIST_KIND",
    "VIRTUAL_MACHINE_KIND",
    "redact_kubernetes_payload",
    "redact_secret_value",
]

#: The ``kind`` field value that marks a Kubernetes ``Secret`` object.
#: Matched case-sensitively -- the API server always emits the canonical
#: ``"Secret"`` casing, and a case-insensitive match risks colliding with
#: an unrelated custom resource whose kind merely spells the word.
SECRET_KIND = "Secret"

#: The ``kind`` of the envelope the API server returns for a Secret list
#: (``GET .../secrets``). Its ``items`` carry no ``kind`` of their own, so
#: the walk treats every kind-less item of such an envelope as a Secret.
SECRET_LIST_KIND = "SecretList"

#: The annotation ``kubectl apply`` writes with the full last manifest. On
#: a Secret it repeats every ``data`` / ``stringData`` value, and on a
#: HelmChart its Helm values. The walk redacts every annotation value on a
#: Secret and on a HelmChart (this one included); the CR row projection
#: also leaves this one out on every kind.
LAST_APPLIED_ANNOTATION = "kubectl.kubernetes.io/last-applied-configuration"

#: The two maps on a ``Secret`` whose values are secret material:
#: ``data`` (base64-encoded) and ``stringData`` (write-only plaintext,
#: which the API server normally folds into ``data`` but which a read of
#: an in-flight apply could still surface).
SECRET_DATA_FIELDS: tuple[str, ...] = ("data", "stringData")

#: The ``kind`` of the k3s / RKE2 ``helm.cattle.io/v1`` chart object and of
#: its list envelope. Its items carry no ``kind`` of their own either.
HELM_CHART_KIND = "HelmChart"
HELM_CHART_LIST_KIND = "HelmChartList"

#: The ``kind`` of the k3s / RKE2 object that overrides the Helm values of
#: a packaged chart, and of its list envelope. Its ``spec.valuesContent``
#: holds Helm values like a ``HelmChart``'s.
HELM_CHART_CONFIG_KIND = "HelmChartConfig"
HELM_CHART_CONFIG_LIST_KIND = "HelmChartConfigList"

#: The kinds whose Helm values the walk masks.
HELM_CHART_KINDS: frozenset[str] = frozenset({HELM_CHART_KIND, HELM_CHART_CONFIG_KIND})

#: The two ``spec`` fields of a ``HelmChart`` that hold Helm values:
#: ``valuesContent`` (one YAML text) and ``set`` (a map of single values).
HELM_CHART_VALUE_FIELDS: tuple[str, ...] = ("valuesContent", "set")

#: The kinds of a VKS cluster and of the class it is built from, and the API
#: groups they are in. Other products have a ``Cluster`` kind too.
_CLUSTER_KINDS: frozenset[str] = frozenset({"Cluster", "TanzuKubernetesCluster"})
_CLUSTER_CLASS_KIND = "ClusterClass"
_VKS_API_GROUPS: frozenset[str] = frozenset({"cluster.x-k8s.io", "run.tanzu.vmware.com"})

#: Cluster variables whose value is only the name of a class.
_SAFE_CLUSTER_VARIABLES: frozenset[str] = frozenset({"vmClass", "storageClass"})

#: The fields of a ``ClusterClass`` that hold a value for a cluster: of a
#: variable (``default``, ``example``) and of a patch (``value``, ``valueFrom``).
_CLUSTER_CLASS_VALUE_FIELDS: frozenset[str] = frozenset(
    {"default", "example", "value", "valueFrom"}
)

#: The kinds of VMware Private AI Services and their API group.
_PAIS_API_GROUP = "pais.vmware.com"
PAIS_KINDS: frozenset[str] = frozenset({"PAISConfiguration", "ModelEndpoint"})

#: The fields of these kinds that can hold a secret, at any depth. From the
#: vendor's API reference 3.1.0: ``cliArgs`` and ``envVars`` are in
#: ``inferenceServerCustomization``, and ``clusterPolicySpec`` holds the Helm
#: values of the GPU operator as one text. ``env``, ``envVars``, ``proxy`` and
#: ``credentials`` are masked wherever they are.
_PAIS_VALUE_FIELDS: frozenset[str] = frozenset(
    {
        "clusterPolicySpec",
        "credentials",
        "database",
        "env",
        "envVars",
        "inferenceServerCustomization",
        "llmTraces",
        "overrides",
        "proxy",
        "runtimeConfig",
    }
)
_ENV_FIELDS: frozenset[str] = frozenset({"env", "envVars"})

#: The virtual machine of VM Service and its API group. Its ``bootstrap`` can hold
#: a cloud-init file, commands and OVF properties as plain text.
VIRTUAL_MACHINE_KIND = "VirtualMachine"
_VM_API_GROUP = "vmoperator.vmware.com"

#: The ``kind`` of a kind-less item, by the ``kind`` of its list envelope.
_LIST_ITEM_KINDS: dict[str, str] = {
    SECRET_LIST_KIND: SECRET_KIND,
    HELM_CHART_LIST_KIND: HELM_CHART_KIND,
    HELM_CHART_CONFIG_LIST_KIND: HELM_CHART_CONFIG_KIND,
    "ClusterList": "Cluster",
    "TanzuKubernetesClusterList": "TanzuKubernetesCluster",
    "ClusterClassList": _CLUSTER_CLASS_KIND,
    "PAISConfigurationList": "PAISConfiguration",
    "ModelEndpointList": "ModelEndpoint",
    "VirtualMachineList": VIRTUAL_MACHINE_KIND,
}

#: Fixed marker written in place of a Secret value. Non-empty (rather
#: than dropping the key) so a caller sees a value *existed*; carries a
#: keyed fingerprint so two reads of the same value are correlatable.
REDACTED_PREFIX = "[REDACTED:k8s-secret"


def redact_secret_value(value: Any) -> str:
    """Return the fixed placeholder + short keyed fingerprint for *value*.

    The fingerprint is the redaction engine's ``hash`` action string
    (:func:`~meho_backplane.redaction.engine.hash_replacement`):
    ``hmac-sha256:`` and 12 hex characters of HMAC-SHA256 under the
    server key. It is taken over the value **as stored** -- base64 text
    for a ``data`` entry, plaintext for a ``stringData`` entry -- so it is
    stable across reads of the same Secret inside one install. Without
    the server key it cannot be computed again from a guessed value, so a
    short or common value stays hidden. A non-string value (a malformed
    Secret) is coerced with ``str`` before hashing so the walk never
    raises on unexpected shapes.
    """
    text = value if isinstance(value, str) else str(value)
    return f"{REDACTED_PREFIX};{hash_replacement(text)}]"


def redact_kubernetes_payload(value: Any) -> Any:
    """Return *value* with every ``kind: Secret`` object's data redacted.

    Recursively walks dicts and lists. A mapping is treated as a
    Kubernetes ``Secret`` when its ``kind`` equals :data:`SECRET_KIND`, or
    when it has no ``kind`` and sits in the ``items`` of a
    :data:`SECRET_LIST_KIND` envelope (the shape ``GET .../secrets``
    returns). Each value of its ``data`` / ``stringData`` maps is replaced
    via :func:`redact_secret_value` (key names kept), and so is every
    value of its ``metadata.annotations`` (annotation keys kept). Deploy
    tools can copy the whole manifest into an annotation (for example
    :data:`LAST_APPLIED_ANNOTATION`), so no annotation value on a Secret
    is shown.
    A mapping whose ``kind`` is in :data:`HELM_CHART_KINDS` (or a kind-less
    item of a :data:`HELM_CHART_LIST_KIND` or
    :data:`HELM_CHART_CONFIG_LIST_KIND` envelope) gets its
    ``spec.valuesContent`` and every ``spec.set`` value replaced the same
    way (:data:`HELM_CHART_VALUE_FIELDS`); the ``set`` keys stay. Its
    ``metadata.annotations`` values are replaced like a Secret's, because
    the last-applied annotation repeats the whole chart, values included.
    A VKS ``Cluster``, ``TanzuKubernetesCluster`` or ``ClusterClass`` gets its
    variable, proxy and patch values and its annotation values replaced, and a
    Private AI Services object the fields of :data:`_PAIS_VALUE_FIELDS`. A VM
    Service ``VirtualMachine`` gets every value of its ``bootstrap`` replaced.
    Every other value is walked so a ``Secret`` nested inside a
    ``List``-kind envelope or a ``k8s.cr.list`` ``items`` array is still
    caught. Scalars pass through unchanged. The input is never mutated --
    a new structure is returned, so a half-redacted object can never be
    left aliased elsewhere.
    """
    return _walk(value, implied_kind=None)


def _walk(value: Any, *, implied_kind: str | None) -> Any:
    if isinstance(value, dict):
        kind = value.get("kind")
        if kind is None:
            kind = implied_kind
        is_secret = kind == SECRET_KIND
        is_chart = kind in HELM_CHART_KINDS
        mask_part = _vks_mask(value, kind) or _pais_mask(value, kind) or _vm_mask(value, kind)
        out: dict[Any, Any] = {}
        for key, item in value.items():
            if is_secret and key in SECRET_DATA_FIELDS and isinstance(item, dict):
                out[key] = {
                    inner_key: redact_secret_value(inner_val)
                    for inner_key, inner_val in item.items()
                }
            elif (
                (is_secret or is_chart or mask_part)
                and key == "metadata"
                and isinstance(item, dict)
            ):
                out[key] = _redact_metadata(item)
            elif mask_part and key in ("spec", "status"):
                out[key] = mask_part(_walk(item, implied_kind=None))
            elif is_chart and key == "spec" and isinstance(item, dict):
                out[key] = _redact_chart_spec(item)
            elif key == "items" and isinstance(item, list):
                item_kind = _LIST_ITEM_KINDS.get(kind) if isinstance(kind, str) else None
                out[key] = [_walk(entry, implied_kind=item_kind) for entry in item]
            else:
                out[key] = _walk(item, implied_kind=None)
        return out
    if isinstance(value, list):
        return [_walk(item, implied_kind=None) for item in value]
    return value


def _redact_chart_spec(spec: dict[Any, Any]) -> dict[Any, Any]:
    """Copy a ``HelmChart`` ``spec`` with every Helm value redacted.

    ``valuesContent`` becomes one placeholder. ``set`` keeps its keys and
    gets a placeholder per value. The other fields are walked as usual.
    """
    out: dict[Any, Any] = {}
    for key, item in spec.items():
        if key not in HELM_CHART_VALUE_FIELDS or item is None:
            out[key] = _walk(item, implied_kind=None)
        elif isinstance(item, dict):
            out[key] = {inner_key: redact_secret_value(val) for inner_key, val in item.items()}
        else:
            out[key] = redact_secret_value(item)
    return out


def _vks_mask(value: dict[Any, Any], kind: Any) -> Callable[[Any], Any] | None:
    """The mask for the ``spec`` and ``status`` of a VKS kind, ``None`` for any other object.

    An object that does not say its API group counts as a VKS one.
    """
    api_version = value.get("apiVersion")
    if isinstance(api_version, str) and api_version.split("/")[0] not in _VKS_API_GROUPS:
        return None
    if kind == _CLUSTER_CLASS_KIND:
        return _mask_cluster_class
    return _mask_cluster if kind in _CLUSTER_KINDS else None


def _mask_cluster(value: Any) -> Any:
    """Copy a part of a cluster with its variable values and proxy settings redacted."""
    if isinstance(value, list):
        return [_mask_cluster(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[Any, Any] = {}
    for key, item in value.items():
        if key == "variables":
            out[key] = _mask_variables(item)
        elif key == "proxy":
            out[key] = _mask_values(item)
        else:
            out[key] = _mask_cluster(item)
    return out


def _mask_variables(value: Any) -> Any:
    """Redact a variable list, or the ``overrides`` list of a node pool."""
    if isinstance(value, list):
        return [_mask_variable(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _mask_variables(item) if key == "overrides" else _mask_values(item)
            for key, item in value.items()
        }
    return _mask_values(value)


def _mask_variable(variable: Any) -> Any:
    if not isinstance(variable, dict):
        return _mask_values(variable)
    name, value = variable.get("name"), variable.get("value")
    if isinstance(name, str) and name in _SAFE_CLUSTER_VARIABLES and isinstance(value, str):
        return dict(variable)
    return {
        key: item
        if key in ("name", "definitionFrom") and isinstance(item, str)
        else _mask_values(item)
        for key, item in variable.items()
    }


def _mask_cluster_class(value: Any) -> Any:
    """Copy a part of a cluster class with every value it gives to a cluster redacted."""
    if isinstance(value, list):
        return [_mask_cluster_class(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[Any, Any] = {}
    for key, item in value.items():
        if key == "properties" and isinstance(item, dict):
            # The keys here are names chosen by the author, for example "default".
            out[key] = {name: _mask_cluster_class(schema) for name, schema in item.items()}
        elif key in _CLUSTER_CLASS_VALUE_FIELDS:
            out[key] = _mask_values(item)
        else:
            out[key] = _mask_cluster_class(item)
    return out


def _pais_mask(value: dict[Any, Any], kind: Any) -> Callable[[Any], Any] | None:
    """The mask for the ``spec`` and ``status`` of a Private AI Services kind, else ``None``.

    An object that does not say its API group counts as one of these.
    """
    api_version = value.get("apiVersion")
    if isinstance(api_version, str) and api_version.split("/")[0] != _PAIS_API_GROUP:
        return None
    return _mask_pais if kind in PAIS_KINDS else None


def _mask_pais(value: Any) -> Any:
    """Copy a part of a Private AI Services object with its secret-bearing fields redacted."""
    if isinstance(value, list):
        return [_mask_pais(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: _mask_every_value(item, is_env=key in _ENV_FIELDS)
        if key in _PAIS_VALUE_FIELDS
        else _mask_pais(item)
        for key, item in value.items()
    }


def _vm_mask(value: dict[Any, Any], kind: Any) -> Callable[[Any], Any] | None:
    """The mask for the ``spec`` and ``status`` of a VM Service virtual machine, else ``None``.

    Other products have this kind too. An object that does not say its API
    group counts as one of VM Service.
    """
    api_version = value.get("apiVersion")
    if isinstance(api_version, str) and api_version.split("/")[0] != _VM_API_GROUP:
        return None
    return _mask_vm if kind == VIRTUAL_MACHINE_KIND else None


def _mask_vm(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {
        key: _mask_every_value(item) if key == "bootstrap" else item for key, item in value.items()
    }


def _mask_every_value(value: Any, *, is_env: bool = False) -> Any:
    """Redact every value in *value*, at any depth. The keys stay.

    With *is_env*, *value* is a list of environment variables: the ``name``
    of each one stays too.
    """
    if isinstance(value, list):
        return [_mask_every_value(item, is_env=is_env) for item in value]
    if not isinstance(value, dict):
        return _mask_values(value)
    return {
        key: item
        if is_env and key == "name" and isinstance(item, str)
        else _mask_every_value(item, is_env=key in _ENV_FIELDS)
        for key, item in value.items()
    }


def _mask_values(value: Any) -> Any:
    """Redact *value*. An object keeps its first level of keys; ``None`` stays."""
    if isinstance(value, dict):
        return {key: redact_secret_value(item) for key, item in value.items()}
    return None if value is None else redact_secret_value(value)


def _redact_metadata(metadata: dict[Any, Any]) -> dict[Any, Any]:
    """Copy the ``metadata`` of an object that is masked, with every annotation value redacted.

    Annotation keys stay, so a read still shows which annotations exist.
    """
    out: dict[Any, Any] = _walk(metadata, implied_kind=None)
    annotations = out.get("annotations")
    if isinstance(annotations, dict):
        out["annotations"] = {key: redact_secret_value(value) for key, value in annotations.items()}
    return out
