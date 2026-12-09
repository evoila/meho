# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approved request is checked again when it runs.

A person approved one exact call. MEHO does not ask for the approval again
when the call runs, but it checks again what can change while the call
waits. One function decides whether any call goes ahead under an approval
(:func:`may_go_ahead`). The first run after the approval (on an approvals
surface, or in the agent's own wait) and every re-run check:

* **The risk level**, for every requester. MEHO compares the level stamped
  on the approval card with the level of the operation now. The run is
  refused when the level went up to ``destructive``, or went up to
  ``dangerous`` and the person who approved may not approve that level. A
  card with no stamped level is refused when the operation is
  ``destructive`` now.
* **The level in force of the call**, for every requester. MEHO works it
  out again, with the same function as for a new call
  (:func:`~meho_backplane.operations.call_level.call_level`): the
  operation, the "high risk" mark of the target and the stored raises.
  It turns it into the level the approval card would show now. When that
  level is higher than the card's ``safety_level`` and is ``destructive``,
  or is ``dangerous`` and the person who approved may not approve that
  level, nothing runs: the approval does not cover it (rule
  ``level_rose_since_approval``). A card with no ``safety_level`` skips
  this check.
* **The person who approved**: the one approve rule, with the recorded role
  and relation and the stricter entries of the policy files now, must let
  that person approve the card's level. A decision row with no recorded
  role counts as no: the call does not go ahead.
* **Once**: the approved call goes ahead once in a run.
* **The grants of an agent that asked**, and of the acting agent of a
  hosted agent run: a ``deny`` grant, or no grant while
  ``AGENT_GRANT_REQUIRED`` is ``on``, refuses the run.
* **A revoked agent login** (the caller, or the acting agent of a hosted
  agent run) and a blocked login refuse the run.

A re-run also checks the caller's role and grants from the caller's token
now, as for a new call. The approver is read as recorded at the decision.

Who is checked
==============

* **The caller, when it is the one that asked**: the agent's own wait, a
  hosted agent run, and the requester's re-run. A re-run of a request made
  inside a hosted agent run binds that acting agent again.
* **The agent that asked, when a person runs the call from an approvals
  surface** (console, CLI, REST ``/approve`` and ``/decide``). MEHO builds
  the agent again from the record on the approval card
  (:func:`~meho_backplane.operations.approved_step_check.requester_record`).
  An agent's request whose card has no readable record of the agent is
  refused when a person runs it from an approvals surface. The agent must
  ask again with a new request.

A refused request stays approved and can run again later. On an approvals
surface and in the agent's wait, the run ends as a failed run with the
reason. The approved step of a multi-step operation gets the risk level
and grant checks before it clears (:func:`approved_step_refusal_now`). A
step cannot run again on its own, so its answer says to start a new run
of the operation. The re-run checks the same rules before it takes the run
(:mod:`~meho_backplane.operations.approval_rerun`), so a refused re-run
does not change the request.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

import structlog
from sqlalchemy import select

from meho_backplane.auth.delegation import ACTOR_SUB_KEY
from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    composite_depth_var,
    composite_dispatch_var,
)
from meho_backplane.operations.deny_reasons import LEVEL_ROSE_SINCE_APPROVAL, POLICY_DENIED
from meho_backplane.operations.secondary_target_policy import approved_agent_requester

if TYPE_CHECKING:
    from collections.abc import Sequence

    from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor

__all__ = [
    "ApprovedRun",
    "CallUnderApproval",
    "RightsRefusal",
    "approved_run_refusal",
    "approved_step_refusal_now",
    "bind_approved_run",
    "may_go_ahead",
    "run_approver_may_approve",
    "with_card_steps",
]

_log = structlog.get_logger(__name__)

#: The risk levels from low to high.
_RISK_ORDER: Final[tuple[str, ...]] = ("safe", "caution", "dangerous", "destructive")

