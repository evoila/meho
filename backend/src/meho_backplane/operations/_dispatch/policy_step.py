# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 2 of a dispatch: decide if the call runs, waits for a person, or is refused."""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple

import structlog

from meho_backplane.auth.agent_admission import is_agent_caller
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.auth.principal_block import PrincipalBlockUnavailableError
from meho_backplane.auth.principal_block_run import mark_step_refused
from meho_backplane.broadcast.announce_gate import announce_gate_blocks
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._after_gate import AfterGateCheck, checks_after_gate
from meho_backplane.operations._audit import (
    audit_safe,
    policy_decision_var,
    policy_rule_var,
    with_audit_receipt,
)
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_denied_and_return,
    _audit_error_and_return,
    _elapsed_ms,
    _error_extras_for_audit,
    _refuse_reveal,
)
from meho_backplane.operations._dispatch.find_operation import FoundCall
from meho_backplane.operations._dispatch.park_call import _handle_needs_approval
from meho_backplane.operations._errors import result_announce_required, result_denied
from meho_backplane.operations._preview_steps import agent_acts as _agent_acts
from meho_backplane.operations._preview_steps import agent_step_refusal
from meho_backplane.operations._principal_block_gate import refusal_for_blocked_step
from meho_backplane.operations._secret_values import has_caller_only_fields
from meho_backplane.operations._validate import policy_gate
from meho_backplane.operations.approved_run_rights import (
    REQUESTER_RECORD_MISSING,
    approved_run_refusal,
)
from meho_backplane.operations.approved_step_check import approved_step_refusal
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    composite_depth_var,
    runs_after_approval,
)
from meho_backplane.operations.composite_steps import (
    child_read_sent_again,
    earlier_run_sent_a_request,
    mark_child_cleared_by_person,
)
from meho_backplane.operations.deny_reasons import (
    AGENT_HANDOFF_REFUSED,
    INGESTED_CREDENTIAL_MINT_REFUSED,
    INSUFFICIENT_ROLE,
    POLICY_DENIED,
    ROLE_INSUFFICIENT,
)
from meho_backplane.operations.op_class_of import write_note_op_class
from meho_backplane.operations.role_floors import reader_change_denial, role_floor_denial
from meho_backplane.operations.run_step_rules import run_step_wait_reason
from meho_backplane.operations.secondary_target_policy import (
    act_binding,
    approved_agent_requester,
    approved_requester_sub,
    run_step_caller,
)
from meho_backplane.operations.service_grants import credential_call_waits
from meho_backplane.operations.wait_when_set import raise_descriptor_for_call
from meho_backplane.policy.stamp import RuleStamp, row_rule, take_rule

_log = structlog.get_logger(__name__)


async def _agent_step_refusal(
    *, operator: Operator, descriptor: EndpointDescriptor, connector_id: str, target: Any
) -> str | None:
    """Refuse a multi-step call up front when the agent may not run a write step.

    A write step with no grant (#6189), or with a ``deny`` grant (#6285),
    or a multi-step operation that changes something and declares no
    steps (#6298). Run before the call waits for approval. An approved
    call is checked again by :func:`approved_step_refusal` (#6314).

    Only for an agent and only at the top level: the steps of the call are
    checked here, with the same list the preview checks, so the call never
    stops half-way at a step the agent's grants refuse.
    """
    if not _agent_acts(operator) or composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
        return None
    return await agent_step_refusal(
        operator=operator, descriptor=descriptor, connector_id=connector_id, target=target
    )


def _requester_runs_approved_call(operator: Operator) -> bool:
    """True when the requester of an approved call runs it, not a reviewer.

    The agent's own resume and a hosted agent run (:func:`_agent_acts`), and
    the requester's re-run of a failed approved call, which binds the
    requester of the row (:func:`approved_requester_sub`). A reviewer who
    runs the call from an approvals surface is not the requester.
    """
    return _agent_acts(operator) or approved_requester_sub() == operator.sub


class _Judgement(NamedTuple):
    """What the policy says about a new call, and why."""

    verdict: PermissionVerdict
    reason: str | None
    code: str | None
    #: The rule the policy gate kept for this call; its level is the level in force.
    rule: RuleStamp | None


