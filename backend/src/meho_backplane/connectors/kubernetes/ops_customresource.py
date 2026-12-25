# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Custom-resource read ops -- ``k8s.crd.list`` / ``k8s.cr.list`` / ``k8s.cr.info``.

Connector read-op coverage wave 2 (#2830 of Initiative #2833). On
GitOps-heavy clusters the operationally interesting state lives in
custom resources (MetalLB ``IPAddressPool``, cert-manager
``Certificate``, ESO ``ExternalSecret``, Argo / Flux) -- and while
``k8s.apply`` could already *write* a CR through the dynamic client, no
op could *read* one back. These three ops close that gap generically,
without a per-CRD typed op:

* ``k8s.crd.list`` -- ``ApiextensionsV1Api.list_custom_resource_definition``.
  One row per CRD with ``{group, kind, plural, scope, versions}`` so the
  agent can discover the ``group`` / ``version`` / ``plural`` triple a
  ``k8s.cr.*`` call needs.
* ``k8s.cr.list`` -- generic list over ``CustomObjectsApi``:
  ``list_namespaced_custom_object`` when a ``namespace`` is supplied,
  ``list_cluster_custom_object`` otherwise (which lists a namespaced CRD
  across every namespace, or the objects of a cluster-scoped CRD).
* ``k8s.cr.info`` -- generic single-object read:
  ``get_namespaced_custom_object`` / ``get_cluster_custom_object``.

CustomObjectsApi returns **plain dicts** (custom resources have no
generated typed model), so the CR projection walks dict keys rather than
model attributes. Every CR object is projected through
:func:`custom_resource_row`, which keeps the result **bounded**: the
operator-relevant metadata identifiers plus a JSON-serialised, byte-
capped excerpt of ``.spec`` (:data:`CR_SPEC_EXCERPT_MAX_BYTES`). A large
Argo ``Application`` or cert-manager ``Certificate`` spec cannot blow
the result envelope; when the excerpt is truncated, ``spec_truncated``
is ``true`` and the excerpt is a preview (not parseable JSON). The
truncation rule is documented in each op's ``llm_instructions``.
``.status`` gets the same capped excerpt, and annotations are kept with
capped values minus the last-applied copy of the manifest (#3878); on a
``Secret`` and on a ``HelmChart`` every annotation value is the redacted
placeholder, and a ``HelmChart``'s Helm values (``spec.valuesContent``,
every ``spec.set`` value) are placeholders in the spec excerpt. The
verbose ``metadata.managedFields`` block (server-side-apply carries huge
ones) is dropped from the projection entirely.

Helpers (:func:`crd_row`, :func:`crd_version_row`,
:func:`custom_resource_row`) are pure functions so the unit tests pin
the wire shape -- including the truncation bound -- without an event
loop. The handlers live as bound methods on
:class:`~meho_backplane.connectors.kubernetes.connector.KubernetesConnector`
(``k8s_crd_list`` / ``k8s_cr_list`` / ``k8s_cr_info``).

References
----------
* Parent task: #2830; parent Initiative: #2833 (read-op coverage wave 2).
* Prior art: ``k8s.apply`` already drives the dynamic client for CR
  writes (:mod:`ops_write_dangerous`); this is the read counterpart.
* k8s CRD API: https://kubernetes.io/docs/reference/kubernetes-api/extend-resources/custom-resource-definition-v1/
* ``kubernetes_asyncio.ApiextensionsV1Api``:
  https://github.com/tomplus/kubernetes_asyncio/blob/master/kubernetes_asyncio/docs/ApiextensionsV1Api.md
* ``kubernetes_asyncio.CustomObjectsApi``:
  https://github.com/tomplus/kubernetes_asyncio/blob/master/kubernetes_asyncio/docs/CustomObjectsApi.md
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.connectors.kubernetes.ops_customresource_fields import (
    ALLOWED_FIELD_ROOTS,
    FIELD_PATH_PATTERN,
    MAX_FIELD_PATHS,
    omitted_top_level_keys,
    select_fields,
)
from meho_backplane.connectors.kubernetes.redaction import (
    HELM_CHART_KINDS,
    HELM_CHART_VALUE_FIELDS,
    LAST_APPLIED_ANNOTATION,
    PAIS_KINDS,
    SECRET_KIND,
    VIRTUAL_MACHINE_KIND,
    redact_kubernetes_payload,
)
from meho_backplane.operations import register_untrusted_text_fields
from meho_backplane.operations._secret_values import reveal_requested
from meho_backplane.redaction.secret_text import hide_secret_text, hide_secret_text_leaves

if TYPE_CHECKING:
    from kubernetes_asyncio.client.models import (
        V1CustomResourceDefinition,
        V1CustomResourceDefinitionVersion,
    )

__all__ = [
    "CR_ANNOTATION_VALUE_MAX_BYTES",
    "CR_SPEC_EXCERPT_MAX_BYTES",
    "CUSTOM_RESOURCE_OPS",
    "K8S_CRD_LIST_LLM_INSTRUCTIONS",
    "K8S_CRD_LIST_PARAMETER_SCHEMA",
    "K8S_CRD_LIST_RESPONSE_SCHEMA",
    "K8S_CR_INFO_LLM_INSTRUCTIONS",
    "K8S_CR_INFO_PARAMETER_SCHEMA",
    "K8S_CR_INFO_RESPONSE_SCHEMA",
    "K8S_CR_LIST_LLM_INSTRUCTIONS",
    "K8S_CR_LIST_PARAMETER_SCHEMA",
    "K8S_CR_LIST_RESPONSE_SCHEMA",
    "OPS",
    "crd_row",
    "crd_version_row",
    "custom_resource_row",
    "custom_resource_rows",
]


#: Byte budget for the JSON-serialised ``.spec`` excerpt on a CR row.
#: Bounds ``k8s.cr.list`` / ``k8s.cr.info`` result sizes so a large CR
#: spec (Argo Application, cert-manager Certificate) cannot blow the
#: envelope. A pre-flight ``IPAddressPool`` spec is well under this, so
#: the target sizing use case never truncates.
CR_SPEC_EXCERPT_MAX_BYTES = 2048

#: Byte cap for each annotation value on a CR row (#3878). Short marker
#: annotations fit whole; a longer value is cut (``annotations_truncated``).
CR_ANNOTATION_VALUE_MAX_BYTES = 256


# ---------------------------------------------------------------------------
# Row-shape helpers -- pure mappings over kubernetes_asyncio models (CRD)
# and over the plain dicts CustomObjectsApi returns (CR).
# ---------------------------------------------------------------------------


def crd_version_row(version: V1CustomResourceDefinitionVersion) -> dict[str, Any]:
    """Project a :class:`V1CustomResourceDefinitionVersion` to {name, served, storage}.

    ``served`` marks the version as reachable via the API; ``storage``
    marks the one version persisted in etcd (exactly one per CRD). The
    schema / subresources blocks are deliberately omitted -- the agent
    needs the ``name`` to build a ``k8s.cr.*`` ``version`` argument, not
    the full OpenAPI schema.
    """
    return {
        "name": version.name,
        "served": version.served,
        "storage": version.storage,
    }


def crd_row(crd: V1CustomResourceDefinition) -> dict[str, Any]:
    """Project a :class:`V1CustomResourceDefinition` into the wire dict shape.

    ``group`` / ``plural`` are exactly the arguments a follow-up
    ``k8s.cr.list`` / ``k8s.cr.info`` call needs; ``versions`` supplies
    the ``version`` argument (pick a ``served`` one, usually the
    ``storage`` version). ``scope`` is 'Namespaced' or 'Cluster' -- it
    tells the agent whether to pass a ``namespace`` to the CR read.
    """
    spec = crd.spec
    names = spec.names if spec is not None else None
    versions = spec.versions if spec is not None else None
    return {
        "group": spec.group if spec is not None else None,
        "kind": names.kind if names is not None else None,
        "plural": names.plural if names is not None else None,
        "scope": spec.scope if spec is not None else None,
        "versions": [crd_version_row(v) for v in (versions or [])],
    }


def _cap_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Return ``(text, truncated)`` with *text* cut to *max_bytes* of valid UTF-8."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _bounded_json_excerpt(value: Any) -> tuple[str | None, bool]:
    """Return ``(excerpt, truncated)`` for a CR's ``.spec`` or ``.status`` block.

    ``value`` is the raw value CustomObjectsApi hands back (typically a
    dict, but any JSON value is possible). It is serialised
    deterministically (``sort_keys``) and capped at
    :data:`CR_SPEC_EXCERPT_MAX_BYTES`. When the serialised form fits, the
    full block round-trips as JSON; when it does not, the excerpt is
    truncated on a UTF-8 byte boundary and ``truncated`` is ``True`` (the
    excerpt is then a preview, not parseable JSON). ``(None, False)``
    when the object has no such block.
    """
    if value is None:
        return None, False
    return _cap_utf8(json.dumps(value, sort_keys=True, default=str), CR_SPEC_EXCERPT_MAX_BYTES)


def _bounded_annotations(annotations: Any, *, reveal: bool) -> tuple[dict[str, str], bool]:
    """Return ``(annotations, truncated)`` for a CR's ``metadata.annotations``.

    Each value is capped at :data:`CR_ANNOTATION_VALUE_MAX_BYTES`;
    ``truncated`` is ``True`` when a value was cut. ``LAST_APPLIED_ANNOTATION``
    is left out: it repeats the whole manifest (on a Secret, every value).
    The secret-named fields in a value are hidden before the cut (a cut text
    may lose the field name). On a reveal (*reveal*) a value that fits stays
    whole; the dispatcher hides it in the default view and the audit copy.
    """
    if not isinstance(annotations, dict):
        return {}, False
    out: dict[str, str] = {}
    truncated = False
    for key, value in annotations.items():
        if key == LAST_APPLIED_ANNOTATION:
            continue
        out[key], cut = _cap_utf8(str(value), CR_ANNOTATION_VALUE_MAX_BYTES)
        if cut or not reveal:
            out[key], cut = _cap_utf8(hide_secret_text(str(value)), CR_ANNOTATION_VALUE_MAX_BYTES)
        truncated = truncated or cut
    return out, truncated


def _excerpt(raw: Any, hidden: Any, *, reveal: bool) -> tuple[str | None, bool]:
    """The excerpt of a ``spec`` or ``status`` block, made from *hidden*.

    On a reveal (*reveal*) an excerpt of *raw* that fits is returned whole:
    the dispatcher hides it in the default view and the audit copy, and a
    person who asked with ``reveal_secret: true`` gets it back. A cut
    excerpt is always made from *hidden*, because the dispatcher cannot
    read a cut text.
    """
    if reveal:
        excerpt, cut = _bounded_json_excerpt(raw)
        if not cut:
            return excerpt, cut
    return _bounded_json_excerpt(hidden)


def _hide_secret_fields(block: Any, *, masked: tuple[str, ...] = ()) -> Any:
    """*block* (a ``spec`` or ``status``) with every secret-named value hidden.

    The values under secret-shaped key names, numbers included, and the
    secret-named fields inside each text value (a YAML or JSON file in a
    string). The excerpt is a JSON string that may be cut, so this runs on
    the data, before the excerpt is made. The top-level keys in *masked*
    already hold the Kubernetes placeholders (the Helm values of a chart)
    and keep them, so their fingerprints stay.
    """
    shown, _ = scrub_secret_named_values(block, hide_numbers=True)
    shown = hide_secret_text_leaves(shown)
    if isinstance(block, dict) and isinstance(shown, dict):
        shown.update({key: block[key] for key in masked if key in block})
    return shown


def _with_hidden_blocks(obj: dict[str, Any], *, is_chart: bool) -> dict[str, Any]:
    """A copy of *obj* with :func:`_hide_secret_fields` run on every readable top-level block."""
    masked = {"spec": HELM_CHART_VALUE_FIELDS} if is_chart else {}
    return {
        **obj,
        **{
            block: _hide_secret_fields(obj[block], masked=masked.get(block, ()))
            for block in ALLOWED_FIELD_ROOTS
            if block in obj
        },
    }


def _keep_raw_where_hidden(raw: Any, view: Any, hidden: Any) -> Any:
    """*hidden*, with the raw value put back where *view* hides it.

    *view* is the dispatcher's default view of *raw*. Where it hides a
    value, the dispatcher also hides it in the audit copy and gives it back
    on a reveal, so the raw value can stay. Everywhere else the value comes
    from *hidden*. Where *view* hides a whole block, the raw block stays;
    where only the shapes differ, *hidden* stays.
    """
    if type(raw) is type(view) and raw == view:
        return hidden
    if isinstance(raw, dict) and isinstance(view, dict) and isinstance(hidden, dict):
        return {
            key: _keep_raw_where_hidden(value, view.get(key), hidden.get(key))
            for key, value in raw.items()
        }
    if (
        isinstance(raw, list)
        and isinstance(view, list)
        and isinstance(hidden, list)
        and len(raw) == len(view) == len(hidden)
    ):
        return [_keep_raw_where_hidden(*items) for items in zip(raw, view, hidden, strict=True)]
    if isinstance(view, dict | list):
        return hidden
    return raw


def _revealed_fields(
    obj: dict[str, Any], hidden: dict[str, Any], paths: list[str]
) -> tuple[dict[str, Any], list[str]]:
    """``(fields, fields_missing)`` of a reveal call.

    A path's value is cut out of its object, so the dispatcher no longer
    sees the names around it (the ``name`` of an env entry, the SNMP
    setting next to a ``community``). So a raw value stays only where the
    dispatcher's default view of ``fields`` hides it; every other value
    comes from *hidden*. The ``k8s.cr`` operations declare no plain fields,
    so this view is the one the dispatcher builds.
    """
    raw_found, missing = select_fields(obj, paths)
    hidden_found, _ = select_fields(hidden, paths)
    view, _ = scrub_secret_named_values({"fields": raw_found}, hide_numbers=True)
    view = hide_secret_text_leaves(view)
    return _keep_raw_where_hidden(raw_found, view["fields"], hidden_found), missing


def custom_resource_row(obj: dict[str, Any], fields: list[str] | None = None) -> dict[str, Any]:
    """Project a raw custom-resource dict into the bounded wire shape.

    Custom resources have no generated typed model, so *obj* is the
    plain dict CustomObjectsApi returns. The projection keeps the
    operator-relevant identifiers (name / namespace / apiVersion / kind /
    creationTimestamp / resourceVersion / uid / labels), the annotations
    with capped values and no last-applied copy (see
    :func:`_bounded_annotations`), and bounded ``.spec`` / ``.status``
    excerpts (see :func:`_bounded_json_excerpt`); the verbose
    ``managedFields`` metadata block is dropped to keep result sizes
    sane. ``namespace`` is ``None`` for a cluster-scoped CR.

    Read-side Secret redaction (#3501): any object whose ``kind`` is
    ``Secret`` is first passed through
    :func:`~meho_backplane.connectors.kubernetes.redaction.redact_kubernetes_payload`,
    which structurally scrubs every ``data`` / ``stringData`` value of a
    ``kind: Secret`` object (regardless of whether it matches a named
    credential pattern). For a ``Secret`` the projection then surfaces
    the **redacted** ``data`` / ``string_data`` key inventory -- so the
    read answers "which keys does this Secret carry?" with a per-value
    keyed fingerprint, never the bytes. The same walk replaces every annotation
    value of a Secret with the placeholder (keys kept).

    A ``kind: HelmChart`` object (k3s / RKE2 ``helm.cattle.io/v1``) goes
    through the same walk: its ``spec.valuesContent`` and every
    ``spec.set`` value are placeholders in the spec excerpt (``set`` keys
    kept), and its annotation values are placeholders too, because Helm
    values and the last-applied copy of the chart often hold passwords.
    A ``kind: HelmChartConfig`` object is masked the same way. A list
    item gets its ``kind`` from the list envelope before it reaches this
    function (``list_items``), so a ``HelmChartList`` or
    ``HelmChartConfigList`` item is masked as well. The two kinds of VMware
    Private AI Services go through the walk too: their database login and
    the environment of their servers are placeholders. So does a VM Service
    ``VirtualMachine``, for every value in its ``bootstrap``. Any other CR gets
    no ``data`` field.

    For every kind, the values under secret-shaped key names in ``spec``
    and ``status`` (numbers included), and the secret-named fields inside
    their text values, are hidden before ``spec_excerpt``,
    ``status_excerpt`` and ``fields`` are built
    (:func:`_hide_secret_fields`). So is a secret-named field inside an
    annotation value, before the value is cut. A reveal keeps what is not
    cut raw, for the dispatcher (:func:`_excerpt`, :func:`_revealed_fields`).
    ``k8s.secret.list`` / ``k8s.secret.info`` are the dedicated way to
    look at a core Secret's key names.

    A cut excerpt names the top-level keys it lost in
    ``spec_omitted_keys`` / ``status_omitted_keys``. *fields* (paths such
    as ``spec.schedule``) are read from the full redacted object, uncut,
    into ``fields``; paths not in the object are in ``fields_missing``.
    """
    kind = obj.get("kind")
    is_secret = kind == SECRET_KIND
    is_chart = kind in HELM_CHART_KINDS
    if is_secret or is_chart or kind in PAIS_KINDS or kind == VIRTUAL_MACHINE_KIND:
        # Only these kinds carry values to scrub; redacting a copy (never the
        # caller's dict) keeps the walk off every other CR.
        obj = redact_kubernetes_payload(obj)
    reveal = reveal_requested()
    hidden = _with_hidden_blocks(obj, is_chart=is_chart)
    metadata = obj.get("metadata") or {}
    excerpt, truncated = _excerpt(obj.get("spec"), hidden.get("spec"), reveal=reveal)
    status_excerpt, status_truncated = _excerpt(
        obj.get("status"), hidden.get("status"), reveal=reveal
    )
    annotations, annotations_truncated = _bounded_annotations(
        metadata.get("annotations"), reveal=reveal
    )
    row: dict[str, Any] = {
        "name": metadata.get("name"),
        "namespace": metadata.get("namespace"),
        "api_version": obj.get("apiVersion"),
        "kind": obj.get("kind"),
        "creation_timestamp": metadata.get("creationTimestamp"),
        "resource_version": metadata.get("resourceVersion"),
        "uid": metadata.get("uid"),
        "labels": metadata.get("labels") or {},
        "annotations": annotations,
        "annotations_truncated": annotations_truncated,
        "spec_excerpt": excerpt,
        "spec_truncated": truncated,
        "status_excerpt": status_excerpt,
        "status_truncated": status_truncated,
    }
    if truncated:
        row["spec_omitted_keys"] = omitted_top_level_keys(
            obj.get("spec"), CR_SPEC_EXCERPT_MAX_BYTES
        )
    if status_truncated:
        row["status_omitted_keys"] = omitted_top_level_keys(
            obj.get("status"), CR_SPEC_EXCERPT_MAX_BYTES
        )
    if fields:
        read = _revealed_fields(obj, hidden, fields) if reveal else select_fields(hidden, fields)
        row["fields"], row["fields_missing"] = read
    if is_secret:
        row["data"] = obj.get("data") or {}
        row["string_data"] = obj.get("stringData") or {}
    return row


# ---------------------------------------------------------------------------
# Op metadata -- shared param blocks, schemas, llm_instructions, rows.
# ---------------------------------------------------------------------------


_GROUP_PARAM: dict[str, Any] = {
    "type": "string",
    "description": (
        "API group of the resource (e.g. ``metallb.io``, "
        "``cert-manager.io``, ``admissionregistration.k8s.io``). From "
        "``k8s.crd.list``'s ``group`` column for a custom resource. Pass "
        "an empty string for the core group (``namespaces``, ``pods``, "
        "``services`` -- version ``v1``)."
    ),
}

_VERSION_PARAM: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "description": (
        "Served API version (e.g. ``v1beta1``, ``v1``). From a "
        "``k8s.crd.list`` row's ``versions[].name`` -- prefer the "
        "``storage`` version."
    ),
}

