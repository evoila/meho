# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Turn Private AI Services on in a namespace, or change its settings.

``k8s.pais.configure`` (``dangerous``) creates the ``PAISConfiguration`` of a
namespace, or changes the named fields of it. :mod:`_pais_changes` keeps an
approval tied to one state of the object. The call only starts the work;
``k8s.pais.status`` shows how far the vendor is.

* The vendor accepts one name only, ``default``. So the name is no parameter.
* Passwords, certificates and keys stay in Kubernetes Secrets. The call gives
  the name of a Secret, never its content.
* Sign-in goes to ``auth.oidc``, the one place that every release has. Newer
  releases also have a list, ``auth.providers``. When an object uses that
  list, MEHO refuses to change its sign-in.
* The storage class has a new place (``defaultStorageClassName``) and two
  older ones. Release 9.0 knows the older ones only.

https://developer.broadcom.com/xapis/vmware-private-ai-service-kubernetes-api/latest/api-docs.html
https://techdocs.broadcom.com/us/en/vmware-cis/private-ai/foundation-with-nvidia/9-0/private-ai-foundation-9-x/deploying-private-ai-foundation-with-nvidia/installing-and-configuring-private-ai-services/configure-private-ai-services-for-a-namespace-in-an-organization.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors.kubernetes._pais_changes import (
    PaisChangeError,
    PaisObject,
    PaisSet,
    SpecField,
    register_set,
    run_set,
    set_answer_schema,
    text_schema,
)
from meho_backplane.connectors.kubernetes._vks_api import VksAnswerError
from meho_backplane.connectors.kubernetes.ops import KubernetesOp
from meho_backplane.connectors.kubernetes.ops_pais import PAIS_CONFIGURATION

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = ["OPS", "k8s_pais_configure"]

OP_ID: Final[str] = "k8s.pais.configure"
_STATUS_OP_ID: Final[str] = "k8s.pais.status"

#: The vendor: 'Setting "name" to "default" is mandatory'.
_FIXED: Final[dict[str, str]] = {"name": "default"}

_CONFIGURATION: Final = PaisObject(
    PAIS_CONFIGURATION, "Private AI Services configuration", _STATUS_OP_ID
)

_SECRET_PREFIX: Final[str] = "Secret/"


def _reference(*path: str) -> SpecField:
    """A field that names another object of the namespace: ``{"name": ...}``."""

    def _name(value: Any) -> str | None:
        name = value.get("name") if isinstance(value, dict) else None
        return name if isinstance(name, str) else None

    return SpecField(path, write=lambda name: {"name": name}, read=_name)


def _write_authorities(names: list[str]) -> list[dict[str, str]]:
    return [
        {"kind": "Secret", "name": name.removeprefix(_SECRET_PREFIX)}
        if name.startswith(_SECRET_PREFIX)
        # The vendor's default kind is ConfigMap, and older releases know no other.
        else {"name": name}
        for name in names
    ]


def _read_authorities(value: Any) -> list[str]:
    names = []
    for item in value if isinstance(value, list) else [None]:
        ref = item if isinstance(item, dict) else {}
        name, kind = ref.get("name"), ref.get("kind")
        if not (isinstance(name, str) and name) or kind not in (None, "ConfigMap", "Secret"):
            # The call replaces the list, so the approver must see all of it.
            raise VksAnswerError("The API server sent a list of authorities MEHO cannot read.")
        names.append(f"{_SECRET_PREFIX}{name}" if kind == "Secret" else name)
    return names


