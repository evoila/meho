# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of one call, as the policy gate reads it (release 0.50).

:func:`call_level` gives the level of :func:`~meho_backplane.policy.level.level_in_force`
for one call: the level the operation was registered with
(:func:`as_registered`), the stored raises of the install and the tenant,
the declared steps with their stored rows, the high-risk mark of the target
and the preview fact of the server
(:func:`~meho_backplane.operations._preview.has_blast_radius_preview`).

A step row that the step gate builds in memory declares no fact itself:
it takes the facts of the stored row of its operation, when there is one
(:func:`with_stored_facts`). The policy gate resolves that row once and
reads the level, the open-row check, the agent rules and the cover from it,
so a step gets the answer of the same call made directly.

An **open row** (:func:`is_open_row`) is a typed or multi-step operation
that leaves out one of the nine facts. As before the policy model, its
approval flag, an address parameter, and for an agent, a service login or a
hosted run its credential call and the root shell mark make it at least
``dangerous``.
A multi-step operation counts at least as ``dangerous`` when the floor of
an open row for every caller makes a call of one of its declared steps
``dangerous`` (:func:`_raised_when_called`), and when it has a declared
write step (:func:`~meho_backplane.operations.write_steps.write_steps`,
``declared_write_step``): the step gate checks a write step at
:data:`~meho_backplane.operations.write_steps.WRITE_STEP_LEVEL`, whatever
the stored row of the step says. A declared read step raises nothing. So
the approval card of the operation shows the level its steps are checked
at, and one approval of that card covers them. A write step that waits for
its own approval on every call does not count
(:func:`_waits_for_its_own_approval`).

Each declared step counts with the row the step gate checks it with
(:func:`_steps`). A step with no stored row counts with the row the gate
builds for it (:func:`~meho_backplane.operations.write_steps.step_gate_row`),
and its own declared steps count too. A step that is an operation already
on the way to it is a loop, not a step with no stored row.

A call whose input makes it a delete counts at least as ``dangerous``. A
call with a rule for the call itself waits for a person on every call, and
no agent rule, no standing grant and no run approval covers it: a call that
handles a credential by its input or by its connector's mark
(:func:`_credential_call`), a call that sets a parameter marked "wait
when set", and every call of an operation its connector marked with
:func:`~meho_backplane.op_classes.declare_per_call_approval`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import or_, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import (
    is_credential_capable,
    is_root_shell,
    needs_per_call_approval,
    params_make_credential_call,
    waits_when_set,
)
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations.attribute_rules import LEVELS, leaves_out_a_fact
from meho_backplane.operations.caller_address import has_caller_address
from meho_backplane.operations.governed_subops import governed_subops_for
from meho_backplane.operations.write_steps import (
    WRITE_STEP_LEVEL,
    declared_write_steps,
    step_gate_row,
)
from meho_backplane.policy.level import LevelInForce, Step, level_in_force
from meho_backplane.targets.high_risk import is_high_risk

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.db.models import OperationPolicyOverride

__all__ = ["as_registered", "call_level", "is_open_row", "with_stored_facts"]


class _AsRegistered:
    """A view of a row with the level and schema the operation was registered with.

    ``apply_effective_policy`` puts the effective level on the row. The level
    in force starts from the registered level and adds the stored raises
    itself, so it never counts an old classification entry.
    """

    def __init__(self, row: EndpointDescriptor) -> None:
        self._row = row

    @property
    def safety_level(self) -> str:
        return self._row.code_safety_level or self._row.safety_level

    @property
    def parameter_schema(self) -> Any:
        code = self._row.code_parameter_schema
        return self._row.parameter_schema if code is None else code

    def __getattr__(self, name: str) -> Any:
        return getattr(self._row, name)


#: What a step row built in memory takes from the stored row of its operation.
#: ``handler_ref`` says whose code the operation is: the level code reads it
#: for a declared step with no stored row.
_STORED_FACTS = frozenset(
    {
        "source_kind",
        "handler_ref",
        "op_class",
        "effect",
        "credential",
        "changes_rights",
        "caller_address",
        "cannot_be_undone",
        "runs_caller_code",
        "turns_off_safeguard",
        "interrupts_service",
        "deletes",
    }
)