_PLURAL_PARAM: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "description": (
        "Plural resource name (e.g. ``ipaddresspools``, "
        "``certificates``). From ``k8s.crd.list``'s ``plural`` column -- "
        "NOT the kind."
    ),
}

_CR_NAMESPACE_PARAM: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "description": (
        "Namespace to scope to. Omit for a cluster-scoped resource, or "
        "to list a namespaced resource across every namespace."
    ),
}

_CR_NAME_PARAM: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "description": "Name of the specific custom-resource object to read.",
}


_FIELDS_PARAM: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_FIELD_PATHS,
    "items": {"type": "string", "pattern": FIELD_PATH_PATTERN},
    "description": (
        "Optional paths to read in full, never cut, from ``spec``, "
        "``status``, or supported top-level body fields (``endpoints``, "
        "``ports``, ``subsets``, ``addressType``, ``rules``, ``subjects``, "
        "``roleRef``, ``webhooks`` -- e.g. ``spec.schedule``, "
        "``status.conditions``, ``endpoints``, ``ports``, ``subsets``). "
        "A number picks a list item (``endpoints.0.addresses``). Use it when "
        "``spec_truncated`` or ``status_truncated`` is true or for resources "
        "like EndpointSlice and Endpoints whose data sits at top level. "
        "Values come back in ``fields``; paths not in the object are in "
        "``fields_missing``."
    ),
}


