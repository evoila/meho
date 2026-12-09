# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approved request is checked again when it runs.

A person approved one exact call. MEHO does not ask for the approval again
when the call runs, but it checks again what can change while the call
waits. The first run after the approval (on an approvals surface, or in the
agent's own wait) and every re-run check:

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
* **The person who approved**: the one approve rule, with the role and
  the relation the decision audit row records and the stricter entries of
  the stored policy files now, must let that person approve the card's
  level. Otherwise nothing runs, and a new approval is needed. A decision
  row with no recorded role skips this check.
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
from typing import TYPE_CHECKING, Any, Final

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
    "RightsRefusal",
    "approved_run_refusal",
    "approved_step_refusal_now",
    "bind_approved_run",
    "run_approver_may_approve",
    "run_approver_may_approve_by_rule",
    "run_card_covers",
    "spend_approved_call",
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
    #: Holds ``True`` once the approved call itself went ahead in this run.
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


def _approved_run_of(request: ApprovalRequest) -> ApprovedRun:
    """The fields of *request* the rights check reads."""
    from meho_backplane.operations.approval_queue import registered_level

    in_force = (request.proposed_effect or {}).get("safety_level")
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
        card_steps=(
            frozenset((str(pair[0]), str(pair[1])) for pair in listed)
            if isinstance(listed, list)
            else None
        ),
    )


@contextmanager
def bind_approved_run(request: ApprovalRequest) -> Iterator[None]:
    """Bind *request* while its approved call runs, for :func:`approved_run_refusal`."""
    token = _approved_run_var.set(_approved_run_of(request))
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


async def run_approver_may_approve_by_rule(level: str, op_id: str) -> bool:
    """True when the one approve rule lets the person who approved the run approve *level*.

    The rule (:func:`~meho_backplane.policy.approve_rule.may_approve`) reads
    the role and the relation the decision audit row of the bound approval
    records, and the stricter entries of the stored policy files for
    *op_id*. A decision row with no recorded role is read as
    :func:`run_approver_may_approve` reads it.
    """
    run = _approved_run_var.get()
    answer = await _approve_rule_now(run, level, op_id) if run is not None else None
    if answer is None:
        return await run_approver_may_approve(level)
    return answer[0]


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


async def _approver_refusal(run: ApprovedRun | None) -> str | None:
    """Why the person who approved *run* may not approve its card's level by the policy now.

    The card's level is its ``safety_level``, else its stamped level. ``None``
    when the approve rule lets that person approve it, when the card has no
    level, or when the decision row records no role.
    """
    level = (run.approved_in_force or run.approved_level) if run is not None else None
    if run is None or level is None:
        return None
    answer = await _approve_rule_now(run, level, run.op_id)
    if answer is None or answer[0]:
        return None
    return (
        f"the person who approved it may not approve a {level!r} change by the policy "
        f"now (rule {answer[1]})"
    )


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


def card_steps_of(op_id: str, connector_id: str) -> list[list[str]]:
    """The steps an approval card of *op_id* shows: its declared steps, at every level.

    Each step is a ``[connector id, operation id]`` pair. *connector_id* is
    the connector of the call: the list of *op_id* is the one for that
    connector, and the list of a step is the one for the connector that
    names the step. Each step is expanded once per connector and op id, so
    the same step id on two connectors gives the steps of both.
    """
    from meho_backplane.operations.governed_subops import governed_subops_for

    expanded: set[tuple[str, str]] = {(connector_id, op_id)}
    found: list[list[str]] = []
    pending: list[tuple[str, str]] = [(connector_id, op_id)]
    while pending:
        parent_connector, parent_op = pending.pop()
        surface = governed_subops_for(parent_op, parent_connector)
        if surface is None:
            continue
        for step in surface.sub_op_ids:
            key = (surface.connector_id, step)
            if list(key) not in found:
                found.append(list(key))
            if key not in expanded:
                expanded.add(key)
                pending.append(key)
    return found


