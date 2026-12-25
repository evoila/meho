# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read VKS objects from a Supervisor: which versions it serves, every page.

VKS (vSphere Kubernetes Service) clusters are Kubernetes objects on the
Supervisor. Which kinds and versions exist depends on the VKS release:

* Older releases serve ``cluster.x-k8s.io/v1beta1`` only. Newer ones also
  serve ``v1beta2``, and ``v1beta1`` is deprecated.
* The older ``TanzuKubernetesCluster`` kind goes away in newer releases.

So :class:`VksApi` asks the API server what it serves before it reads. A
kind counts as missing only when a good answer does not list it. A 403, a
404 or a timeout is an error and never reads as "there are none".

References
----------
* https://developer.broadcom.com/xapis/vmware-vsphere-kubernetes-service/latest/api-docs.html
* https://github.com/kubernetes-sigs/cluster-api/tree/v1.11.0/config/crd/bases
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kubernetes_asyncio import client

__all__ = [
    "CLUSTER",
    "CLUSTER_CLASS",
    "KUBERNETES_RELEASE",
    "MACHINE",
    "MACHINE_DEPLOYMENT",
    "TANZU_CLUSTER",
    "TANZU_RELEASE",
    "VKS_KINDS",
    "VksAnswerError",
    "VksApi",
    "VksKind",
    "VksNameError",
    "VksNotServedError",
]

#: Objects per list request. Every page is read.
_PAGE_SIZE = 500

#: Most pages of one list. A longer list is an error, never a cut answer.
_MAX_PAGES = 100

#: Marks every object that belongs to a cluster.
_CLUSTER_NAME_LABEL = "cluster.x-k8s.io/cluster-name"

#: What Kubernetes allows in a namespace name and in an object name.
_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
_OBJECT_NAME = re.compile(r"[a-z0-9]([-.a-z0-9]*[a-z0-9])?")

_CAPI_GROUP = "cluster.x-k8s.io"
_CAPI_VERSIONS = ("v1beta2", "v1beta1")
_TANZU_GROUP = "run.tanzu.vmware.com"


@dataclass(frozen=True)
class VksKind:
    """One vendor kind, with the versions this code can read, newest first."""

    kind: str
    group: str
    versions: tuple[str, ...]
    plural: str


CLUSTER = VksKind("Cluster", _CAPI_GROUP, _CAPI_VERSIONS, "clusters")
MACHINE = VksKind("Machine", _CAPI_GROUP, _CAPI_VERSIONS, "machines")
MACHINE_DEPLOYMENT = VksKind("MachineDeployment", _CAPI_GROUP, _CAPI_VERSIONS, "machinedeployments")
CLUSTER_CLASS = VksKind("ClusterClass", _CAPI_GROUP, _CAPI_VERSIONS, "clusterclasses")
TANZU_CLUSTER = VksKind(
    "TanzuKubernetesCluster", _TANZU_GROUP, ("v1alpha3",), "tanzukubernetesclusters"
)
KUBERNETES_RELEASE = VksKind(
    "KubernetesRelease", "kubernetes.vmware.com", ("v1alpha1",), "kubernetesreleases"
)
TANZU_RELEASE = VksKind(
    "TanzuKubernetesRelease", _TANZU_GROUP, ("v1alpha3",), "tanzukubernetesreleases"
)

#: Every vendor kind the VKS reads use. A test pins this list.
VKS_KINDS: tuple[VksKind, ...] = (
    CLUSTER,
    MACHINE,
    MACHINE_DEPLOYMENT,
    CLUSTER_CLASS,
    TANZU_CLUSTER,
    KUBERNETES_RELEASE,
    TANZU_RELEASE,
)


_VKS_NEEDS = (
    "The VKS operations need a vSphere Supervisor target with VKS, or a TKG management "
    "cluster; a VKS cluster itself does not hold these objects."
)


class VksNotServedError(RuntimeError):
    """The target does not serve the kind an operation needs."""


class VksAnswerError(RuntimeError):
    """The API server sent an answer that is not a complete list or object."""


class VksNameError(ValueError):
    """A name is not a Kubernetes name, so it could reach another endpoint or object."""


def _check_namespace(value: str) -> None:
    if len(value) > 63 or not _NAMESPACE.fullmatch(value):
        raise VksNameError(
            "The namespace is not a valid Kubernetes namespace name, so MEHO sent no request."
        )


def _check_object_name(value: str) -> None:
    if len(value) > 253 or ".." in value or not _OBJECT_NAME.fullmatch(value):
        raise VksNameError(
            "The cluster name is not a valid Kubernetes name, so MEHO sent no request."
        )


def _is_object(value: Any) -> bool:
    """Whether *value* is a Kubernetes object: it says at least its own name."""
    metadata = value.get("metadata") if isinstance(value, dict) else None
    return isinstance(metadata, dict) and isinstance(metadata.get("name"), str)