class _WithStoredFacts:
    """A step row built in memory, with the facts of the stored row of its operation.

    The step gate builds a row from the level a multi-step operation names
    for the step. That row declares no fact. The facts are the ones the
    operation itself declares, so they come from its stored row; the level
    and everything else stay the step's own.
    """

    def __init__(self, row: EndpointDescriptor, stored: EndpointDescriptor) -> None:
        self._row = row
        self._stored = stored

    def __getattr__(self, name: str) -> Any:
        if name in _STORED_FACTS:
            return getattr(self._stored, name)
        return getattr(self._row, name)


async def _stored_row(
    session: AsyncSession, tenant_id: Any, row: EndpointDescriptor
) -> EndpointDescriptor | None:
    """The stored row of the operation of *row*; a tenant's own row wins over the built-in one."""
    found = (
        await session.execute(
            select(EndpointDescriptor)
            .where(
                EndpointDescriptor.product == row.product,
                EndpointDescriptor.version == row.version,
                EndpointDescriptor.impl_id == row.impl_id,
                EndpointDescriptor.op_id == row.op_id,
                or_(
                    EndpointDescriptor.tenant_id.is_(None),
                    EndpointDescriptor.tenant_id == tenant_id,
                ),
            )
            .order_by(EndpointDescriptor.tenant_id.is_(None))
        )
    ).scalars()
    return found.first()


def as_registered(row: EndpointDescriptor) -> EndpointDescriptor:
    """*row* with the level and schema it was registered with (:class:`_AsRegistered`)."""
    if isinstance(row, _AsRegistered):
        return cast("EndpointDescriptor", row)
    return cast("EndpointDescriptor", _AsRegistered(row))


async def with_stored_facts(
    tenant_id: Any, descriptor: EndpointDescriptor, *, session: AsyncSession | None = None
) -> EndpointDescriptor:
    """*descriptor*, or for a step row built in memory, that row with its stored facts.

    A step row that the step gate builds declares no fact. When the tenant
    has a stored row for the step's operation, the answer reads the nine
    facts from it (:class:`_WithStoredFacts`). Every other row comes back
    as it is.
    """
    if isinstance(descriptor, (_AsRegistered, _WithStoredFacts)):
        return cast("EndpointDescriptor", descriptor)
    if descriptor.id is not None or not leaves_out_a_fact(descriptor):
        return descriptor
    if session is None:
        async with get_sessionmaker()() as own:
            stored = await _stored_row(own, tenant_id, descriptor)
    else:
        stored = await _stored_row(session, tenant_id, descriptor)
    if stored is None:
        return descriptor
    return cast("EndpointDescriptor", _WithStoredFacts(descriptor, stored))


def is_open_row(row: EndpointDescriptor) -> bool:
    """True for a typed or multi-step operation that leaves out one of the nine facts."""
    return leaves_out_a_fact(row)


def _open_row_floor(row: EndpointDescriptor, *, machine: bool) -> bool:
    """True when an open row counts at least as ``dangerous``, as before the policy model.

    The approval flag (the code's mark with the raises of
    ``op_policy._with_floors``) and an address parameter count for every
    caller. A credential call and the root shell mark count for an agent, a
    service login and a hosted agent run (*machine*), as before.
    """
    from meho_backplane.operations.service_grants import descriptor_credential_waits

    schema = row.code_parameter_schema
    if schema is None:
        schema = row.parameter_schema
    # The effective approval flag, as the gate read it before the model: the
    # code's mark with the raises for a change of rights and a credential.
    marked = bool(row.requires_approval) or bool(row.code_requires_approval)
    if marked or has_caller_address(schema):
        return True
    return machine and (descriptor_credential_waits(row) or is_root_shell(row.op_id))


def _at_least(answer: LevelInForce, level: str, reason: str) -> LevelInForce:
    if LEVELS.index(answer.level) >= LEVELS.index(level):
        return answer
    return LevelInForce(cast("Any", level), (*answer.reasons, reason), answer.always_waits)