def with_card_steps(
    proposed_effect: dict[str, Any], op_id: str, connector_id: str
) -> dict[str, Any]:
    """*proposed_effect* with the steps its card shows (:func:`card_steps_of`), when it has any."""
    steps = card_steps_of(op_id, connector_id)
    return {**proposed_effect, CARD_STEPS_KEY: steps} if steps else proposed_effect


def spend_approved_call() -> None:
    """Mark that the approved call itself went ahead in the run bound now."""
    run = _approved_run_var.get()
    if run is not None and not run.spent:
        run.spent.append(True)


def _on_the_card(
    run: ApprovedRun, connector_id: str, op_id: str, target: Any, params: dict[str, Any]
) -> bool:
    """True when the call is the approved call itself, or a step the card listed.

    The approved call counts once, with the same connector, target and
    params (:func:`spend_approved_call`). A card that lists no steps covers
    no step.
    """
    from meho_backplane.operations._validate import params_hash_matches

    target_id = getattr(target, "id", None)
    if (
        not run.spent
        and (op_id, connector_id) == (run.op_id, run.connector_id)
        and (str(target_id) if target_id is not None else None) == run.target_id
        and run.params_hash
        and params_hash_matches(params, run.params_hash)
    ):
        run.spent.append(True)
        return True
    return run.card_steps is not None and (connector_id, op_id) in run.card_steps


async def run_card_covers(
    connector_id: str, op_id: str, level: str, target: Any, params: dict[str, Any] | None
) -> str | None:
    """Why the approval the run goes on under does not cover a step; ``None`` when it does.

    *connector_id* and *op_id* name the step, *level* is its level in force,
    and *target* and *params* are its call. The step is covered when it is on the approval
    card (:func:`_on_the_card`) and its level is not above the card's level
    (the card's ``safety_level``, else its stamped level). A step above the
    card is covered by the same rule as a rise of the approved call
    (:func:`_rise_covered`). With no bound approval nothing is covered.
    """
    run = _approved_run_var.get()
    if run is None:
        return "no_approval_of_the_run"
    if not _on_the_card(run, connector_id, op_id, target, params or {}):
        return "not_on_the_approval_card"
    card = _rank(run.approved_in_force or run.approved_level)
    rank = _rank(level)
    if rank is None:
        return "level_above_the_approval"
    if card is not None and rank <= card:
        return None
    if await _rise_covered(run, level):
        return None
    if card is None and rank <= _RISK_ORDER.index("caution"):
        return None
    return "level_above_the_approval"


async def _risk_refusal(run: ApprovedRun | None, descriptor: EndpointDescriptor) -> str | None:
    """Why the approval of *run* does not cover the risk level now, or ``None``.

    Only the call the person approved is compared, for every requester.
    """
    if run is None or descriptor.op_id != run.op_id:
        return None
    level = descriptor.safety_level
    approved, now = _rank(run.approved_level), _rank(level)
    if now is None:
        return None
    if approved is None:
        if level != "destructive":
            return None
        return f"the risk level of {run.op_id!r} is now {level!r}, and the request has none stamped"
    if now <= approved or await _rise_covered(run, level):
        return None
    if level == "destructive":
        return f"the risk level of {run.op_id!r} is now {level!r}, higher than the approved one"
    return (
        f"the risk level of {run.op_id!r} is now {level!r}, and the person who "
        "approved it may not approve that level"
    )


