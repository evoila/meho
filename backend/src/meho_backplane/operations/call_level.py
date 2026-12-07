# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of one call, as the policy gate reads it (release 0.50).

:func:`call_level` gives the level of :func:`~meho_backplane.policy.level.level_in_force`
for one call: the level the operation was registered with
(:func:`as_registered`), the stored raises of the install and the tenant,
the declared steps with their stored rows, the high-risk mark of the target
and the preview fact of the server
(:func:`~meho_backplane.operations._preview.has_blast_radius_preview`).

An **open row** (:func:`is_open_row`) is a typed or multi-step operation
that leaves out one of the nine facts. As before the policy model, its
approval flag, an address parameter, and for an agent, a service login or a
hosted run its credential call and the root shell mark make it at least
``dangerous``.

A call whose input makes it a credential call or a delete counts at least
as ``dangerous``; a parameter marked "wait when set" makes every call wait.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import or_, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import is_root_shell, waits_when_set
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations.attribute_rules import LEVELS, leaves_out_a_fact
from meho_backplane.operations.caller_address import has_caller_address
from meho_backplane.operations.governed_subops import governed_subops_for
from meho_backplane.policy.level import LevelInForce, Step, level_in_force
from meho_backplane.targets.high_risk import is_high_risk

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.db.models import OperationPolicyOverride

__all__ = ["as_registered", "call_level", "is_open_row"]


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


def as_registered(row: EndpointDescriptor) -> EndpointDescriptor:
    """*row* with the level and schema it was registered with (:class:`_AsRegistered`)."""
    return cast("EndpointDescriptor", _AsRegistered(row))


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
) -> tuple[list[str], dict[str, EndpointDescriptor]] | None:
    """The declared step ids of *op_id* and the stored rows the tenant has for them."""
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
    return list(surface.sub_op_ids), by_op


async def _steps(
    session: AsyncSession,
    tenant_id: Any,
    op_id: str,
    high_risk: bool,
    seen: frozenset[str],
) -> list[tuple[str, Step | None]] | None:
    """One step for each declared step of *op_id*, on the parent's target."""
    found = await _step_rows(session, tenant_id, op_id)
    if found is None:
        return None
    step_ids, by_op = found
    overrides = await _overrides(session, tenant_id, list(by_op.values()))
    steps: list[tuple[str, Step | None]] = []
    for step_id in step_ids:
        row = by_op.get(step_id)
        if row is None or step_id in seen:
            steps.append((step_id, None))
            continue
        inner = await _steps(session, tenant_id, step_id, high_risk, seen | {step_id})
        steps.append(
            (
                step_id,
                Step(
                    row,
                    high_risk=high_risk,
                    overrides=overrides.get(_key(row), ()),
                    steps=inner,
                    has_preview=has_blast_radius_preview(step_id),
                ),
            )
        )
    return steps


async def call_level(
    tenant_id: Any,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any] | None = None,
    *,
    machine: bool = True,
) -> LevelInForce:
    """The level in force of one call in *tenant_id* (see the module text, step 2).

    *machine* is true for an agent, a service login and a hosted agent run.
    Grant create asks it with no target and no params.
    """
    row = as_registered(descriptor)
    high_risk = is_high_risk(target) if target is not None else False
    async with get_sessionmaker()() as session:
        overrides = (await _overrides(session, tenant_id, [descriptor])).get(_key(descriptor), [])
        steps = await _steps(
            session, tenant_id, descriptor.op_id, high_risk, frozenset({descriptor.op_id})
        )
    answer = level_in_force(
        row,
        high_risk=high_risk,
        overrides=overrides,
        steps=steps,
        has_preview=has_blast_radius_preview(descriptor.op_id),
    )
    if is_open_row(descriptor) and _open_row_floor(descriptor, machine=machine):
        answer = _at_least(answer, "dangerous", "open_row_floor")
    if getattr(descriptor, "credential_call", False):
        answer = _at_least(answer, "dangerous", "credential_call")
    if getattr(descriptor, "delete_call_reason", None) is not None:
        answer = _at_least(answer, "dangerous", "delete_call")
    if params and waits_when_set(descriptor.op_id, params):
        answer = LevelInForce(answer.level, (*answer.reasons, "wait_when_set"), True)
    return answer