async def _overrides(
    session: AsyncSession, tenant_id: Any, rows: Sequence[EndpointDescriptor]
) -> dict[tuple[str, str, str, str], list[OperationPolicyOverride]]:
    from meho_backplane.operations.op_policy import OpKey, load_overrides

    found = await load_overrides(session, tenant_id=tenant_id, keys=[OpKey.of(r) for r in rows])
    return {(k.product, k.version, k.impl_id, k.op_id): v for k, v in found.items()}


def _key(row: EndpointDescriptor) -> tuple[str, str, str, str]:
    return (row.product, row.version, row.impl_id, row.op_id)


async def _step_rows(
    session: AsyncSession, tenant_id: Any, op_id: str
) -> tuple[str, list[str], dict[str, EndpointDescriptor]] | None:
    """The connector and the declared step ids of *op_id*, and the stored rows of the steps."""
    surface = governed_subops_for(op_id)
    if surface is None:
        return None
    product, version, impl_id = parse_connector_id(surface.connector_id)
    rows = (
        await session.execute(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == product,
                EndpointDescriptor.version == version,
                EndpointDescriptor.impl_id == impl_id,
                EndpointDescriptor.op_id.in_(surface.sub_op_ids),
                or_(
                    EndpointDescriptor.tenant_id.is_(None),
                    EndpointDescriptor.tenant_id == tenant_id,
                ),
            )
        )
    ).scalars()
    by_op: dict[str, EndpointDescriptor] = {}
    for row in rows:
        # A tenant's own row wins over the built-in one.
        if row.op_id not in by_op or row.tenant_id is not None:
            by_op[row.op_id] = row
    return surface.connector_id, list(surface.sub_op_ids), by_op


async def _steps(
    session: AsyncSession,
    tenant_id: Any,
    op_id: str,
    high_risk: bool,
    seen: frozenset[str],
    raised: list[str],
) -> list[tuple[str, Step | None]] | None:
    """One step for each declared step of *op_id*, on the parent's target.

    *seen* holds the operations on the way to *op_id*. A step that is one
    of them is a loop (:attr:`~meho_backplane.policy.level.Step.loops`),
    also when it has a stored row. A step with no stored row gets the row
    the step gate checks it with, and its own declared steps are read too.
    When every call of such a step waits for its own approval, the step
    itself does not count for a package operation, and its declared steps
    count as steps of *op_id*.

    The id of each step that a call raises to at least ``dangerous``
    (:func:`_raised_when_called`) is added to *raised*.
    """
    found = await _step_rows(session, tenant_id, op_id)
    if found is None:
        return None
    connector_id, step_ids, by_op = found
    rows = {
        step_id: by_op.get(step_id) or step_gate_row(connector_id, step_id) for step_id in step_ids
    }
    overrides = await _overrides(session, tenant_id, list(rows.values()))
    steps: list[tuple[str, Step | None]] = []
    for step_id in step_ids:
        row = rows[step_id]
        preview = has_blast_radius_preview(step_id)
        if step_id in seen:
            steps.append((step_id, Step(row, high_risk=high_risk, has_preview=preview, loops=True)))
            continue
        stored = step_id in by_op
        if stored and _raised_when_called(row):
            raised.append(step_id)
        own_approval = not stored and _waits_for_its_own_approval(step_id, connector_id)
        inner = await _steps(session, tenant_id, step_id, high_risk, seen | {step_id}, raised)
        steps.append(
            (
                step_id,
                Step(
                    row,
                    high_risk=high_risk,
                    overrides=overrides.get(_key(row), ()),
                    steps=None if own_approval else inner,
                    has_preview=preview,
                    stored=stored,
                    own_approval=own_approval,
                ),
            )
        )
        if own_approval:
            steps.extend(inner or ())
    return steps


