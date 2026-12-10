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
* it is not marked ``requires_approval``;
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

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.policy.fixed_rules import fixed_rule_for

if TYPE_CHECKING:
    from collections.abc import Sequence

    from meho_backplane.auth.operator import Operator
    from meho_backplane.policy.stamp import RuleStamp

__all__ = [
    "LOGIN_REALM_REASON",
    "WAIT_REASON_PREFIX",
    "highest_level",
    "run_step_wait_reason",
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
    (the step itself), *caller* the operator the step runs as, and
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
    from meho_backplane.operations.service_grants import descriptor_credential_waits

    if any(descriptor_credential_waits(row) for row in rows):
        return "every_call_waits"
    for row in rows:
        why = await _own_approval_reason(row, caller, verdict, rule)
        if why is not None:
            return why
    for row in rows:
        if await grant_cover_refusal(caller, row, target, connector_id, params) is not None:
            return LOGIN_REALM_REASON
    return None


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

    A step marked ``requires_approval`` keeps its own approval too.
    """
    from meho_backplane.operations.approved_run_rights import run_card_covers

    never = _NEVER_COVERED_RULES.get(rule.rule_id) if rule is not None else None
    if never is not None:
        return never
    if any(row.policy_always_wait for row in rows):
        return "every_call_waits"
    if any(row.requires_approval for row in rows):
        return "requires_approval"
    level = highest_level(rows)
    if rule is not None and rule.level is not None:
        level = max(level, rule.level, key=_level_rank)
    if level == "destructive":
        return "destructive"
    return await run_card_covers(connector_id, rows[0].op_id, level, target, params)


def highest_level(rows: Sequence[EndpointDescriptor]) -> str:
    """The highest risk level of *rows*: the level the step rule checks."""
    return max((row.safety_level for row in rows), key=_level_rank)


def _level_rank(level: str) -> int:
    """The rank of a risk level; an unknown level counts as ``safe``."""
    return _LEVEL_RANK.get(level, 0)