#: The kinds of login that ask as a machine (an agent, a service login).
_MACHINE_KINDS: Final[frozenset[str]] = frozenset(
    {PrincipalKind.AGENT.value, PrincipalKind.SERVICE.value}
)

#: The approval rules that let a person approve a ``dangerous`` change.
_HIGH_RISK_RULES: Final[frozenset[str]] = frozenset(
    {"sa_operator_or_admin", "sa_operator_self_approval"}
)

#: The key of the decision audit row that says whether the approver may
#: approve a ``dangerous`` change.
_HIGH_RISK_KEY: Final[str] = "approver_may_approve_high_risk"

#: The key of the approval card that lists the steps it showed, as
#: ``[connector id, operation id]`` pairs.
CARD_STEPS_KEY: Final[str] = "card_steps"


@dataclass(frozen=True)
class ApprovedRun:
    """What the rights check reads about the approved request that runs."""

    request_id: uuid.UUID
    tenant_id: uuid.UUID
    request_audit_id: uuid.UUID | None
    op_id: str
    #: The risk level stamped on the request when it was made.
    approved_level: str | None
    #: The level in force on the approval card (its ``safety_level``), or ``None``.
    approved_in_force: str | None = None
    #: True when an agent, a service login or a hosted agent run asked.
    machine: bool = False
    #: The hash of the approved call's params.
    params_hash: str | None = None
    #: The steps the approval card showed, as (connector id, operation id).
    #: ``None`` when the card lists none.
    card_steps: frozenset[tuple[str, str]] | None = None
    #: The connector and the target of the approved call.
    connector_id: str | None = None
    target_id: str | None = None
    #: The level that decides who may approve the card
    #: (:func:`~meho_backplane.operations.approval_queue.approval_risk_level`).
    approver_level: str = "destructive"
    #: The parent the resume re-enters (the request's ``resume_parent``, after
    #: its check value matched): its operation and the hash of its params.
    #: ``None`` when the run re-enters no parent.
    parent: tuple[str, str] | None = None
    #: Holds ``True`` once the approved call itself went ahead in this run (:func:`_claim`).
    spent: list[bool] = field(default_factory=list, compare=False, repr=False)


@dataclass(frozen=True)
class RightsRefusal:
    """Why an approved run may not run now.

    *reason* is the short cause, and *text* the full answer of a refused
    first run. *new_approval* is ``True`` when the approval does not cover
    the risk level now, and ``False`` when a new call would be refused.
    *rule* is the rule id of the refusal, when it has its own.
    """

    reason: str
    text: str
    new_approval: bool
    rule: str | None = None


_approved_run_var: ContextVar[ApprovedRun | None] = ContextVar("approved_run", default=None)


def _approved_run_of(request: ApprovalRequest, parent: dict[str, Any] | None) -> ApprovedRun:
    """The fields of *request* the rights check reads, with the *parent* the run re-enters."""
    from meho_backplane.operations._validate import compute_params_hash
    from meho_backplane.operations.approval_queue import approval_risk_level, registered_level

    in_force = (request.proposed_effect or {}).get("safety_level")
    reentered = None
    if isinstance(parent, dict):
        parent_op, parent_params = parent.get("op_id"), parent.get("params")
        if isinstance(parent_op, str) and isinstance(parent_params, dict):
            reentered = (parent_op, compute_params_hash(parent_params))
    listed = (request.proposed_effect or {}).get(CARD_STEPS_KEY)
    # The row's level at the request: the check compares it with the row's level now.
    return ApprovedRun(
        request_id=request.id,
        tenant_id=request.tenant_id,
        request_audit_id=request.request_audit_id,
        op_id=request.op_id,
        approved_level=registered_level(request),
        approved_in_force=in_force if isinstance(in_force, str) else None,
        # As the policy gate reads it for the call that waited.
        machine=request.principal_kind in _MACHINE_KINDS or request.principal_act is not None,
        params_hash=request.params_hash,
        connector_id=request.connector_id,
        target_id=str(request.target_id) if request.target_id is not None else None,
        approver_level=approval_risk_level(request),
        card_steps=(
            frozenset((str(pair[0]), str(pair[1])) for pair in listed)
            if isinstance(listed, list)
            else None
        ),
        parent=reentered,
    )