K8S_CRD_LIST_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


K8S_CRD_LIST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "group": {"type": ["string", "null"]},
                    "kind": {"type": ["string", "null"]},
                    "plural": {"type": ["string", "null"]},
                    "scope": {"type": ["string", "null"]},
                    "versions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": ["string", "null"]},
                                "served": {"type": ["boolean", "null"]},
                                "storage": {"type": ["boolean", "null"]},
                            },
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["group", "kind", "plural", "scope", "versions"],
                "additionalProperties": False,
            },
        },
        "total": {"type": "integer"},
    },
    "required": ["rows", "total"],
    "additionalProperties": False,
}


K8S_CRD_LIST_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Call to discover which custom resources a cluster defines "
        "before reading any: 'what CRDs are installed?', 'what's the "
        "group/version/plural for MetalLB IPAddressPools?'. Read-only; "
        "cluster-scoped. The ``group`` / ``versions[].name`` / "
        "``plural`` columns are exactly the arguments a follow-up "
        "``k8s.cr.list`` / ``k8s.cr.info`` needs; ``scope`` tells you "
        "whether to pass a namespace."
    ),
    "parameter_hints": {},
    "output_shape": (
        "{'rows': [{group, kind, plural, scope, versions: [{name, "
        "served, storage}]}], 'total': <int>}. ``scope`` is "
        "'Namespaced' or 'Cluster'. Pick a ``served`` version (usually "
        "the ``storage`` one) for the ``k8s.cr.*`` ``version`` argument."
    ),
}


