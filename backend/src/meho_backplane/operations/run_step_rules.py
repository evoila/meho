# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Which step of an approved multi-step operation goes ahead under that approval.

A person approves a multi-step operation once, for the steps on the
approval card: the operation itself and the steps it declares, at every
level (:mod:`~meho_backplane.operations.governed_subops`). The card holds
the level in force of the whole operation, which is the level of its
highest step. Two places ask :func:`run_step_wait_reason`: the step gate
of a multi-step operation
(:func:`~meho_backplane.operations.composite._gate_subop`) and the
child-call block of the dispatcher (``_dispatch_now``). They ask it only
in a run that goes on after a person's approval. Nothing that waited for
its own approval before this rule runs under it.

A step keeps its own approval, whatever its policy answer, when one of
these holds (:func:`_keeps_own_approval`):

* it is a credential call
  (:func:`~meho_backplane.operations.service_grants.descriptor_credential_waits`);
* a fixed rule holds (:func:`~meho_backplane.policy.fixed_rules.fixed_rule_for`):
  a change of rights or of the policy inside MEHO, a change of rights in a
  target system, a credential, an address the caller gives,
  ``destructive`` and a delete. A step of a run is never the caller's own
  click in the web console;
* it is marked ``requires_approval`` for another reason than the plain
  "always ask" mark, for example an override row;
* no run approval covers it (the root shell mark);
* the person who approved the run may not approve the step's level, read
  off the decision audit row. For a step whose policy answer is "wait" the
  one approve rule decides, with the role and the relation the row records
  and the stricter entries of the stored policy files;