def _read_texts(value: Any) -> list[str]:
    """The groups or the scopes. The call replaces the list, as with the authorities."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise VksAnswerError("The API server sent a list of groups or scopes MEHO cannot read.")
    return value


def _read_address(value: Any) -> str:
    """The issuer or the database host. The answer and the stored approval show it."""
    if not isinstance(value, str):
        raise VksAnswerError("The API server sent an address MEHO cannot read.")
    if any(char in value for char in "@?#"):
        return "(not shown: it holds a login or a query)"
    return value


_FIELDS: Final[dict[str, SpecField]] = {
    "storage_class": SpecField(("defaultStorageClassName",)),
    "worker_storage_class": SpecField(("worker", "storageClassName")),
    "control_plane_storage_class": SpecField(("vksControlPlane", "storageClassName")),
    "control_plane_vm_class": SpecField(("vksControlPlane", "virtualMachineClassName")),
    "trusted_authorities": SpecField(
        ("clientTls", "caBundleRefs"), write=_write_authorities, read=_read_authorities
    ),
    "database_host": SpecField(("database", "host"), read=_read_address),
    "database_port": SpecField(("database", "port")),
    "database_name": SpecField(("database", "dbname")),
    "database_user": SpecField(("database", "username")),
    "database_login": SpecField(("database", "passwordRef", "name")),
    "database_login_entry": SpecField(("database", "passwordRef", "fieldPath")),
    "database_tls_check": SpecField(("database", "sslMode")),
    "sign_in_issuer_url": SpecField(("auth", "oidc", "issuerUrl"), read=_read_address),
    "sign_in_client_id": SpecField(("auth", "oidc", "clientId")),
    "sign_in_scopes": SpecField(("auth", "oidc", "scope"), read=_read_texts),
    "sign_in_allowed_groups": SpecField(("auth", "oidc", "authorizedGroups"), read=_read_texts),
    "service_type": SpecField(("ingress", "serviceType")),
    "service_certificate": _reference("ingress", "tlsSecretRef"),
    "gpu_license_config": _reference("nvidiaConfig", "licenseConfigRef"),
    "gpu_registry_login": _reference("nvidiaConfig", "imagePullSecretRef"),
    "disable_agent_builder": SpecField(("runtimeConfig", "disableAgentBuilder")),
    "disable_indexing": SpecField(("runtimeConfig", "disableIndexing")),
}

_SIGN_IN: Final[tuple[str, ...]] = (
    "sign_in_issuer_url",
    "sign_in_client_id",
    "sign_in_allowed_groups",
)
_DATABASE: Final[tuple[str, ...]] = (
    "database_host",
    "database_name",
    "database_user",
    "database_login",
    "database_login_entry",
)
_OLDER_STORAGE: Final[tuple[str, ...]] = ("worker_storage_class", "control_plane_storage_class")


def _missing(given: dict[str, Any]) -> list[str]:
    """What a new configuration still needs."""
    needed = [*_SIGN_IN, "control_plane_vm_class"]
    if not all(param in given for param in _OLDER_STORAGE):
        needed.append("storage_class")
    # The vendor needs the database unless both parts that use it are off.
    if not (given.get("disable_agent_builder") and given.get("disable_indexing")):
        needed.extend(_DATABASE)
    return [param for param in needed if param not in given]


def _refuse(spec: dict[str, Any], wanted: dict[str, Any]) -> None:
    auth = spec.get("auth")
    if (
        any(param.startswith("sign_in_") for param in wanted)
        and isinstance(auth, dict)
        and auth.get("providers")
    ):
        raise PaisChangeError(
            "This configuration keeps its sign-in in the list auth.providers. MEHO changes "
            "auth.oidc only, so nothing was changed. Leave the sign_in_ parameters out, or "
            "change the list in the vendor's console."
        )


def _effect(plan: dict[str, Any]) -> str:
    if plan["action"] == "none":
        return "Private AI Services already has these values. The call changes nothing."
    texts = [
        "Private AI Services starts its servers, a virtual machine that manages the model "
        "servers, and a service address in this namespace."
        if plan["action"] == "create"
        else "Private AI Services can stop answering while it applies the change. Every other "
        "setting stays as it is."
    ]
    new = {param: value for param, (_, value) in plan["changes"].items()}
    if any(param.startswith("sign_in_") for param in new):
        texts.append("This decides who can use the AI models and their data.")
    if new.get("sign_in_allowed_groups") == []:
        texts.append("With no allowed group, everybody who can sign in at the issuer gets in.")
    if plan["action"] == "change" and "trusted_authorities" in new:
        texts.append("The list of authorities is replaced. Models with one replica can stop.")
    if new.get("disable_agent_builder") or new.get("disable_indexing"):
        texts.append("A part that is turned off stops. Its data stays in the database.")
    return " ".join(texts)


_SET: Final = PaisSet(
    op_id=OP_ID,
    what=_CONFIGURATION,
    fields=_FIELDS,
    missing=_missing,
    effect=_effect,
    refuse=_refuse,
)
register_set(_SET, fixed=_FIXED)


async def k8s_pais_configure(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.pais.configure``."""
    return await run_set(_SET, connector, target, operator, {**params, **_FIXED})