async def decide_call(
    call: FoundCall,
    *,
    reveal_secret: bool,
    preview_hash: str | None,
    idempotency_key: str | None,
) -> OperationResult | None:
    """``None`` when *call* may run now; otherwise its answer, already audited.

    A new call goes through the policy gate and may start to wait for a
    person. A call a person approved is not asked again, but the rights
    behind it are checked again.
    """
    operator = call.operator
    if has_caller_only_fields(call.op_id) and (
        not is_human_principal(operator)
        or is_agent_caller(operator)
        or approved_agent_requester() is not None
    ):
        denied = result_denied(
            call.op_id,
            "Only a person can export a secret handoff token. Nothing was sent to the target.",
            _elapsed_ms(call.started),
            reason_code=AGENT_HANDOFF_REFUSED,
        )
        return await _refuse_reveal(
            denied,
            operator=operator,
            descriptor=call.descriptor,
            target=call.target,
            params_hash=call.params_hash,
        )
    # A credential read that shows the hidden values only on request
    # (vault.kv.read) waits for approval when the call asks for them, and
    # some params make a call wait for a person on every call.
    raise_descriptor_for_call(call.descriptor, call.params, reveal_secret=reveal_secret)
    if call.approved:
        return await _recheck_approved_call(call, preview_hash=preview_hash)
    return await _decide_new_call(
        call,
        reveal_secret=reveal_secret,
        preview_hash=preview_hash,
        idempotency_key=idempotency_key,
    )


async def _decide_new_call(
    call: FoundCall,
    *,
    reveal_secret: bool,
    preview_hash: str | None,
    idempotency_key: str | None,
) -> OperationResult | None:
    """Act on the verdict of a call no person approved yet. Only an explicit yes runs."""
    verdict, reason, code, rule = await _judge_new_call(call, preview_hash=preview_hash)
    if verdict is not PermissionVerdict.DENY:
        step_refusal = await _agent_step_refusal(
            operator=call.operator,
            descriptor=call.descriptor,
            connector_id=call.connector_id,
            target=call.target,
        )
        if step_refusal is not None:
            verdict, reason = PermissionVerdict.DENY, step_refusal
    # The audit table takes only the three known verdicts. An unknown
    # one is refused below, so its row says ``deny``.
    known_verdict = isinstance(verdict, PermissionVerdict)
    policy_decision_var.set(verdict.value if known_verdict else PermissionVerdict.DENY.value)
    # The rule that decided this verdict.
    policy_rule_var.set(row_rule(rule, verdict))
    if verdict == PermissionVerdict.DENY:
        # The row keeps the reason and its code (#5773), so the audit
        # log says which rule refused the call.
        return await _audited_denial(
            call,
            result_denied(
                call.op_id, reason or "policy denied", _elapsed_ms(call.started), reason_code=code
            ),
        )
    minted = await _imported_mint_refusal(call)
    if minted is not None:
        return minted
    if verdict == PermissionVerdict.NEEDS_APPROVAL:
        # G11.2-T4 (#817): write a durable ApprovalRequest row (+ its
        # synchronous "request" audit row) and return an
        # awaiting_approval result. Reached by an agent principal
        # whose verdict floors to needs-approval AND (G11.7-T1 #1401)
        # by a human/service principal hitting a requires_approval op
        # — both park the call durably for an operator to decide.
        return await _handle_needs_approval(
            op_id=call.op_id,
            connector_id=call.connector_id,
            operator=call.operator,
            descriptor=call.descriptor,
            target=call.target,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=_elapsed_ms(call.started),
            preview_hash=preview_hash,
            idempotency_key=idempotency_key,
            reveal_secret=reveal_secret,
            wait_reason=reason,
            # The level in force the gate decided with; the approval card stores it.
            level_in_force=rule.level if rule is not None else None,
            checked_restrictions=rule.restrictions if rule is not None else (),
        )
    if verdict is not PermissionVerdict.AUTO_EXECUTE:
        # Defensive fail-closed: only an explicit AUTO_EXECUTE proceeds
        # to execution. Any unexpected verdict (a future enum member, a
        # bug in the resolver) denies rather than silently executing.
        return await _audited_denial(
            call,
            result_denied(
                call.op_id,
                reason or f"unexpected policy verdict {verdict!r}; denied",
                _elapsed_ms(call.started),
                reason_code=POLICY_DENIED,
            ),
        )
    return await _announce_refusal(call, verdict)


async def _judge_new_call(call: FoundCall, *, preview_hash: str | None) -> _Judgement:
    """Ask the policy gate about a call no person approved yet."""
    # G11.2-T3: async, three-state verdict (auto-execute / needs-approval
    # / deny). In a run after a person's approval, a child call is judged as
    # the one who asked for the run, whoever pressed the button.
    child = composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL
    caller = run_step_caller(call.operator) if child else (call.operator, None)
    code: str | None = None
    reason: str | None
    judged: Operator = call.operator
    judged_act: str | None = None
    if isinstance(caller, str):
        verdict, reason = PermissionVerdict.DENY, caller
        code = REQUESTER_RECORD_MISSING
    else:
        judged, judged_act = caller
        with act_binding(judged_act):
            verdict, reason = await policy_gate(
                operator=judged,
                descriptor=call.descriptor,
                target=call.target,
                connector_id=call.connector_id,
                preview_hash=preview_hash,
                params=call.params,
            )
    # The rule the gate kept for this call.
    rule = take_rule()
    policy_rule_var.set(rule)
    if verdict is not PermissionVerdict.DENY and child and runs_after_approval():
        verdict, reason = await _judge_step_of_approved_run(
            call, verdict, reason, rule=rule, judged=judged, judged_act=judged_act
        )
    return _Judgement(verdict, reason, code, rule)