@contextmanager
def bind_approved_run(
    request: ApprovalRequest, *, parent: dict[str, Any] | None = None
) -> Iterator[None]:
    """Bind *request* while its approved call runs, for :func:`approved_run_refusal`.

    *parent* is the parent the resume re-enters, after its check against the
    value stored with the request; ``None`` when the run re-enters none.
    """
    token = _approved_run_var.set(_approved_run_of(request, parent))
    try:
        yield
    finally:
        _approved_run_var.reset(token)


def _rank(level: str | None) -> int | None:
    return _RISK_ORDER.index(level) if level in _RISK_ORDER else None


async def _approved_decision(run: ApprovedRun) -> dict[str, Any] | None:
    """The payload of the decision audit row that approved *run*; ``None`` when none is found."""
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import AuditLog

    stmt = select(AuditLog.payload).where(
        AuditLog.tenant_id == run.tenant_id,
        AuditLog.path == "approval.decision",
        AuditLog.payload["approval_request_id"].as_string() == str(run.request_id),
    )
    if run.request_audit_id is not None:
        stmt = stmt.where(AuditLog.parent_audit_id == run.request_audit_id)
    async with get_sessionmaker()() as session:
        for payload in (await session.execute(stmt)).scalars():
            if isinstance(payload, dict) and payload.get("decision") == "approved":
                return payload
    return None


async def _approver_may_approve_high_risk(run: ApprovedRun) -> bool:
    """True when the person who approved *run* may approve a ``dangerous`` call.

    Read off the decision audit row of *run*. When the row has the key
    ``approver_may_approve_high_risk``, its value decides. A row without the
    key counts as ``True`` only when its rule is a high-risk rule.
    """
    payload = await _approved_decision(run)
    if payload is None:
        return False
    if _HIGH_RISK_KEY in payload:
        return payload[_HIGH_RISK_KEY] is True
    return payload.get("approval_rule") in _HIGH_RISK_RULES


async def run_approver_may_approve(level: str) -> bool:
    """True when the person who approved the run that goes on now may approve *level*.

    ``safe`` and ``caution`` need no more than an approver. A higher level
    needs a person who may approve another person's ``dangerous`` change,
    read off the decision of the bound approval
    (:func:`_approver_may_approve_high_risk`). With no bound approval the
    answer is ``False`` for such a level.
    """
    if level in _RISK_ORDER[:2]:
        return True
    run = _approved_run_var.get()
    return run is not None and await _approver_may_approve_high_risk(run)


async def _approve_rule_now(run: ApprovedRun, level: str, op_id: str) -> tuple[bool, str] | None:
    """The one approve rule for the person who approved *run*, at *level*, by the policy now.

    The rule (:func:`~meho_backplane.policy.approve_rule.may_approve`) reads
    the role and the relation the decision audit row records and the
    stricter entries of the stored policy files for *op_id* now. Gives yes or
    no and the rule; ``None`` when the row records no role.
    """
    from meho_backplane.operations.approval_queue import load_approve_policy
    from meho_backplane.policy.approvals_part import ROLES
    from meho_backplane.policy.approve_rule import RELATIONS, may_approve

    payload = await _approved_decision(run)
    role = payload.get("approver_role") if payload is not None else None
    relation = payload.get("approver_relation") if payload is not None else None
    if role not in ROLES or relation not in RELATIONS:
        return None
    policy = await load_approve_policy(run.tenant_id)
    answer = may_approve(role, level, relation=relation, stricter=policy.stricter(op_id))
    return answer.yes, answer.rule