K8S_CR_LIST_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group": _GROUP_PARAM,
        "version": _VERSION_PARAM,
        "plural": _PLURAL_PARAM,
        "namespace": _CR_NAMESPACE_PARAM,
        "fields": _FIELDS_PARAM,
    },
    "required": ["group", "version", "plural"],
    "additionalProperties": False,
}


_CR_ROW_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": ["string", "null"]},
        "namespace": {"type": ["string", "null"]},
        "api_version": {"type": ["string", "null"]},
        "kind": {"type": ["string", "null"]},
        "creation_timestamp": {"type": ["string", "null"]},
        "resource_version": {"type": ["string", "null"]},
        "uid": {"type": ["string", "null"]},
        "labels": {"type": "object"},
        "annotations": {"type": "object", "additionalProperties": {"type": "string"}},
        "annotations_truncated": {"type": "boolean"},
        "spec_excerpt": {"type": ["string", "null"]},
        "spec_truncated": {"type": "boolean"},
        "status_excerpt": {"type": ["string", "null"]},
        "status_truncated": {"type": "boolean"},
        # Present only when the matching excerpt is cut: the top-level
        # keys that are not whole in it.
        "spec_omitted_keys": {"type": "array", "items": {"type": "string"}},
        "status_omitted_keys": {"type": "array", "items": {"type": "string"}},
        # Present only when the call asked for ``fields``.
        "fields": {"type": "object"},
        "fields_missing": {"type": "array", "items": {"type": "string"}},
        # Present only for a ``kind: Secret`` object (#3501): the redacted
        # ``data`` / ``stringData`` key inventory -- key names kept, every
        # value replaced with a placeholder + keyed fingerprint.
        "data": {"type": "object"},
        "string_data": {"type": "object"},
    },
    "required": [
        "name",
        "namespace",
        "api_version",
        "kind",
        "creation_timestamp",
        "resource_version",
        "uid",
        "labels",
        "annotations",
        "annotations_truncated",
        "spec_excerpt",
        "spec_truncated",
        "status_excerpt",
        "status_truncated",
    ],
    "additionalProperties": False,
}