* it is a Keycloak write in a protected realm (MEHO's own login realm,
  ``master``, the target's admin realm), the check of a direct call
  (:func:`~meho_backplane.operations.grant_cover_check.grant_cover_refusal`).
  No run approval covers it, also not a platform admin's: the step waits
  for its own approval, and the direct call's checks decide that request.

A step whose policy answer is "wait" goes ahead under the approval only
when, in addition (:func:`_not_covered`):

* its policy rule is not one after which every call waits (``destructive``,
  "always wait", "wait when set", a per-call approval, an operation rule
  of a policy file, a protected realm), and no classification marks it
  "always wait";
* with ``CUSTOM_POLICY`` off, it is not marked ``requires_approval``;
* its level in force is not ``destructive``;
* it is on the card of the approval the run goes on under (a step the
  card listed when it was made, by connector and operation, or the
  approved call itself with the same params), and its level is not above
  the card's level, or the rule for a rise of the approved call covers it
  (:func:`~meho_backplane.operations.approved_run_rights.run_card_covers`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import ColumnElement, or_, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.policy.fixed_rules import changes_rights_in_force, fixed_rule_for
from meho_backplane.policy.switches import custom_policy_on
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator
    from meho_backplane.policy.stamp import RuleStamp

__all__ = [
    "LOGIN_REALM_REASON",
    "WAIT_REASON_PREFIX",
    "checked_level",
    "highest_level",
    "is_credential_step",
    "run_step_wait_reason",
    "step_rule_rows",
]

_log = structlog.get_logger(__name__)

_LEVEL_RANK: Final[dict[str, int]] = {"safe": 0, "caution": 1, "dangerous": 2, "destructive": 3}

#: The start of the reason MEHO stores when a step of an approved run waits
#: for its own approval (the ``wait_reason`` of the step's ``approval.request`` row).
WAIT_REASON_PREFIX = (
    "run_step_keeps_own_approval: a step of a run after an approval keeps its own approval"
)

#: The reason named when a Keycloak write in a protected realm waits for its own approval.
LOGIN_REALM_REASON: Final = "login_realm_needs_platform_admin"

#: The model rules after which every call waits for a person: no run approval covers them.
_NEVER_COVERED_RULES: Final[dict[str, str]] = {
    "destructive_waits": "destructive",
    "always_waits": "every_call_waits",
    "operation_waits": "every_call_waits",
    "protected_realm_waits": LOGIN_REALM_REASON,
}


async def run_step_wait_reason(
    verdict: PermissionVerdict,
    rule: RuleStamp | None,
    rows: Sequence[EndpointDescriptor],
    caller: Operator,
    *,
    target: Any,
    connector_id: str,
    params: dict[str, Any] | None,
) -> str | None:
    """Why a step of a run after an approval waits for its own approval; ``None``: it goes ahead.

    *verdict* is the step's policy answer (run or wait), *rule* the rule
    its policy gate kept (:func:`~meho_backplane.policy.stamp.take_rule`),
    with the level in force. *rows* are the step's rows
    (:func:`step_rule_rows`), *caller* the operator the step runs as, and
    *target*, *connector_id* and *params* the step's call. The answer is
    the reason MEHO stores for the wait: :data:`WAIT_REASON_PREFIX` and
    why. See the module text.
    """
    why = await _keeps_own_approval(rows, caller, target, connector_id, params, verdict, rule)
    if why is None and verdict is PermissionVerdict.NEEDS_APPROVAL:
        why = await _not_covered(rule, rows, connector_id, target, params)
    if why is None:
        return None
    _log.info("run_step_keeps_own_approval", op_id=rows[0].op_id, why=why)
    return f"{WAIT_REASON_PREFIX} ({why})"


async def _keeps_own_approval(
    rows: Sequence[EndpointDescriptor],
    caller: Operator,
    target: Any,
    connector_id: str,
    params: dict[str, Any] | None,
    verdict: PermissionVerdict,
    rule: RuleStamp | None,
) -> str | None:
    """The rule by which a step keeps its own approval, whatever its policy answer; else ``None``.

    A credential call, then for each row the rules of :func:`_own_approval_reason`,
    then a Keycloak write in a protected realm
    (:func:`~meho_backplane.operations.grant_cover_check.grant_cover_refusal`).
    """
    from meho_backplane.operations.grant_cover_check import grant_cover_refusal

    if is_credential_step(rows):
        return "every_call_waits"
    for row in rows:
        why = await _own_approval_reason(row, caller, verdict, rule)
        if why is not None:
            return why
    for row in rows:
        if await grant_cover_refusal(caller, row, target, connector_id, params) is not None:
            return LOGIN_REALM_REASON
    return None


def is_credential_step(rows: Sequence[EndpointDescriptor]) -> bool:
    """True when a call of the step is a credential call, by one of its *rows*.

    Such a step waits for its own approval on every call
    (:func:`~meho_backplane.operations.service_grants.descriptor_credential_waits`):
    no approval card covers it.
    """
    from meho_backplane.operations.service_grants import descriptor_credential_waits

    return any(descriptor_credential_waits(row) for row in rows)


async def _own_approval_reason(
    descriptor: EndpointDescriptor,
    caller: Operator,
    verdict: PermissionVerdict,
    stamp: RuleStamp | None,
) -> str | None:
    """The rule by which *descriptor* keeps its own approval; else ``None``.

    A fixed rule is named first (``floor:<rule id>``): a change of rights or
    of the policy inside MEHO, a change of rights in a target system, a
    credential, an address the caller gives, ``destructive`` and a delete.
    A step of a run is never the caller's own click in the web console.
    Then the approval flag set for another reason than the plain "always
    ask" mark, then a rule no run approval covers (the root shell mark),
    then a level the run's approver may not approve.
    """
    # Imported here: these modules import the dispatcher, which imports this module.
    from meho_backplane.operations.run_approval_gate import _never_covered

    rule = fixed_rule_for(descriptor, caller.model_copy(update={"web_session": False}))
    if rule is not None:
        _log.info("run_step_waits_for_fixed_rule", op_id=descriptor.op_id, rule=f"floor:{rule}")
        return f"floor:{rule}"
    if descriptor.requires_approval and not await _only_plain_mark(descriptor, caller):
        return "requires_approval"
    if _never_covered(descriptor):
        return "no_run_approval_covers_it"
    if await _level_past_the_approver(descriptor, verdict, stamp):
        return "approver_may_not_approve_step_level"
    return None


async def _level_past_the_approver(
    descriptor: EndpointDescriptor, verdict: PermissionVerdict, stamp: RuleStamp | None
) -> bool:
    """True when the run's approver may not approve *descriptor*'s level.

    The person who approved the run is read off the decision of the
    approval that the run goes on under. For a step whose policy answer is
    "wait", the one approve rule decides at the level in force (the higher
    of the row's level and the level of the gate's rule *stamp*), with the
    recorded role and relation and the stricter entries of the stored
    policy files
    (:func:`~meho_backplane.operations.approved_run_rights.run_approver_may_approve_by_rule`);
    for any other step, the recorded high-risk mark
    (:func:`~meho_backplane.operations.approved_run_rights.run_approver_may_approve`).
    """
    from meho_backplane.operations.approved_run_rights import (
        run_approver_may_approve,
        run_approver_may_approve_by_rule,
    )

    level = descriptor.safety_level
    if verdict is PermissionVerdict.NEEDS_APPROVAL:
        if stamp is not None and stamp.level is not None:
            level = max(level, stamp.level, key=_level_rank)
        may = await run_approver_may_approve_by_rule(level, descriptor.op_id)
    else:
        may = await run_approver_may_approve(level)
    if may:
        return False
    _log.info("run_step_waits_for_step_level", op_id=descriptor.op_id, level=level)
    return True


async def _only_plain_mark(descriptor: EndpointDescriptor, caller: Operator) -> bool:
    """True when the plain mark is the only reason *descriptor* asks for approval.

    The applied row does not say whether an override row set the approval
    flag too, so the override rows of the step's operation (install-wide
    and of the caller's tenant) are read again.
    """
    from meho_backplane.operations.op_policy import OpKey, has_plain_mark, load_overrides

    if not has_plain_mark(descriptor):
        return False
    key = OpKey.of(descriptor)
    async with get_sessionmaker()() as session:
        overrides = await load_overrides(session, tenant_id=caller.tenant_id, keys=[key])
    return not any(o.requires_approval for o in overrides.get(key, []))


async def _not_covered(
    rule: RuleStamp | None,
    rows: Sequence[EndpointDescriptor],
    connector_id: str,
    target: Any,
    params: dict[str, Any] | None,
) -> str | None:
    """Why the run's approval does not cover a waiting step; ``None`` when it covers it.

    With ``CUSTOM_POLICY`` off a step marked ``requires_approval`` keeps its
    own approval too.
    """
    from meho_backplane.operations.approved_run_rights import run_card_covers

    never = _NEVER_COVERED_RULES.get(rule.rule_id) if rule is not None else None
    if never is not None:
        return never
    if any(row.policy_always_wait for row in rows):
        return "every_call_waits"
    if not custom_policy_on(get_settings()) and any(row.requires_approval for row in rows):
        return "requires_approval"
    level = checked_level(rows, rule.level if rule is not None else None)
    if level == "destructive":
        return "destructive"
    return await run_card_covers(connector_id, rows[0].op_id, level, target, params)


async def step_rule_rows(
    step: EndpointDescriptor, tenant_id: UUID | None, *, session: AsyncSession | None = None
) -> list[EndpointDescriptor]:
    """The rows of a step-gate step that the step rule reads.

    *session* is a database session to read with; without one the read
    opens its own.

    With ``CUSTOM_POLICY`` off this is ``[step]``, and nothing is read. With
    the switch on it holds one copy of *step* for each stored row of the
    step's operation (the built-in row and the row of the caller's tenant),
    with the stored facts of that row: the parameter schema, the HTTP verb,
    the tags and the class. Its risk level is the higher of the step's
    declared level and the stored one. A fact counts when either row holds
    it: the step keeps its own approval when the rule holds for one copy.
    The copies also carry the stored ``hard_to_undo``: with the switch on it
    is a delete sign, so a step whose stored row has it keeps its own approval.
    They carry the other declared facts of the stored row too (``effect``,
    ``deletes`` and the four yes/no facts), so a rule that reads them finds them.
    With no stored row it is ``[step]``. *step* keeps its declared values:
    the gate, the card and the approval request use it.
    """
    if not custom_policy_on(get_settings()):
        return [step]
    if session is None:
        stored = await _stored_step_rows(step, tenant_id)
    else:
        stored = await _stored_step_rows(step, tenant_id, session=session)
    return [_with_stored_facts(step, row) for row in stored] or [step]


def _with_stored_facts(step: EndpointDescriptor, stored: EndpointDescriptor) -> EndpointDescriptor:
    """A copy of *step* with the stored facts of *stored*, at the higher of the two levels."""
    row = EndpointDescriptor(
        product=step.product,
        version=step.version,
        impl_id=step.impl_id,
        op_id=step.op_id,
        source_kind=step.source_kind,
        safety_level=max(step.safety_level, stored.safety_level, key=_level_rank),
        requires_approval=step.requires_approval,
        parameter_schema=stored.parameter_schema,
        method=stored.method,
        path=stored.path,
        tags=stored.tags,
        op_class=stored.op_class,
        hard_to_undo=stored.hard_to_undo,
        changes_rights=changes_rights_in_force(stored),
        credential=stored.credential,
        caller_address=stored.caller_address,
        effect=stored.effect,
        deletes=stored.deletes,
        cannot_be_undone=stored.cannot_be_undone,
        runs_caller_code=stored.runs_caller_code,
        turns_off_safeguard=stored.turns_off_safeguard,
        interrupts_service=stored.interrupts_service,
    )
    row.policy_always_wait = step.policy_always_wait
    row.credential_call = step.credential_call
    row.delete_call_reason = step.delete_call_reason
    row.code_safety_level = step.code_safety_level
    row.code_requires_approval = step.code_requires_approval
    row.code_parameter_schema = stored.parameter_schema
    return row


def highest_level(rows: Sequence[EndpointDescriptor]) -> str:
    """The highest risk level of *rows*: the level the step rule checks."""
    return max((row.safety_level for row in rows), key=_level_rank)


def checked_level(rows: Sequence[EndpointDescriptor], level_in_force: str | None) -> str:
    """The level one step is checked at: the highest of *rows* and its level in force.

    *rows* are the step's rows (:func:`step_rule_rows`), and
    *level_in_force* is the level the policy gate decided with, or ``None``
    when it gave none. The step rule compares this level with the approval
    card of the run, and the level in force of a multi-step operation counts
    each declared step at it
    (:func:`~meho_backplane.operations.step_level.step_check`).
    """
    level = highest_level(rows)
    if level_in_force is None:
        return level
    return max(level, level_in_force, key=_level_rank)


def _level_rank(level: str) -> int:
    """The rank of a risk level; an unknown level counts as ``safe``."""
    return _LEVEL_RANK.get(level, 0)


async def _stored_step_rows(
    step: EndpointDescriptor, tenant_id: UUID | None, *, session: AsyncSession | None = None
) -> list[EndpointDescriptor]:
    """The stored rows of *step*'s operation: the built-in row and the caller's tenant's row."""
    visible: ColumnElement[bool] = EndpointDescriptor.tenant_id.is_(None)
    if tenant_id is not None:
        visible = or_(visible, EndpointDescriptor.tenant_id == tenant_id)
    stmt = select(EndpointDescriptor).where(
        visible,
        EndpointDescriptor.product == step.product,
        EndpointDescriptor.version == step.version,
        EndpointDescriptor.impl_id == step.impl_id,
        EndpointDescriptor.op_id == step.op_id,
    )
    if session is not None:
        return list((await session.execute(stmt)).scalars())
    async with get_sessionmaker()() as own:
        return list((await own.execute(stmt)).scalars())