def _next_page(page: dict[str, Any], kind: VksKind) -> str | None:
    """The token of the next page, or ``None`` after the last one."""
    metadata = page.get("metadata")
    token = metadata.get("continue") if isinstance(metadata, dict) else None
    if not isinstance(metadata, dict | None) or not isinstance(token, str | None):
        raise VksAnswerError(
            f"The API server did not say in a valid way if there are more {kind.kind} objects."
        )
    return token or None


class VksApi:
    """Reads VKS kinds over one API client. Made new for each call."""

    def __init__(self, api_client: client.ApiClient) -> None:
        self._custom = client.CustomObjectsApi(api_client)
        self._apis = client.ApisApi(api_client)
        self._groups: dict[str, set[str]] | None = None
        self._plurals: dict[tuple[str, str], set[str]] = {}

    async def served_version(self, kind: VksKind) -> str | None:
        """The newest version of *kind* that is served, or ``None`` when it is not served."""
        if self._groups is None:
            self._groups = await self._read_groups()
        for version in kind.versions:
            if version not in self._groups.get(kind.group, set()):
                continue
            key = (kind.group, version)
            if key not in self._plurals:
                self._plurals[key] = await self._read_plurals(kind.group, version)
            if kind.plural in self._plurals[key]:
                return version
        return None

    async def _read_groups(self) -> dict[str, set[str]]:
        try:
            answer = await self._apis.get_api_versions()
            return {
                group.name: {version.version for version in group.versions}
                for group in answer.groups
            }
        except (AttributeError, TypeError, ValueError) as exc:
            # The client raises ValueError for a required field that is missing.
            raise VksAnswerError("The API server sent no valid list of its API groups.") from exc

    async def _read_plurals(self, group: str, version: str) -> set[str]:
        try:
            answer = await self._custom.get_api_resources(group, version)
            return {resource.name for resource in answer.resources}
        except (AttributeError, TypeError, ValueError) as exc:
            raise VksAnswerError(
                f"The API server sent no valid list of the kinds in {group}/{version}."
            ) from exc

    async def require(self, *kinds: VksKind, needs: str = _VKS_NEEDS) -> None:
        """Raise :class:`VksNotServedError` unless at least one of *kinds* is served.

        *needs* says in the error which target the operation needs.
        """
        for kind in kinds:
            if await self.served_version(kind) is not None:
                return
        wanted = " or ".join(
            f"{kind.kind} ({kind.group}/{' or '.join(kind.versions)})" for kind in kinds
        )
        raise VksNotServedError(f"This target does not serve {wanted}. {needs}")

    async def list_all(
        self, kind: VksKind, *, namespace: str | None = None, cluster_name: str | None = None
    ) -> list[dict[str, Any]]:
        """Every object of *kind*, over all pages. Empty when the kind is not served.

        *cluster_name* keeps only the objects that belong to that cluster. Call
        :meth:`require` first for a kind the operation cannot do without.
        """
        kwargs: dict[str, Any] = {"limit": _PAGE_SIZE}
        if namespace is not None:
            _check_namespace(namespace)
        if cluster_name is not None:
            _check_object_name(cluster_name)
            kwargs["label_selector"] = f"{_CLUSTER_NAME_LABEL}={cluster_name}"
        version = await self.served_version(kind)
        if version is None:
            return []
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            if namespace is None:
                page = await self._custom.list_cluster_custom_object(
                    group=kind.group, version=version, plural=kind.plural, **kwargs
                )
            else:
                page = await self._custom.list_namespaced_custom_object(
                    group=kind.group,
                    version=version,
                    namespace=namespace,
                    plural=kind.plural,
                    **kwargs,
                )
            page_items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(page_items, list) or not all(map(_is_object, page_items)):
                raise VksAnswerError(f"The API server sent no valid list of {kind.kind} objects.")
            # A list item may leave out its own apiVersion, and the row code needs it.
            api_version = f"{kind.group}/{version}"
            items.extend({**item, "apiVersion": api_version} for item in page_items)
            token = _next_page(page, kind)
            if token is None:
                return items
            if token in seen:
                raise VksAnswerError(
                    f"The API server sent the same page of {kind.kind} objects twice."
                )
            seen.add(token)
            kwargs["_continue"] = token
        raise VksAnswerError(
            f"There are more {kind.kind} objects than MEHO reads ({_MAX_PAGES} pages), so the "
            "list would not be complete. Name one namespace to read fewer."
        )

    async def get(self, kind: VksKind, *, namespace: str, name: str) -> dict[str, Any] | None:
        """One object, or ``None`` when it does not exist or its kind is not served."""
        _check_namespace(namespace)
        _check_object_name(name)
        version = await self.served_version(kind)
        if version is None:
            return None
        try:
            found = await self._custom.get_namespaced_custom_object(
                group=kind.group,
                version=version,
                namespace=namespace,
                plural=kind.plural,
                name=name,
            )
        except client.ApiException as exc:
            # The kind is served (checked above), so a 404 here is about the object.
            if exc.status == 404:
                return None
            raise
        if not _is_object(found):
            raise VksAnswerError(f"The API server sent no valid {kind.kind} object.")
        return {**found, "apiVersion": f"{kind.group}/{version}"}