async def _rise_covered(run: ApprovedRun, level: str) -> bool:
    """True when the approval of *run* covers a rise of its call to *level*.

    The one rule for a rise after the approval, for the row's own level and
    for the level in force: a rise to ``destructive`` is not covered; a rise
    to ``dangerous`` is covered when the person who approved may approve
    that level (:func:`_approver_may_approve_high_risk`); a rise to a lower
    level is covered.
    """
    if level == "destructive":
        return False
    if level == "dangerous":
        return await _approver_may_approve_high_risk(run)
    return True


def card_steps_of(op_id: str) -> list[list[str]]:
    """The steps an approval card of *op_id* shows: its declared steps, at every level.

    Each step is a ``[connector id, operation id]`` pair.
    """
    from meho_backplane.operations.governed_subops import governed_subops_for

    expanded: set[str] = {op_id}
    found: list[list[str]] = []
    pending = [op_id]
    while pending:
        surface = governed_subops_for(pending.pop())
        if surface is None:
            continue
        for step in surface.sub_op_ids:
            if [surface.connector_id, step] not in found:
                found.append([surface.connector_id, step])
            if step not in expanded:
                expanded.add(step)
                pending.append(step)
    return found


def with_card_steps(proposed_effect: dict[str, Any], op_id: str) -> dict[str, Any]:
    """*proposed_effect* with the steps its card shows (:func:`card_steps_of`), when it has any.

    A ``card_steps`` key that *proposed_effect* brings is not kept.
    """
    effect = {key: value for key, value in proposed_effect.items() if key != CARD_STEPS_KEY}
    steps = card_steps_of(op_id)
    return {**effect, CARD_STEPS_KEY: steps} if steps else effect


@dataclass(frozen=True)
class CallUnderApproval:
    """A call that asks to go ahead under the bound approval (:func:`may_go_ahead`).

    *row_level* and *level* are its row's level and its level in force now.
    *params* are the params the call runs with. *approved_call*: the call a
    person approved (a run or a step), or the parent the request records,
    not a step of its run.
    """

    connector_id: str
    op_id: str
    target: Any
    params: dict[str, Any]
    row_level: str | None
    level: str | None
    approved_call: bool = False


@dataclass(frozen=True)
class Stop:
    """Why a call does not go ahead under the approval."""

    reason: str
    text: str = ""
    rule: str | None = None


async def may_go_ahead(call: CallUnderApproval) -> Stop | None:
    """Why *call* does not go ahead under the bound approval; ``None``: it goes ahead.

    All must hold; what cannot be told does not hold. The inputs:

    * the operation, connector, target and params: the approved call has
      the ones the person approved, compared with the stored params hash;
      the parent the request records (operation and params), on the same
      connector and target, goes ahead, and its approved step is checked
      when the run reaches it;
    * once: the approved call goes ahead once in a run (:func:`_claim`,
      under the database claim of the run); a later call like it does not go
      ahead, also as a step the card lists;
    * the card: any other call is a step the card lists;
    * the level: not above the card, or :func:`_rise_covered` covers it; a
      card with no level covers no step;
    * the person who approved: the recorded role must be there, and the one
      approve rule must let that person approve the card's level and the
      level of the call now.

    The one exception: with no bound approval the approved call itself goes ahead.
    """
    run = _approved_run_var.get()
    if run is None:
        return None if call.approved_call else Stop("no_approval_of_the_run")
    if call.approved_call and run.parent is not None and _is_the_call(run, call, *run.parent):
        return None
    exact = _is_the_call(run, call, run.op_id, run.params_hash)
    if call.approved_call and not exact:
        return Stop("not_the_approved_call", "the call is not the one the person approved")
    listed = run.card_steps is not None and (call.connector_id, call.op_id) in run.card_steps
    if exact and not _claim(run):
        if not (call.approved_call or listed):
            return Stop("not_on_the_approval_card")
        return Stop("approved_call_used", "the approval of this call was used in this run")
    if not exact and not listed:
        return Stop("not_on_the_approval_card")
    rise = await (_approved_call_rise(run, call) if exact else _step_rise(run, call.level))
    return rise or await _approver_stop(run, call, exact=exact)