K8S_CR_LIST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rows": {"type": "array", "items": _CR_ROW_ITEM_SCHEMA},
        "total": {"type": "integer"},
    },
    "required": ["rows", "total"],
    "additionalProperties": False,
}


_CR_ROW_SHAPE = (
    "{name, namespace, api_version, kind, creation_timestamp, "
    "resource_version, uid, labels, annotations, annotations_truncated, "
    "spec_excerpt, spec_truncated, status_excerpt, status_truncated}"
)

_CR_ROW_NOTES = (
    "``spec_excerpt`` / ``status_excerpt`` are the JSON .spec / .status, "
    f"each capped at {CR_SPEC_EXCERPT_MAX_BYTES} bytes; when the matching "
    "``*_truncated`` flag is true the excerpt is a preview (not parseable "
    "JSON), and ``spec_omitted_keys`` / ``status_omitted_keys`` name the "
    "top-level keys that were lost. Pass ``fields`` (e.g. "
    "``['spec.schedule', 'status.conditions']``) to read those paths in "
    "full: they come back in ``fields``, missing ones in "
    "``fields_missing``. ``annotations`` values are cut at "
    f"{CR_ANNOTATION_VALUE_MAX_BYTES} bytes (``annotations_truncated``) "
    "and ``kubectl.kubernetes.io/last-applied-configuration`` is left "
    "out. On a Secret every annotation value is a redacted placeholder "
    "(keys kept). A changed ``resource_version`` means the object changed."
)