async def _level_in_force_refusal(
    run: ApprovedRun | None,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any] | None,
    registered: str,
) -> str | None:
    """Why the level in force of the call rose above the approval card's, or ``None``.

    The level in force now comes from the same function as for a new call
    (:func:`~meho_backplane.operations.call_level.call_level`). With
    *registered*, the level of the operation's own row as the park reads
    it, it becomes the level a card made now would hold, with the same
    functions that stamp a card at the park
    (:func:`~meho_backplane.operations.decide_call._card_level` and
    :func:`~meho_backplane.operations.dispatcher.stamp_card_levels`). So a
    call that only the floor of an open row raised compares as its card
    was stamped, and resumes as it was approved. A rise is decided by the
    same rule as in :func:`_risk_refusal` (:func:`_rise_covered`): a rise
    to ``destructive`` is refused, a rise to ``dangerous`` is refused when
    the person who approved may not approve that level, and a rise to
    ``caution`` resumes. A card with no ``safety_level`` is not checked
    here.
    """
    from meho_backplane.operations.call_level import call_level
    from meho_backplane.operations.decide_call import _card_level
    from meho_backplane.operations.dispatcher import stamp_card_levels

    if run is None or descriptor.op_id != run.op_id:
        return None
    approved = _rank(run.approved_in_force)
    if approved is None:
        return None
    level = await call_level(run.tenant_id, descriptor, target, params, machine=run.machine)
    card: dict[str, Any] = {}
    stamp_card_levels(card, registered, _card_level(level))
    now = card["safety_level"]
    rank_now = _rank(now)
    if rank_now is None or rank_now <= approved:
        return None
    # The same rule as for the row's own level (:func:`_rise_covered`).
    if await _rise_covered(run, now):
        return None
    return (
        f"the risk level of this call rose since it was approved, from "
        f"{run.approved_in_force!r} to {now!r} (rule {LEVEL_ROSE_SINCE_APPROVAL})"
    )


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
    risk = await _risk_refusal(run, descriptor) or await _approver_refusal(run)
    if risk is not None:
        _log.info("approved_run_needs_new_approval", op_id=descriptor.op_id, reason=risk)
        return _refusal(run, risk, new_approval=True)
    rose = await _level_in_force_refusal(run, descriptor, target, params, descriptor.safety_level)
    if rose is None:
        return None
    _log.info("approved_run_needs_new_approval", op_id=descriptor.op_id, reason=rose)
    return _refusal(run, rose, new_approval=True, rule=LEVEL_ROSE_SINCE_APPROVAL)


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
    level_rows: Sequence[EndpointDescriptor] = (),
    params: dict[str, Any] | None = None,
) -> str | None:
    """Why the approved step of a multi-step operation may not run now, or ``None``.

    Read when MEHO runs the parent of an approved step again, before the
    step clears. *descriptor* is the step with its level now (after the
    override rows and the classification). *params* are the step's params.
    Three checks, as for a single call:

    * **The risk level**, for every requester: the level stamped on the
      step's approval card is compared with the step's level now
      (:func:`_risk_refusal`). The level of each of *level_rows* counts
      too: with ``CUSTOM_POLICY`` on, the step gate passes the rows of
      :func:`~meho_backplane.operations.run_step_rules.step_rule_rows`,
      which carry the stored level of the step's operation.
    * **The level in force of the step**, for every requester
      (:func:`_level_in_force_refusal`), as the step's card was stamped: the
      highest level of the step and of *level_rows* is the registered one.
    * **The grants of the agent that asked**, and of the acting agent of a
      hosted run: a ``deny`` grant, or no grant while
      ``AGENT_GRANT_REQUIRED`` is ``on``, refuses the step.

    The person who approved must still be one the approve rule lets approve
    the card's level by the policy now (:func:`_approver_refusal`).
    """
    from meho_backplane.db.models import PermissionVerdict
    from meho_backplane.operations._preview_steps import agent_acts
    from meho_backplane.operations._validate import policy_gate
    from meho_backplane.operations.run_step_rules import highest_level

    run = _approved_run_var.get()
    for row in (descriptor, *level_rows):
        risk = await _risk_refusal(run, row) or await _approver_refusal(run)
        if risk is not None:
            _log.info("approved_step_needs_new_approval", op_id=descriptor.op_id, reason=risk)
            return _step_refusal_text(f"{POLICY_DENIED}: {risk}")
    registered = highest_level((descriptor, *level_rows))
    rose = await _level_in_force_refusal(run, descriptor, target, params, registered)
    if rose is not None:
        _log.info("approved_step_needs_new_approval", op_id=descriptor.op_id, reason=rose)
        return _step_refusal_text(f"{POLICY_DENIED}: {rose}")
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
