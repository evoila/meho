# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Create a deep learning VM with VM Service on a Supervisor.

``k8s.dlvm.create`` (``dangerous``) creates one ``VirtualMachine`` from a deep
learning VM image, with a GPU VM class. :mod:`_pais_changes` keeps an approval
tied to "there is no such VM yet". The call only starts the work;
``k8s.cr.info`` on the object shows how far the vendor is.

* It only creates. The same call again changes nothing, and a VM of that name
  with other settings is refused.
* The start script, the passwords and the NVIDIA license are OVF properties.
  They stay in a Kubernetes Secret. The call gives its name, never its content.
* The vendor's example for 9.x uses ``v1alpha3``. vSphere 8.0 Update 3 (VCF
  5.2) has ``v1alpha2`` as its newest version, with the same fields.

https://techdocs.broadcom.com/us/en/vmware-cis/private-ai/foundation-with-nvidia/9-0/private-ai-foundation-9-x/deploying-a-deep-learning-virtual-machine/deploy-a-deep-learning-virtual-machine-on-vsphere-with-tanzu.html
https://github.com/vmware-tanzu/vm-operator/blob/v1.10.0/config/crd/bases/vmoperator.vmware.com_virtualmachines.yaml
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
from meho_backplane.connectors.kubernetes._vks_api import VksKind
from meho_backplane.connectors.kubernetes.ops import KubernetesOp

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.kubernetes.connector import KubernetesConnector
    from meho_backplane.connectors.kubernetes.kubeconfig import KubernetesTargetLike

__all__ = ["OPS", "VIRTUAL_MACHINE", "k8s_dlvm_create"]

OP_ID: Final[str] = "k8s.dlvm.create"
_STATUS_OP_ID: Final[str] = "k8s.cr.info"

VIRTUAL_MACHINE: Final = VksKind(
    "VirtualMachine", "vmoperator.vmware.com", ("v1alpha3", "v1alpha2"), "virtualmachines"
)

_VM: Final = PaisObject(
    VIRTUAL_MACHINE,
    "deep learning VM",
    _STATUS_OP_ID,
    needs="A deep learning VM needs a vSphere Supervisor target of vSphere 8.0 Update 3 or newer.",
)

_FIELDS: Final[dict[str, SpecField]] = {
    "vm_class": SpecField(("className",)),
    "image": SpecField(("imageName",)),
    "storage_class": SpecField(("storageClass",)),
    "settings_from": SpecField(("bootstrap", "vAppConfig", "rawProperties")),
}


def _start(params: dict[str, Any]) -> dict[str, Any]:
    """The fixed part of the vendor's example."""
    return {
        # A VirtualMachineService finds the VM by this label.
        "labels": {"app": params["name"]},
        "spec": {"powerState": "PoweredOn", "bootstrap": {"linuxPrep": {}}},
    }


def _refuse(spec: dict[str, Any], wanted: dict[str, Any]) -> None:
    other = [param for param, value in wanted.items() if _FIELDS[param].current(spec) != value]
    if other:
        raise PaisChangeError(
            f"There is already a VM with this name, with another {', '.join(other)}. This "
            "operation only creates, so nothing was changed. Use another name."
        )


def _effect(plan: dict[str, Any]) -> str:
    if plan["action"] == "none":
        return "This VM is already there with these values. The call changes nothing."
    source = plan["changes"]["settings_from"][1]
    return (
        "VM Service creates a virtual machine of this VM class and starts it. It takes the GPU "
        "of the class for as long as it runs. At the first start it runs the script in the "
        f"Secret {source}, as root. MEHO does not read or check that Secret."
    )


_SET: Final = PaisSet(
    op_id=OP_ID,
    what=_VM,
    fields=_FIELDS,
    # The parameter schema asks for every field.
    missing=lambda given: [param for param in _FIELDS if param not in given],
    effect=_effect,
    refuse=_refuse,
    start=_start,
)
register_set(_SET)