K8S_CR_LIST_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Call to read custom-resource objects generically: 'which "
        "MetalLB IPAddressPools are allocated?', 'what cert-manager "
        "Certificates exist?'. Get ``group`` / ``version`` / ``plural`` "
        "from ``k8s.crd.list`` first. Omit ``namespace`` to list a "
        "namespaced CRD across every namespace (or for a cluster-scoped "
        "CRD); pass ``namespace`` to scope. Also reads built-in kinds "
        "no dedicated op covers: ``group: ''`` / ``version: 'v1'`` for "
        "the core group (e.g. ``namespaces``), or a built-in group such "
        "as ``apiregistration.k8s.io`` / ``v1`` / ``apiservices``. "
        "Read-only."
    ),
    "parameter_hints": {
        "group": "API group, e.g. ``metallb.io``. From k8s.crd.list. '' for the core group.",
        "version": "Served version, e.g. ``v1beta1``. From k8s.crd.list.",
        "plural": "Plural name, e.g. ``ipaddresspools``. NOT the kind.",
        "namespace": "Optional; omit for cluster-scoped or all-namespaces listing.",
        "fields": "Optional paths to read uncut, e.g. ['spec.schedule', 'status.conditions'].",
    },
    "output_shape": (f"{{'rows': [{_CR_ROW_SHAPE}], 'total': <int>}}. {_CR_ROW_NOTES}"),
}


