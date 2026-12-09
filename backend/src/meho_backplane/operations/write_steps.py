# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The write steps of a multi-step operation, and the row a step is checked with.

A multi-step operation declares the steps it may run
(:mod:`~meho_backplane.operations.governed_subops`). A **write step**
(:func:`is_write_step`) is a declared step that is not a declared read
(:func:`~meho_backplane.operations.declared_effects.is_declared_read`), or
that writes or makes a credential. Every shipped write step is checked at
:data:`WRITE_STEP_LEVEL`.

The list of an operation is the one for the connector of the call
(:func:`~meho_backplane.operations.governed_subops.governed_subops_for`),
and each step is checked on the connector of the list that names it.

One list and one row, read by:

* the check of one step
  (:func:`~meho_backplane.operations.step_level.step_check`), which the step
  gate and the level in force of an operation both call;
* the step check of the preview and the check before an agent's call
  (:mod:`~meho_backplane.operations._preview_steps`).
"""

from __future__ import annotations

from typing import Any, Final, NamedTuple

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.declared_effects import is_declared_read
from meho_backplane.operations.governed_subops import governed_subops_for

__all__ = [
    "WRITE_STEP_LEVEL",
    "WriteStep",
    "declared_write_steps",
    "is_write_step",
    "step_gate_row",
    "write_steps",
]

#: The level every shipped write step is checked at.
WRITE_STEP_LEVEL: Final = "dangerous"


class WriteStep(NamedTuple):
    """A declared write step, and the connector of the list that names it."""

    connector_id: str
    op_id: str


def step_gate_row(
    connector_id: str,
    op_id: str,
    safety_level: str = WRITE_STEP_LEVEL,
    requires_approval: bool = False,
    parameter_schema: dict[str, Any] | None = None,
) -> EndpointDescriptor:
    """The row one step of *connector_id* is checked with, before policy and stored facts.

    It is built in memory and never stored. It names the step's connector,
    and it declares no fact. *safety_level* and *requires_approval* are
    what the handler of the multi-step operation declares for the step; the
    defaults are the values of every shipped write step.
    """
    product, version, impl_id = parse_connector_id(connector_id)
    return EndpointDescriptor(
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
        source_kind="composite",
        safety_level=safety_level,
        requires_approval=requires_approval,
        parameter_schema={} if parameter_schema is None else parameter_schema,
    )


def is_write_step(connector_id: str, op_id: str) -> bool:
    """True when the declared step *op_id* of *connector_id* is a write step.

    A step whose own registered row is a declared read
    (:func:`~meho_backplane.operations.declared_effects.is_declared_read`)
    is no write step; its id does not decide. A step with no row or no
    declared effect is one, and so is a declared read that writes or makes
    a credential
    (:func:`~meho_backplane.operations.op_policy.writes_a_credential`).
    """
    # Imported late: the policy code imports the modules that import this one.
    from meho_backplane.operations.op_policy import writes_a_credential

    return not is_declared_read(connector_id, op_id) or writes_a_credential(op_id)


def declared_write_steps(op_id: str, connector_id: str) -> list[WriteStep]:
    """Every listed write step of *op_id*, at every level, each once.

    *connector_id* is the connector of the call: the list of *op_id* is the
    one for that connector. A step can itself be a multi-step operation
    with its own list (for example a host evacuation runs a VM migration,
    which runs a relocate step). Its steps are listed too, with the list
    for the connector that names the step. Each step is visited once per
    connector and op id, so a list that loops back cannot run forever, and
    two connectors that publish the same step id each count. Only a write
    step (:func:`is_write_step`) is on the answer.
    """
    steps: list[WriteStep] = []
    seen: set[WriteStep] = {WriteStep(connector_id, op_id)}
    pending: list[WriteStep] = [WriteStep(connector_id, op_id)]
    while pending:
        parent = pending.pop(0)
        surface = governed_subops_for(parent.op_id, parent.connector_id)
        if surface is None:
            continue
        for step_op_id in surface.sub_op_ids:
            step = WriteStep(surface.connector_id, step_op_id)
            if step in seen:
                continue
            seen.add(step)
            # A step with its own list: check its steps too.
            pending.append(step)
            if is_write_step(step.connector_id, step.op_id):
                steps.append(step)
    return steps


def write_steps(op_id: str, connector_id: str) -> list[str]:
    """The op ids of :func:`declared_write_steps`, in the same order."""
    return [step.op_id for step in declared_write_steps(op_id, connector_id)]