def _is_the_call(
    run: ApprovedRun, call: CallUnderApproval, op_id: str, params_hash: str | None
) -> bool:
    """True when *call* is *op_id* with the params of *params_hash*, on the approved target."""
    from meho_backplane.operations._validate import params_hash_matches

    target_id = getattr(call.target, "id", None)  # as the request stores it: a UUID, else none
    if (call.op_id, call.connector_id) != (op_id, run.connector_id):
        return False
    if (str(target_id) if isinstance(target_id, uuid.UUID) else None) != run.target_id:
        return False
    return params_hash is not None and params_hash_matches(call.params, params_hash)


def _claim(run: ApprovedRun) -> bool:
    """Claim the one use of the approved call; with no wait in between, one task of the run wins."""
    if run.spent:
        return False
    run.spent.append(True)
    return True


#: The refusal when the decision records no role of the person who approved.
_NO_ROLE: Final[str] = "approver_role_not_recorded"
_NO_ROLE_TEXT: Final[str] = "the decision does not record the role of the person who approved it"

#: The end of the answer when the row's own level rose past the card, by the new level.
_ROW_ROSE: Final[dict[str | None, str]] = {
    "destructive": "higher than the approved one",
    None: "and the person who approved it may not approve that level",
}


async def _approved_call_rise(run: ApprovedRun, call: CallUnderApproval) -> Stop | None:
    """Why the approved call rose above its card: its row's level, then its level in force."""
    row, now, approved = call.row_level, _rank(call.row_level), _rank(run.approved_level)
    why = "and the request has none stamped" if row == "destructive" else None
    if approved is not None:
        rose = now is not None and now > approved and not await _rise_covered(run, cast(str, row))
        why = _ROW_ROSE.get(row, _ROW_ROSE[None]) if rose else None
    if why is not None:
        return Stop("risk_raised", f"the risk level of {run.op_id!r} is now {row!r}, {why}")
    card, level = _rank(run.approved_in_force), _rank(call.level)
    if card is None or level is None or level <= card:
        return None
    if await _rise_covered(run, cast(str, call.level)):
        return None
    return Stop(
        LEVEL_ROSE_SINCE_APPROVAL,
        f"the risk level of this call rose since it was approved, from "
        f"{run.approved_in_force!r} to {call.level!r} (rule {LEVEL_ROSE_SINCE_APPROVAL})",
        LEVEL_ROSE_SINCE_APPROVAL,
    )


async def _step_rise(run: ApprovedRun, level: str | None) -> Stop | None:
    """Why a step's level in force is above the card's level and the rise rule does not cover it.

    A card with no level covers no step.
    """
    card, rank = _rank(run.approved_in_force or run.approved_level), _rank(level)
    if card is None:
        return Stop("card_has_no_level")
    if rank is None:
        return Stop("level_above_the_approval")
    if rank <= card:
        return None
    if await _rise_covered(run, cast(str, level)):
        return None
    return Stop("level_above_the_approval")


async def _approver_stop(run: ApprovedRun, call: CallUnderApproval, *, exact: bool) -> Stop | None:
    """Why the person who approved may not approve the call's level by the policy now.

    The levels are the step's level in force; for the approved call, its
    card's level (``approver_level``) and its level in force now, each on
    its own: a policy entry holds for one level. A decision row with no
    recorded role counts as no, for every call (``approver_role_not_recorded``).
    """
    if not exact:
        levels = [call.level or run.approver_level]
    elif call.level is None or call.level == run.approver_level:
        levels = [run.approver_level]
    else:
        levels = [run.approver_level, call.level]
    for level in levels:
        answer = await _approve_rule_now(run, level, call.op_id)
        if answer is None:
            return Stop(_NO_ROLE, _NO_ROLE_TEXT, _NO_ROLE)
        if answer[0]:
            continue
        if not exact:
            return Stop("approver_may_not_approve_step_level")
        return Stop(
            "approver_may_not_approve_now",
            f"the person who approved it may not approve a {level!r} change by the policy "
            f"now (rule {answer[1]})",
        )
    return None