async def _judge_step_of_approved_run(
    call: FoundCall,
    verdict: PermissionVerdict,
    reason: str | None,
    *,
    rule: RuleStamp | None,
    judged: Operator,
    judged_act: str | None,
) -> tuple[PermissionVerdict, str | None]:
    """The verdict of a child call in a run a person approved.

    #3980: a child call on the approval card goes ahead under that approval,
    and any other child call waits for its own approval
    (``run_step_wait_reason``). A ``deny`` never comes here, so it stays a
    deny. A credential read that a resume sends again is refused whenever it
    would wait: an approval request for it alone cannot finish the waiting
    run. A read that this run sent at once before the wait is sent again with
    no new wait.
    """
    op_id = call.op_id
    if child_read_sent_again(op_id):
        if verdict is PermissionVerdict.NEEDS_APPROVAL:
            return PermissionVerdict.DENY, (
                f"composite_resume_read_not_sent: the step {op_id!r} reads a "
                "credential; the run after an approval sends it again only when "
                "its policy lets it go ahead with no person"
            )
        # A read sent again waits only for its credential class.
        if credential_call_waits(call.descriptor.op_id, getattr(call.descriptor, "op_class", None)):
            _log.info("composite_credential_child_waits_after_approval", op_id=op_id)
            return PermissionVerdict.NEEDS_APPROVAL, reason
        return verdict, reason
    with act_binding(judged_act):
        step_wait = await run_step_wait_reason(
            verdict,
            rule,
            [call.descriptor],
            judged,
            target=call.target,
            connector_id=call.connector_id,
            params=call.params,
        )
    if step_wait is not None:
        _log.info("composite_child_keeps_own_approval", op_id=op_id)
        return PermissionVerdict.NEEDS_APPROVAL, step_wait
    if verdict is PermissionVerdict.NEEDS_APPROVAL:
        _log.info("composite_child_covered_by_approved_run", op_id=op_id)
        mark_child_cleared_by_person(op_id)
        return PermissionVerdict.AUTO_EXECUTE, reason
    return verdict, reason


async def _announce_refusal(call: FoundCall, verdict: PermissionVerdict) -> OperationResult | None:
    """Refuse a write that the tenant wants announced first, or ``None`` (#3133).

    In a tenant that has enabled the announce gate, a caller's
    caution-or-higher write-class op is rejected before execution unless the
    caller holds an active announce claim covering it; a person is never asked
    (#3762). Off by default and fail-open, so an ordinary dispatch proceeds
    unchanged. Not run for a call a person approved: re-gating it here would
    strand an approved op behind an announce it can no longer add.
    ``checks_after_gate`` is shared with ``meho policy explain``.
    """
    if AfterGateCheck.ANNOUNCE_RULE not in checks_after_gate(verdict):
        return None
    announce_block = await announce_gate_blocks(
        call.operator,
        op_class=write_note_op_class(call.descriptor),
        safety_level=call.descriptor.safety_level,
        target_name=getattr(call.target, "name", None),
    )
    if announce_block is None:
        return None
    return await _audited_denial(
        call,
        result_announce_required(call.op_id, announce_block, _elapsed_ms(call.started)),
        keep_reason=False,
    )