K8S_CR_INFO_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group": _GROUP_PARAM,
        "version": _VERSION_PARAM,
        "plural": _PLURAL_PARAM,
        "name": _CR_NAME_PARAM,
        "namespace": _CR_NAMESPACE_PARAM,
        "fields": _FIELDS_PARAM,
    },
    "required": ["group", "version", "plural", "name"],
    "additionalProperties": False,
}


K8S_CR_INFO_RESPONSE_SCHEMA: dict[str, Any] = _CR_ROW_ITEM_SCHEMA


K8S_CR_INFO_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Call to read one named custom-resource object: 'what is the "
        "address range on the metallb-system default IPAddressPool?'. "
        "Get ``group`` / ``version`` / ``plural`` from ``k8s.crd.list``; "
        "pass ``namespace`` for a namespaced CRD, omit it for a "
        "cluster-scoped one. Pass ``group: ''`` / ``version: 'v1'`` "
        "to read a core-group object (e.g. one ``namespaces`` entry). "
        "Read-only."
    ),
    "parameter_hints": {
        "group": "API group, e.g. ``metallb.io``. From k8s.crd.list. '' for the core group.",
        "version": "Served version, e.g. ``v1beta1``. From k8s.crd.list.",
        "plural": "Plural name, e.g. ``ipaddresspools``. NOT the kind.",
        "name": "The object's metadata.name.",
        "namespace": "Required for a namespaced CRD; omit for cluster-scoped.",
        "fields": "Optional paths to read uncut, e.g. ['spec.schedule', 'status.conditions'].",
    },
    "output_shape": (
        f"Single object (not a rows/total envelope): {_CR_ROW_SHAPE}. {_CR_ROW_NOTES}"
    ),
}


