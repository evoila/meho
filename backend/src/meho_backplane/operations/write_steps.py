# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The write steps of a multi-step operation, and the level they are checked at.

A multi-step operation declares the steps it may run
(:mod:`~meho_backplane.operations.governed_subops`). A **write step** is a
declared step that is not a declared read
(:func:`~meho_backplane.operations.declared_effects.is_declared_read`), or
that writes or makes a credential. The step gate checks a write step at
:data:`WRITE_STEP_LEVEL`.

One list and one level, read by:

* the level in force of the operation
  (:func:`~meho_backplane.operations.call_level.call_level`): an operation
  with a write step counts at least as :data:`WRITE_STEP_LEVEL`, so its
  approval card shows the level its steps are checked at. A write step that
  waits for its own approval on every call does not count there;
* the step check of the preview and the check before an agent's call
  (:mod:`~meho_backplane.operations._preview_steps`).
"""

from __future__ import annotations

from typing import Final, NamedTuple

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.declared_effects import is_declared_read
from meho_backplane.operations.governed_subops import governed_subops_for

__all__ = ["WRITE_STEP_LEVEL", "WriteStep", "declared_write_steps", "step_gate_row", "write_steps"]

#: The level every shipped write step is checked at.
WRITE_STEP_LEVEL: Final = "dangerous"


class WriteStep(NamedTuple):
    """A declared write step, and the connector of the list that names it."""

    connector_id: str
    op_id: str


def step_gate_row(connector_id: str, op_id: str) -> EndpointDescriptor:
    """The row a write step of *connector_id* is checked with, before its stored facts.

    It is built in memory and never stored. It names the step's connector
    and :data:`WRITE_STEP_LEVEL`, and it declares no fact. The step check
    of the preview reads it, and so does the level in force of an operation
    for a declared step that has no stored row.
    """
    product, version, impl_id = parse_connector_id(connector_id)
    return EndpointDescriptor(
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
        source_kind="composite",
        safety_level=WRITE_STEP_LEVEL,
        requires_approval=False,
        parameter_schema={},
    )


def declared_write_steps(op_id: str) -> list[WriteStep]:
    """Every listed write step of *op_id*, at every level, each once.

    A step can itself be a multi-step operation with its own list (for
    example a host evacuation runs a VM migration, which runs a relocate
    step). Its steps are listed too. Each operation is visited once, so a
    list that loops back cannot run forever. A step whose own registered
    row is a declared read
    (:func:`~meho_backplane.operations.declared_effects.is_declared_read`)
    is left out; its id does not decide. A step with no row or no declared
    effect, and a declared read that writes or makes a credential
    (:func:`~meho_backplane.operations.op_policy.writes_a_credential`),
    stays in.
    """
    # Imported late: the policy code imports the modules that import this one.
    from meho_backplane.operations.op_policy import writes_a_credential

    steps: list[WriteStep] = []
    seen: set[str] = {op_id}
    pending: list[str] = [op_id]
    while pending:
        surface = governed_subops_for(pending.pop(0))
        if surface is None:
            continue
        for step_op_id in surface.sub_op_ids:
            if step_op_id in seen:
                continue
            seen.add(step_op_id)
            # A step with its own list: check its steps too.
            pending.append(step_op_id)
            read = is_declared_read(surface.connector_id, step_op_id)
            if not read or writes_a_credential(step_op_id):
                steps.append(WriteStep(surface.connector_id, step_op_id))
    return steps


def write_steps(op_id: str) -> list[str]:
    """The op ids of :func:`declared_write_steps`, in the same order."""
    return [step.op_id for step in declared_write_steps(op_id)]