async def _call_level_now(
    run: ApprovedRun | None,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any] | None,
    registered: str,
) -> str | None:
    """The approved call's level in force now, stamped as at the park with *registered*.

    ``None`` when nothing is bound or the card has no ``safety_level``.
    """
    from meho_backplane.operations.call_level import call_level
    from meho_backplane.operations.decide_call import _card_level
    from meho_backplane.operations.dispatcher import stamp_card_levels

    if run is None or descriptor.op_id != run.op_id or run.approved_in_force is None:
        return None
    level = await call_level(run.tenant_id, descriptor, target, params, machine=run.machine)
    card: dict[str, Any] = {}
    stamp_card_levels(card, registered, _card_level(level))
    return cast(str, card["safety_level"])


def _no_record_refusal(op_id: str) -> str:
    return (
        f"the grants of the agent that asked for {op_id!r} cannot be checked, because the "
        "approval request has no record of the agent"
    )


def _who_to_check(
    operator: Operator, op_id: str, *, requester_runs: bool
) -> tuple[Operator, Any] | str | None:
    """The login whose rights count and the context to bind.

    ``None`` when there is no agent to check; a refusal text when an agent
    asked but its card has no readable record.
    """
    if requester_runs:
        return operator, nullcontext()
    requester = approved_agent_requester()
    if requester is None:
        return None
    principal, act = requester
    if principal is None:
        return _no_record_refusal(op_id)
    return principal, structlog.contextvars.bound_contextvars(**{ACTOR_SUB_KEY: act})


def _refusal_text(
    run: ApprovedRun | None, why: str, *, new_approval: bool, no_record: bool = False
) -> str:
    """The answer to a refused approved run: the reason, and what to do next."""
    head = "the approved call" if run is None else f"approval request {run.request_id}"
    if no_record:
        return f"{head} did not run: {why}. The agent must ask again with a new request."
    if new_approval:
        return (
            f"{head} did not run: {why}, so this approval does not cover it. "
            "The request stays approved. Ask again with a new request."
        )
    return (
        f"{head} did not run: a new call of the login that asked would be refused now "
        f"({why}). The request stays approved. Run it again when the rights allow it, "
        "or ask again with a new request."
    )


def _refusal(
    run: ApprovedRun | None,
    why: str,
    *,
    new_approval: bool,
    no_record: bool = False,
    rule: str | None = None,
) -> RightsRefusal:
    text = _refusal_text(run, why, new_approval=new_approval, no_record=no_record)
    return RightsRefusal(why, text, new_approval, rule)


async def approved_run_refusal(
    *,
    operator: Operator,
    requester_runs: bool,
    descriptor: EndpointDescriptor,
    connector_id: str,
    target: Any,
    params: dict[str, Any],
    preview_hash: str | None,
) -> RightsRefusal | None:
    """Why the approved call may not run now, or ``None``.

    *requester_runs* is ``True`` when *operator* is the login that asked.
    Only the top-level call is checked; a step of a multi-step operation
    keeps its own checks (:func:`approved_step_refusal_now`). The check
    only decides: it records no grant use.
    """
    from meho_backplane.db.models import PermissionVerdict
    from meho_backplane.operations._validate import policy_gate

    if composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
        return None
    run = _approved_run_var.get()
    who = _who_to_check(operator, descriptor.op_id, requester_runs=requester_runs)
    if isinstance(who, str):
        return _refusal(run, who, new_approval=True, no_record=True)
    if who is not None:
        principal, binding = who
        with binding:
            verdict, reason = await policy_gate(
                operator=principal,
                descriptor=descriptor,
                target=target,
                connector_id=connector_id,
                preview_hash=preview_hash,
                params=params,
                decide_only=True,
            )
        if verdict is PermissionVerdict.DENY:
            _log.info(
                "approved_run_rights_refused",
                op_id=descriptor.op_id,
                requester_sub=principal.sub,
                operator_sub=operator.sub,
            )
            why = reason or "policy denied"
            return _refusal(run, why, new_approval=False)
    stop = await may_go_ahead(
        CallUnderApproval(
            connector_id=connector_id,
            op_id=descriptor.op_id,
            target=target,
            params=params,
            row_level=descriptor.safety_level,
            level=await _call_level_now(run, descriptor, target, params, descriptor.safety_level),
            approved_call=True,
        )
    )
    if stop is None:
        return None
    _log.info("approved_run_needs_new_approval", op_id=descriptor.op_id, reason=stop.reason)
    return _refusal(run, stop.text or stop.reason, new_approval=True, rule=stop.rule)