CUSTOM_RESOURCE_OPS: tuple[KubernetesOp, ...] = (
    KubernetesOp(
        op_id="k8s.crd.list",
        handler_attr="k8s_crd_list",
        summary="List CustomResourceDefinitions -- group / kind / plural / scope / versions.",
        description=(
            "Calls "
            "``ApiextensionsV1Api.list_custom_resource_definition()`` "
            "and projects each CRD into {group, kind, plural, scope, "
            "versions:[{name, served, storage}]}. The discovery op for "
            "the generic ``k8s.cr.*`` reads -- its group / version / "
            "plural columns are exactly the arguments those ops need. "
            "``scope`` ('Namespaced' / 'Cluster') tells the agent "
            "whether a namespace applies. Cluster-scoped; read-only."
        ),
        parameter_schema=K8S_CRD_LIST_PARAMETER_SCHEMA,
        response_schema=K8S_CRD_LIST_RESPONSE_SCHEMA,
        group_key="custom_resources",
        tags=("read-only", "custom-resource", "crd"),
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
        llm_instructions=K8S_CRD_LIST_LLM_INSTRUCTIONS,
    ),
    KubernetesOp(
        op_id="k8s.cr.list",
        handler_attr="k8s_cr_list",
        summary="List custom-resource objects by group/version/plural -- bounded spec excerpts.",
        description=(
            "Generic custom-resource list over ``CustomObjectsApi``: "
            "``list_namespaced_custom_object(group, version, namespace, "
            "plural)`` when a namespace is supplied, else "
            "``list_cluster_custom_object(group, version, plural)`` "
            "(which lists a namespaced CRD across all namespaces, or a "
            "cluster-scoped CRD's objects). Each object projects to "
            f"{_CR_ROW_SHAPE}. {_CR_ROW_NOTES} Read-only. Get group / version "
            "/ plural from ``k8s.crd.list``. ``group: ''`` reads the "
            "core group under ``/api/{version}`` instead (e.g. "
            "``namespaces``)."
        ),
        parameter_schema=K8S_CR_LIST_PARAMETER_SCHEMA,
        response_schema=K8S_CR_LIST_RESPONSE_SCHEMA,
        group_key="custom_resources",
        tags=("read-only", "custom-resource", "cr"),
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
        llm_instructions=K8S_CR_LIST_LLM_INSTRUCTIONS,
    ),
    KubernetesOp(
        op_id="k8s.cr.info",
        handler_attr="k8s_cr_info",
        summary="Read one named custom-resource object -- bounded spec excerpt.",
        description=(
            "Generic single custom-resource read over "
            "``CustomObjectsApi``: "
            "``get_namespaced_custom_object(group, version, namespace, "
            "plural, name)`` when a namespace is supplied, else "
            "``get_cluster_custom_object(group, version, plural, name)``. "
            f"Returns the single-object projection {_CR_ROW_SHAPE} (not a "
            f"rows/total envelope). {_CR_ROW_NOTES} Read-only; the "
            "counterpart drill-in for a ``k8s.cr.list`` row. "
            "``group: ''`` reads a core-group object under "
            "``/api/{version}`` instead."
        ),
        parameter_schema=K8S_CR_INFO_PARAMETER_SCHEMA,
        response_schema=K8S_CR_INFO_RESPONSE_SCHEMA,
        group_key="custom_resources",
        tags=("read-only", "custom-resource", "cr"),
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
        llm_instructions=K8S_CR_INFO_LLM_INSTRUCTIONS,
    ),
)

# The excerpts and the asked-for ``fields`` mix ids and prose (a condition's
# message, a description), so each of their values is wrapped whole.
for _op_id in ("k8s.cr.list", "k8s.cr.info"):
    register_untrusted_text_fields(
        _op_id, ("annotations", "spec_excerpt", "status_excerpt", "fields")
    )

#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = CUSTOM_RESOURCE_OPS


def custom_resource_rows(
    items: list[dict[str, Any]], fields: list[str] | None = None
) -> list[dict[str, Any]]:
    """Build one :func:`custom_resource_row` for each object in *items*."""
    return [custom_resource_row(obj, fields) for obj in items]