async def call_level(
    tenant_id: Any,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any] | None = None,
    *,
    machine: bool = True,
    session: AsyncSession | None = None,
) -> LevelInForce:
    """The level in force of one call in *tenant_id* (see the module text, step 2).

    *machine* is true for an agent, a service login and a hosted agent run.
    Grant create asks it with the target the grant names, and no params.
    *session* is a database session to read with; without one the function
    opens its own.
    """
    if session is None:
        async with get_sessionmaker()() as own:
            return await call_level(
                tenant_id, descriptor, target, params, machine=machine, session=own
            )
    descriptor = await with_stored_facts(tenant_id, descriptor, session=session)
    row = as_registered(descriptor)
    high_risk = is_high_risk(target) if target is not None else False
    overrides = (await _overrides(session, tenant_id, [descriptor])).get(_key(descriptor), [])
    raised: list[str] = []
    steps = await _steps(
        session,
        tenant_id,
        descriptor.op_id,
        high_risk,
        frozenset({descriptor.op_id}),
        raised,
    )
    answer = level_in_force(
        row,
        high_risk=high_risk,
        overrides=overrides,
        steps=steps,
        has_preview=has_blast_radius_preview(descriptor.op_id),
    )
    if is_open_row(row) and _open_row_floor(descriptor, machine=machine):
        answer = _at_least(answer, "dangerous", "open_row_floor")
    # A declared step counts at the level a call of it has.
    if raised:
        answer = _at_least(answer, "dangerous", "step_raised_when_called")
    # A write step is checked at one level, so the operation counts at least at that level.
    if _has_write_step_a_card_covers(descriptor.op_id):
        answer = _at_least(answer, WRITE_STEP_LEVEL, "declared_write_step")
    if getattr(descriptor, "delete_call_reason", None) is not None:
        answer = _at_least(answer, "dangerous", "delete_call")
    if _credential_call(descriptor, params):
        level = answer.level if answer.level == "destructive" else "dangerous"
        answer = LevelInForce(level, (*answer.reasons, "credential_call"), True)
    if params and waits_when_set(descriptor.op_id, params):
        answer = LevelInForce(answer.level, (*answer.reasons, "wait_when_set"), True)
    if needs_per_call_approval(descriptor.op_id, descriptor.product, descriptor.impl_id):
        answer = LevelInForce(answer.level, (*answer.reasons, "per_call_approval"), True)
    return answer


def _waits_for_its_own_approval(op_id: str, connector_id: str) -> bool:
    """True when every call of the step *op_id* of *connector_id* waits for its own approval.

    That is a credential call
    (:func:`~meho_backplane.operations.service_grants.credential_call_waits`)
    and a step its connector marked "a person approves each call". The mark
    is read for the step's own connector, as the step gate reads it: a mark
    of another connector does not count.
    """
    from meho_backplane.operations.service_grants import credential_call_waits

    product, _version, impl_id = parse_connector_id(connector_id)
    return credential_call_waits(op_id) or needs_per_call_approval(op_id, product, impl_id)


def _has_write_step_a_card_covers(op_id: str) -> bool:
    """True when *op_id* declares a write step that one approval of its card can cover.

    A write step that waits for its own approval on every call does not
    count (:func:`_waits_for_its_own_approval`). No card covers such a step
    at any level, so counting it would make the run wait twice: for the
    card, and for the step.
    """
    return any(
        not _waits_for_its_own_approval(step.op_id, step.connector_id)
        for step in declared_write_steps(op_id)
    )


def _raised_when_called(row: EndpointDescriptor) -> bool:
    """True when a call of the declared step *row* counts at least as ``dangerous``.

    The floor of an open row for every caller, as for the call itself
    (:func:`call_level`): the approval flag and an address parameter. The
    floor for an agent or a service login (a credential call, the root
    shell mark) is left out: such a step waits for its own approval on
    every call, so no card covers it at any level.
    """
    return is_open_row(row) and _open_row_floor(row, machine=False)


def _credential_call(descriptor: EndpointDescriptor, params: dict[str, Any] | None) -> bool:
    """True when this one call handles a credential by a rule for the call itself.

    That is an operation a connector marked as credential capable, a call
    whose input a credential check flags (for example a read inside a guest
    machine through a generic call), and a row that
    :func:`~meho_backplane.operations.wait_when_set.raise_descriptor_for_params`
    marked. Such a call waits for a person on every call: no agent rule, no
    standing grant and no run approval covers it.
    """
    if getattr(descriptor, "credential_call", False) or is_credential_capable(descriptor.op_id):
        return True
    return bool(params) and params_make_credential_call(descriptor.op_id, params or {})