def _step_refusal_text(reason: str) -> str:
    """The answer to a refused approved step: a step cannot run again on its own."""
    parent = composite_dispatch_var.get()
    operation = "the multi-step operation" if parent is None else repr(parent[0])
    return (
        f"{reason} (the approved step did not run. A step of a multi-step operation "
        f"cannot run again on its own: start a new run of {operation}.)"
    )


async def approved_step_refusal_now(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    connector_id: str,
    target: Any,
    params: dict[str, Any],
    level_rows: Sequence[EndpointDescriptor] = (),
) -> str | None:
    """Why the approved step of a multi-step operation may not run now, or ``None``.

    Read when MEHO runs the parent of an approved step again, before the
    step clears. *descriptor* is the step with its level now (after the
    override rows and the classification). *params* are the step's params.
    Two checks, as for a single call:

    * **The approval** (:func:`may_go_ahead`). The row's level is the
      highest of the step and of *level_rows* (with ``CUSTOM_POLICY`` on,
      the rows of :func:`~meho_backplane.operations.run_step_rules.step_rule_rows`).
    * **The grants of the agent that asked**, and of the acting agent of a
      hosted run: a ``deny`` grant, or no grant while
      ``AGENT_GRANT_REQUIRED`` is ``on``, refuses the step.
    """
    from meho_backplane.db.models import PermissionVerdict
    from meho_backplane.operations._preview_steps import agent_acts
    from meho_backplane.operations._validate import policy_gate
    from meho_backplane.operations.run_step_rules import highest_level

    run = _approved_run_var.get()
    registered = highest_level((descriptor, *level_rows))
    stop = await may_go_ahead(
        CallUnderApproval(
            connector_id=connector_id,
            op_id=descriptor.op_id,
            target=target,
            params=params,
            row_level=registered,
            level=await _call_level_now(run, descriptor, target, params, registered),
            approved_call=True,
        )
    )
    if stop is not None:
        _log.info("approved_step_needs_new_approval", op_id=descriptor.op_id, reason=stop.reason)
        return _step_refusal_text(f"{POLICY_DENIED}: {stop.text or stop.reason}")
    who: tuple[Operator, Any] | str | None
    if agent_acts(operator):
        who = operator, nullcontext()
    else:
        who = _who_to_check(operator, descriptor.op_id, requester_runs=False)
    if who is None:
        return None
    if isinstance(who, str):
        return _step_refusal_text(f"{POLICY_DENIED}: {who}")
    principal, binding = who
    with binding:
        verdict, reason = await policy_gate(
            operator=principal,
            descriptor=descriptor,
            target=target,
            connector_id=connector_id,
            decide_only=True,
        )
    if verdict is not PermissionVerdict.DENY:
        return None
    _log.info("approved_step_grant_refused", op_id=descriptor.op_id, requester_sub=principal.sub)
    return _step_refusal_text(reason or POLICY_DENIED)