_KUBERNETES_NAME: Final[str] = r"[a-z0-9]([-.a-z0-9]*[a-z0-9])?"


def _name(description: str, *, null: bool = False) -> dict[str, Any]:
    """The name of an object in the namespace. A name, so a pasted secret rarely fits."""
    return {**text_schema(description, null=null), "pattern": rf"^{_KUBERNETES_NAME}\Z"}


def _texts(description: str, item: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "array",
        "items": item,
        "uniqueItems": True,
        "maxItems": 100,
        "description": description,
    }


_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "namespace": text_schema("vSphere namespace to turn it on in, or to change.", longest=63),
        "storage_class": _name("Storage class of every part. Not known to release 9.0."),
        "worker_storage_class": _name(
            "Older field: storage class of the indexing workers. Release 9.0 needs it."
        ),
        "control_plane_storage_class": _name(
            "Storage class of the machine that manages the model servers. Release 9.0 needs it."
        ),
        "control_plane_vm_class": _name(
            "VM class of the machine that manages the model servers. It needs no GPU."
        ),
        "trusted_authorities": _texts(
            "ConfigMaps in this namespace with CA certificates (entry ca.crt) to trust, or "
            "'Secret/<name>' for a Secret. Replaces the whole list.",
            {
                "type": "string",
                "maxLength": 260,
                "pattern": rf"^({_SECRET_PREFIX})?{_KUBERNETES_NAME}\Z",
                "description": "Name of a ConfigMap, or 'Secret/<name>'.",
            },
        ),
        "database_host": {
            **text_schema("Host name of the PostgreSQL server, without port."),
            "pattern": r"^[A-Za-z0-9]([-.A-Za-z0-9]*[A-Za-z0-9])?\Z",
            "x-meho-caller-address": True,
        },
        "database_port": {
            "type": "integer",
            "minimum": 1,
            "maximum": 65535,
            "description": "Port of the PostgreSQL server. A new configuration gets 5432.",
        },
        "database_name": text_schema("Name of the database on the server."),
        "database_user": text_schema("Database user."),
        "database_login": _name(
            "Name of the Kubernetes Secret in this namespace with the password of the database "
            "user and the CA certificate (entry ca.crt). Only the name, never a password."
        ),
        "database_login_entry": {
            **text_schema("Entry of that Secret that holds the password."),
            "pattern": r"^[-._A-Za-z0-9]+\Z",
        },
        "database_tls_check": {
            "type": "string",
            "enum": ["VerifyFull", "VerifyCA"],
            "description": "VerifyFull checks the certificate and the host name, VerifyCA only "
            "the certificate.",
        },
        "sign_in_issuer_url": {
            **text_schema("https address of the OpenID Connect issuer.", longest=1024),
            # No login, no query: the address is stored and shown.
            "pattern": r"^https://[^\s/@?#]+(/[^\s@?#]*)?\Z",
            "x-meho-caller-address": True,
        },
        "sign_in_client_id": text_schema("Client ID at the issuer. The client must use PKCE."),
        "sign_in_scopes": _texts(
            "Scopes to ask for, for example openid, groups, offline_access. Replaces the list.",
            text_schema("One scope."),
        ),
        "sign_in_allowed_groups": _texts(
            "Groups that get in. An empty list lets in everybody who can sign in at the issuer. "
            "Replaces the list.",
            {
                "type": "string",
                "maxLength": 253,
                "pattern": r"^\S([^\r\n]*\S)?\Z",
                "description": "One group, as the token names it.",
            },
        ),
        "service_type": {
            "type": "string",
            "enum": ["LoadBalancer", "ClusterIP"],
            "description": "LoadBalancer (the default) gives an address that clients outside the "
            "Supervisor reach. ClusterIP does not.",
        },
        "service_certificate": _name(
            "Name of a kubernetes.io/tls Secret in this namespace for the service address. "
            "null: the vendor makes a certificate.",
            null=True,
        ),
        "gpu_license_config": _name(
            "Name of the ConfigMap in this namespace with the NVIDIA license configuration. "
            "null: none.",
            null=True,
        ),
        "gpu_registry_login": _name(
            "Name of the Kubernetes Secret in this namespace with the login for the NVIDIA "
            "registry. Only the name, never a password. null: none.",
            null=True,
        ),
        "disable_agent_builder": {
            "type": "boolean",
            "description": "true turns the Agent Builder off.",
        },
        "disable_indexing": {
            "type": "boolean",
            "description": "true turns Data Indexing and Retrieval off.",
        },
    },
    "required": ["namespace"],
    "anyOf": [{"required": [param]} for param in _FIELDS],
    "additionalProperties": False,
    "examples": [
        {
            "namespace": "<namespace>",
            "storage_class": "<storage-class>",
            "control_plane_vm_class": "<vm-class>",
            "trusted_authorities": ["<config-map>"],
            "database_host": "<database-host>",
            "database_name": "<database>",
            "database_user": "<database-user>",
            "database_login": "<name-of-the-secret>",
            "database_login_entry": "<entry-of-the-secret>",
            "sign_in_issuer_url": "https://<issuer-host>/<path>",
            "sign_in_client_id": "<client-id>",
            "sign_in_allowed_groups": ["<group>"],
        }
    ],
}