async def k8s_dlvm_create(
    connector: KubernetesConnector,
    target: KubernetesTargetLike,
    operator: Operator,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handler for ``k8s.dlvm.create``."""
    return await run_set(_SET, connector, target, operator, params)


def _name(description: str, *, longest: int = 253, dots: str = ".") -> dict[str, Any]:
    """The name of a Kubernetes object, so a pasted secret rarely fits."""
    return {
        **text_schema(description, longest=longest),
        "pattern": rf"^[a-z0-9]([-{dots}a-z0-9]*[a-z0-9])?\Z",
    }


_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "namespace": _name("vSphere namespace for the VM.", longest=63, dots=""),
        "name": _name(
            "Name of the new VM. It is also its host name, so 63 characters at most and no dot.",
            longest=63,
            dots="",
        ),
        "vm_class": _name("VM class with a GPU. The namespace must have it."),
        "image": text_schema(
            "Deep learning VM image: the object name (vmi-...) or the name in the content library."
        ),
        "storage_class": _name("Storage class for the disks of the VM."),
        "settings_from": _name(
            "Name of the Kubernetes Secret in this namespace with the OVF properties: user-data "
            "(the start script, base64), password, vgpu-license, ngc-api-key. Only the name, "
            "never a value."
        ),
    },
    "required": ["namespace", "name", *_FIELDS],
    "additionalProperties": False,
    "examples": [
        {
            "namespace": "<namespace>",
            "name": "<vm-name>",
            "vm_class": "<gpu-vm-class>",
            "image": "<image-name>",
            "storage_class": "<storage-class>",
            "settings_from": "<name-of-the-secret>",
        }
    ],
}

_STATUS_CALL: Final[str] = (
    f"{_STATUS_OP_ID} with group vmoperator.vmware.com, version v1alpha3 (vSphere 8.0 Update 3: "
    "v1alpha2), plural virtualmachines, the namespace and the name"
)

#: Collected by :func:`~meho_backplane.connectors.kubernetes.ops.collect_ops`.
OPS: tuple[KubernetesOp, ...] = (
    KubernetesOp(
        op_id=OP_ID,
        handler_attr="k8s_dlvm_create",
        summary="Create a deep learning VM with a GPU on a vSphere Supervisor.",
        description=(
            "Creates a VirtualMachine from a deep learning VM image with VM Service and starts "
            "it. Its start script and passwords come from a Kubernetes Secret that you name. "
            "Returns when the Supervisor took the VM, not when it runs. Waits for approval."
        ),
        parameter_schema=_SCHEMA,
        response_schema=set_answer_schema(
            _VM,
            done="created: the Supervisor took the new VM, and it does not run yet. unchanged: "
            "this VM was already there.",
            actions=("created", "unchanged"),
        ),
        group_key="pais",
        tags=("write", "private-ai", "vm-service", "supervisor"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        # The caller picks the Secret, and the VM runs the script in it.
        runs_caller_code=True,
        turns_off_safeguard=False,
        interrupts_service=False,
        # The call names a Secret. It neither reads nor sends its content.
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_call": (
                "Call to create a deep learning VM of VMware Private AI Foundation with VM "
                "Service. For an AI model that clients call, use k8s.pais.model_endpoint.set. "
                "The target is the Supervisor."
            ),
            "preconditions": (
                "The namespace has the VM class, the storage class and the image, and the Secret "
                "is there. k8s.cr.list shows the plurals virtualmachineclasses and "
                "virtualmachineimages of vmoperator.vmware.com. k8s.secret.info shows the key "
                "names of the Secret."
            ),
            "output_shape": (
                "{namespace, name, action, changes: [{field, from, to}], uid, generation, "
                "status_read}. action is created or unchanged."
            ),
            "next_step": (
                f"Call {_STATUS_CALL}. In status, the condition VirtualMachineCreated and "
                "powerState PoweredOn say that it runs; a condition with status False says why "
                "not. No answer, or an HTTP 5xx: the VM may have been made. Read it before you "
                "call again. It has no address outside the Supervisor until a "
                "VirtualMachineService selects its label app=<name>."
            ),
        },
    ),
)