async def _recheck_approved_call(
    call: FoundCall, *, preview_hash: str | None
) -> OperationResult | None:
    """Check again what may have changed while an approved call waited.

    The gate does not ask for the approval again, because a person approved
    this exact call. The row is stamped with the verdict that governed it —
    ``needs-approval`` — so the executed row honestly records it was
    four-eyes-gated, not auto-executed.
    """
    operator, descriptor, target = call.operator, call.descriptor, call.target
    policy_decision_var.set(PermissionVerdict.NEEDS_APPROVAL.value)
    # The approval queue refuses an approver below the op's role
    # floor at the decision, so an approved call was approved by a
    # person with the role. From an approvals surface the call runs
    # under that reviewer; check the role again here as a backstop.
    # The requester's own run (an agent's resume, a hosted agent
    # run, or a re-run of a failed call by the requester) gets the
    # checks of a new call of its own login in
    # ``approved_run_refusal`` below.
    # A requester whose role is now Reader may not ask for the
    # change again: its own run is refused with the Reader sentence.
    requester_runs = _requester_runs_approved_call(operator)
    role_denial, role_code = (
        (await reader_change_denial(operator, descriptor, call.params), INSUFFICIENT_ROLE)
        if requester_runs
        else (role_floor_denial(call.op_id, operator.effective_tenant_role), ROLE_INSUFFICIENT)
    )
    if role_denial is not None:
        if requester_runs:
            policy_decision_var.set(PermissionVerdict.DENY.value)
        return await _audited_denial(
            call,
            result_denied(
                call.op_id, role_denial, _elapsed_ms(call.started), reason_code=role_code
            ),
        )
    # The rights of who asked are checked again, as for a new call
    # of the same login made now (:mod:`.approved_run_rights`).
    rights_refusal = await approved_run_refusal(
        operator=operator,
        requester_runs=requester_runs,
        descriptor=descriptor,
        connector_id=call.connector_id,
        target=target,
        params=call.params,
        preview_hash=preview_hash,
    )
    if rights_refusal is not None:
        policy_decision_var.set(PermissionVerdict.DENY.value)
        duration_ms = _elapsed_ms(call.started)
        # A refusal of the saved step names the step; the parent's row must commit.
        step_op_id = rights_refusal.step_op_id
        return await _audit_denied_and_return(
            result_denied(
                step_op_id or call.op_id,
                rights_refusal.text,
                duration_ms,
                reason_code=rights_refusal.code,
            ),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=duration_ms,
            require_audit=step_op_id is not None,
        )
    # #6298, #6314: an agent's grants may have changed while the
    # call waited. Check its steps again before the first one runs,
    # also when a person runs the call from an approvals surface,
    # so the resumed call does not stop half-way. The approval
    # request then ends as a failed run with this reason.
    step_refusal = await approved_step_refusal(
        operator=operator,
        descriptor=descriptor,
        connector_id=call.connector_id,
        target=target,
    )
    if step_refusal is not None:
        policy_decision_var.set(PermissionVerdict.DENY.value)
        duration_ms = _elapsed_ms(call.started)
        return await _audit_denied_and_return(
            result_denied(call.op_id, step_refusal, duration_ms),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=duration_ms,
        )
    return await _imported_mint_refusal(call)


async def block_list_unreadable(
    call: FoundCall, unreadable: PrincipalBlockUnavailableError
) -> OperationResult:
    """Refuse a call when a check of it could not read the block list.

    That check is the policy gate (the cover of a run approval reads the list
    with no copy), a step check, or a check of an approved run. The call does
    not run. A step notes the refusal, so its multi-step operation stops
    with it. A check inside the run answers in the run
    (:func:`~meho_backplane.operations._dispatch.audit_rows._audit_blocked_step_and_return`).
    """
    if composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
        mark_step_refused(unreadable)
    refused = refusal_for_blocked_step(
        call.op_id,
        unreadable,
        # After an approval: what the run that waited had sent.
        earlier_sent=earlier_run_sent_a_request(call.op_id),
    )
    return await _audit_error_and_return(
        refused,
        audit_id=uuid.uuid4(),
        operator=call.operator,
        descriptor=call.descriptor,
        target=call.target,
        params=call.params,
        params_hash=call.params_hash,
        duration_ms=refused.duration_ms,
    )


async def _imported_mint_refusal(call: FoundCall) -> OperationResult | None:
    """Refuse an imported operation that creates a credential, also after an approval."""
    if call.descriptor.source_kind != "ingested" or call.op_class != "credential_mint":
        return None
    denied = result_denied(
        call.op_id,
        (
            "Imported operations that create credentials cannot run until a typed "
            "connector or Vault sink stores the new credential. Nothing was sent to "
            "the target."
        ),
        _elapsed_ms(call.started),
        reason_code=INGESTED_CREDENTIAL_MINT_REFUSED,
    )
    return await _refuse_reveal(
        denied,
        operator=call.operator,
        descriptor=call.descriptor,
        target=call.target,
        params_hash=call.params_hash,
    )


async def _audited_denial(
    call: FoundCall, denied: OperationResult, *, keep_reason: bool = True
) -> OperationResult:
    """Write the ``denied`` row of a policy decision and return *denied* with its receipt.

    *keep_reason* puts the reason and its code on the row.
    """
    receipt = await audit_safe(
        audit_id=uuid.uuid4(),
        event_class=AuditEventClass.POLICY_DECISION,
        operator=call.operator,
        descriptor=call.descriptor,
        target=call.target,
        params_hash=call.params_hash,
        result_status="denied",
        duration_ms=denied.duration_ms,
        error_extras=_error_extras_for_audit(denied) if keep_reason else None,
    )
    return with_audit_receipt(denied, receipt)