#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = (
    KubernetesOp(
        op_id=OP_ID,
        handler_attr="k8s_pais_configure",
        summary="Turn Private AI Services on in a namespace, or change its settings.",
        description=(
            "Creates the PAISConfiguration of a vSphere namespace, or changes the given fields "
            "of it: storage, database, sign-in, certificates, service, GPU license. Fields left "
            "out stay. Returns when the Supervisor took the change, not when it works. Waits "
            "for approval."
        ),
        parameter_schema=_SCHEMA,
        response_schema=set_answer_schema(
            _CONFIGURATION,
            done="What the call did to the object. Private AI Services is not ready yet.",
        ),
        group_key="pais",
        tags=("write", "private-ai", "supervisor"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        # A part that is turned off goes away. A later call brings it back.
        deletes=True,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=True,
        # The call names Secrets. It neither reads nor sends their content.
        credential="none",
        # The sign-in decides who can use the models.
        changes_rights=True,
        # The Supervisor connects to the database host and to the issuer.
        caller_address=True,
        llm_instructions={
            "when_to_call": (
                "Call to turn VMware Private AI Services on in a namespace, or to change its "
                "database, sign-in, storage or parts. The target is the Supervisor."
            ),
            "preconditions": (
                "The Secrets and ConfigMaps you name are in the namespace. A new one needs "
                "the sign_in_ issuer, client id and allowed groups, control_plane_vm_class, "
                "storage_class, and the database (unless both disable_ parameters are true). "
                "Release 9.0: give worker_storage_class and control_plane_storage_class, not "
                "storage_class."
            ),
            "output_shape": (
                "{namespace, name, action, changes: [{field, from, to}], uid, generation, "
                "status_read}. action is created, changed or unchanged."
            ),
            "next_step": (
                f"Call {_STATUS_OP_ID} until state is ready or not_ready. To go back, call "
                "again with the 'from' values (null only fits a parameter that takes it). No "
                "answer, or an HTTP 5xx: the change may have been made. Read "
                f"{_STATUS_OP_ID} before you call again."
            ),
        },
    ),
)
