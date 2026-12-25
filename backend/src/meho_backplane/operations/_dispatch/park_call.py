# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 3 of a dispatch: a call that waits for a person's approval.

It saves the approval request with its card, or refuses the call when it could
not run after an approval either.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockedStepError, raise_if_send_refused
from meho_backplane.auth.principal_block_agents import acting_agent_name
from meho_backplane.auth.principal_block_run import tracking_run
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import ApprovalRequestStatus, EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._after_gate import AfterGateCheck, checks_after_gate
from meho_backplane.operations._dispatch.approval_card import (
    _build_park_effect,
    _destructive_binding_refusal,
    _preflight_denied_refusal,
    needs_preview_first,
    stamp_card_levels,
)
from meho_backplane.operations._dispatch.audit_rows import _audit_denied_and_return
from meho_backplane.operations._dispatch.connector_step import _ingested_ops_refusal
from meho_backplane.operations._errors import (
    result_awaiting_approval,
    result_denied,
    result_idempotency_key_conflict,
    result_park_check_refused,
)
from meho_backplane.operations._park_check import park_check_refusal
from meho_backplane.operations._pre_policy_audit import audit_pre_policy_refusal
from meho_backplane.operations._principal_block_gate import refusal_for_blocked_step
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.operations.composite import COMPOSITE_DEPTH_TOP_LEVEL, composite_depth_var
from meho_backplane.operations.grant_approval import nobody_approves_reason
from meho_backplane.operations.op_class_of import descriptor_op_class

#: Why a call that keeps its params only in the encrypted one-time store is
#: refused when that store has no valid key. A connector's own refusal text
#: (``hidden_stored_param_refusal``) wins over it.
HANDOFF_KEY_MISSING_REASON = (
    "MEHO cannot keep this call while it waits: the encrypted one-time store "
    "has no valid key (APPROVAL_HANDOFF_ENCRYPTION_KEY)."
)


async def _block_refusal_while_preparing(op_id: str, duration_ms: float) -> OperationResult | None:
    """The block refusal while MEHO prepares an approval request, else ``None``.

    Call it inside the record of the preparation (:func:`tracking_run`), so
    the answer says ``uncertain`` when a request of the preparation was sent
    and ``not_started`` when none was sent.
    """
    try:
        await raise_if_send_refused()
    except PrincipalBlockedStepError as exc:
        return refusal_for_blocked_step(op_id, exc).model_copy(update={"duration_ms": duration_ms})
    return None


async def _handle_needs_approval(
    *,
    op_id: str,
    connector_id: str,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    duration_ms: float,
    preview_hash: str | None = None,
    idempotency_key: str | None = None,
    reveal_secret: bool = False,
    wait_reason: str | None = None,
    level_in_force: str | None = None,
    checked_restrictions: tuple[UUID, ...] = (),
) -> OperationResult:
    """Create a durable pending approval row and return an awaiting_approval result.

    G11.2-T4 (#817). Called when :func:`policy_gate` returns
    ``"needs_approval"``. Opens its own DB session (same pattern as
    :func:`audit_safe`) so the pending row + request audit
    row commit atomically without coupling to any outer transaction.
    *wait_reason* is the reason of the policy gate; the request audit row
    keeps it. *level_in_force* is the level the policy gate decided with. The
    card stores it as ``safety_level``, so the approve rules read it: a call
    that its target raises to ``destructive`` is approved only by an Admin.
    The level of the operation's own row goes into ``registered_level``; the
    preview binding checks here and at approve time read that one.
    *checked_restrictions* are the permission restrictions the policy gate
    checked the call against: when one of them ended since, the call is
    refused and nothing waits.

    When the op's check before the wait for approval refuses the call
    (:func:`~meho_backplane.operations._park_check.park_check_refusal`), the
    park is refused with ``refused_before_approval`` before anything else
    runs, and no approval row is written.

    When the op's park-time permission preflight says the write will be
    denied, the park is refused with ``write_capability_denied`` and no
    approval row is written (#3542, :func:`_preflight_denied_refusal`). The
    refusal is still recorded as a ``denied`` audit row through the same
    writer an ordinary policy denial uses, so the attempt stays in the
    operation audit trail.

    For a ``destructive``-tier op (#3197) the park is gated first by
    :func:`_destructive_binding_refusal`: it refuses (fail-closed, no
    approval row written) unless the caller presented a matching
    ``preview_hash`` and the ``proposed_effect`` carries a blast-radius
    statement. The refusal is recorded as a ``denied`` audit row like the
    preflight refusal above (#4647). The verified ``preview_hash`` is then
    persisted on the row for approve-time re-verification.

    A missing or malformed approval encryption key
    (``ApprovalHandoffKeyError``) returns a ``denied`` result whose message
    names the key setting, and writes the same ``denied`` audit row as the
    refusals above (keyed audit hash only, no param values). A failure
    while saving the approval request writes no audit row: it is logged as
    ``approval_queue_create_failed`` and returns a ``denied`` result.

    On success returns :func:`~meho_backplane.operations._errors.result_awaiting_approval`
    with the pending row's id in ``extras["approval_request_id"]``.

    With an ``idempotency_key`` (#3486), a retry of the same call by the
    same caller, asked the same way (``_Asker`` in ``approval_queue``: the
    kind of login, the people behind it, the ``reveal_secret`` choice, the
    acting agent and the agent run), returns the existing live row's id (and
    ``extras["approval_request_reused"] = True``) instead of a new row; no
    second ``approval.pending`` event is published. The gates above still
    run first, unchanged. A key held by a different call is refused with
    ``idempotency_key_conflict`` and nothing is parked.
    On unexpected failure, logs at error level and falls back to a
    ``denied`` result so the dispatcher never raises.

    *reveal_secret* is the caller's ``reveal_secret: true`` (an agent was
    refused before this point). It is saved on the request, outside the
    params and the params hash, so the approved run returns the values the
    caller asked for instead of the default view.
    """
    # Thread the current agent run id (if any) from the contextvar so the
    # approval request links back to the paused run.
    from meho_backplane.agent.invoke import current_agent_run_id_var
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.op_classes import hidden_stored_param_refusal
    from meho_backplane.operations.approval_handoff import ApprovalHandoffKeyError
    from meho_backplane.operations.approval_queue import (
        IdempotencyKeyConflictError,
        NoPersonWaitsError,
        create_pending_request,
        record_approval_step_event,
        resume_requester_var,
        rights_change_note,
        with_policy_wait_reason,
    )
    from meho_backplane.operations.narrowing import NarrowingRefusedError

    run_id = current_agent_run_id_var.get()

    # The op's own check, the preview and the permission check may send
    # requests (for example a Vault login and a capabilities request), and so
    # may the preview that a destructive call binds to. They run with the
    # caller's block check, like the call itself. The block is checked once
    # more right before the request is saved. A caller who is blocked
    # gets the block refusal, and no approval request is made.
    with tracking_run(
        is_step=composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL,
        login=(operator.sub, operator.tenant_id),
        op_id=op_id,
        agent_name=acting_agent_name(operator),
    ):
        # An op can turn on a check that runs before its call waits for
        # approval (``_park_check.register_park_check``). It refuses a param
        # that must not be stored in an approval request, for example a secret
        # given as a plain value. It runs first, so nothing of the call is
        # stored when it says no. The refusal is audited like the ones below.
        refusal = await park_check_refusal(
            op_id=op_id,
            connector_id=connector_id,
            descriptor=descriptor,
            operator=operator,
            target=target,
            params=params,
            duration_ms=duration_ms,
        )
        if refusal is None and AfterGateCheck.INGESTED_OPS in checks_after_gate(
            PermissionVerdict.NEEDS_APPROVAL
        ):
            refusal = await _ingested_ops_refusal(descriptor, target, op_id, duration_ms)
        blocked = await _block_refusal_while_preparing(op_id, duration_ms)
        proposed_effect: dict[str, Any] = {}
        if blocked is None and refusal is None:
            # G11.7 follow-up (#1437): give an op that can compute a
            # side-effect-free preview (notably ``k8s.apply``'s server-dry-run) a
            # chance to populate ``proposed_effect`` so the reviewer sees the diff
            # in the approval queue. Opt-in per op + fail-soft: ops without a
            # registered builder (or whose builder declines) yield ``None`` and
            # the queue stores the identifier-only default exactly as before. A
            # builder that *raises* parks with the identifier fields plus an
            # explicit ``preview_unavailable`` marker + reason (#1628), so the
            # reviewer can tell "blast-radius unknown" from a small action.
            #
            # G0.20-T4 (#1504): the same hook also runs the op's park-time
            # permission preflight (the Vault KV-write ops probe
            # ``sys/capabilities-self``) and merges its capability-only,
            # secret-free result under ``proposed_effect["permission_preflight"]``
            # so a write Vault would deny surfaces a "this write will be denied"
            # banner at park time instead of failing only after a four-eyes
            # approval. Fail-soft too: a probe fault degrades to no banner. When the
            # build raises, the request still stores the catalog risk level.
            proposed_effect = await _build_park_effect(
                op_id=op_id,
                connector_id=connector_id,
                descriptor=descriptor,
                operator=operator,
                target=target,
                params=params,
            )
            stamp_card_levels(proposed_effect, descriptor.safety_level, level_in_force)
            blocked = await _block_refusal_while_preparing(op_id, duration_ms)
        if blocked is None and refusal is None and needs_preview_first(descriptor):
            # #3197: the destructive tier refuses to park (fail-closed, no
            # approval row) unless the caller presented a matching
            # preview_hash and the blast-radius statement is present.
            # Non-destructive ops skip this entirely. #4647: the refused
            # attempt is still audited as a denial, like a policy denial.
            # Its preview belongs to the preparation, so the block is
            # checked once more after it, right before the request is saved.
            refusal = await _destructive_binding_refusal(
                op_id=op_id,
                connector_id=connector_id,
                operator=operator,
                target=target,
                params=params,
                preview_hash=preview_hash,
                proposed_effect=proposed_effect,
                duration_ms=duration_ms,
            )
            blocked = await _block_refusal_while_preparing(op_id, duration_ms)
    if blocked is not None:
        # ``denied`` for a blocked caller, ``error`` when MEHO cannot read
        # the block list: the same row as for a call that runs.
        return await _audit_denied_and_return(
            blocked,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
            result_status=blocked.status,
        )
    if refusal is not None:
        return await _audit_denied_and_return(
            refusal,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )

    # #3542: a preflight that says the write will be denied refuses the
    # park (no approval row written) instead of asking a person to approve
    # it. The attempt is still audited as a denial, like a policy denial,
    # with the capability-only refusal details on the row.
    refusal = _preflight_denied_refusal(
        op_id=op_id, proposed_effect=proposed_effect, duration_ms=duration_ms
    )
    # A card that nobody may approve (``register_nobody_approves``), for
    # example a policy import with no plan: the call does not wait.
    cannot_run = await nobody_approves_reason(
        op_id, proposed_effect, params, operator.tenant_id, stored=False
    )
    if refusal is None and cannot_run is not None:
        refusal = result_park_check_refused(op_id, cannot_run, duration_ms)
    if refusal is not None:
        return await _audit_denied_and_return(
            refusal,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )

    try:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            request = await create_pending_request(
                session,
                operator=operator,
                connector_id=connector_id,
                op_id=op_id,
                target=target,
                params=params,
                # The approval check needs every value, so the request
                # stores the full hash, not the audit hash in ``params_hash``.
                params_hash=compute_params_hash(params),
                run_id=run_id,
                proposed_effect=proposed_effect,
                preview_hash=preview_hash,
                idempotency_key=idempotency_key,
                reveal_secret=reveal_secret,
                # A child call that waits while an approved run goes on belongs
                # to the caller who started the run, like a step of the step
                # gate. ``None`` outside such a run.
                requester=resume_requester_var.get(),
                wait_reason=wait_reason,
                op_class=descriptor_op_class(descriptor),
                checked_restrictions=checked_restrictions,
            )
            await session.commit()
        reused = bool(getattr(request, "_reused", False))
        # Record the add-on step events AFTER commit so a phantom event
        # cannot outlive a failed transaction (the helper is fail-open). A
        # late retry that expired its old request and got another waiting
        # request still sends the old one's expiry event.
        expired_request = getattr(request, "_expired_request", None)
        if expired_request is not None:
            await record_approval_step_event(
                tenant_id=operator.tenant_id,
                request=expired_request,
                decision="expired",
                audit_id=expired_request._audit_id,
            )
        if not reused:
            await record_approval_step_event(
                tenant_id=operator.tenant_id,
                request=request,
                decision="pending",
                audit_id=request._audit_id,  # type: ignore[attr-defined]
            )
    except (NoPersonWaitsError, NarrowingRefusedError) as exc:
        return await _audit_denied_and_return(
            result_denied(op_id, str(exc), duration_ms, reason_code=exc.code),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except IdempotencyKeyConflictError as exc:
        return await _audit_denied_and_return(
            result_idempotency_key_conflict(op_id, exc.request_id, duration_ms),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except ApprovalHandoffKeyError:
        return await _audit_denied_and_return(
            result_denied(
                op_id,
                hidden_stored_param_refusal(op_id, params) or HANDOFF_KEY_MISSING_REASON,
                duration_ms,
            ),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except Exception:
        import structlog as _structlog

        _log = _structlog.get_logger(__name__)
        _log.exception(
            "approval_queue_create_failed",
            op_id=op_id,
            operator_sub=operator.sub,
        )
        # Fall back to denied so the caller gets a structured result
        # and the dispatcher's "never raises" contract is preserved.
        return await audit_pre_policy_refusal(
            result_denied(
                op_id,
                "requires_approval is True; approval queue unavailable",
                duration_ms,
                reason_code="approval_queue_unavailable",
            ),
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            target=target,
            descriptor=descriptor,
            params_hash=params_hash,
            refusal_code="approval_queue_unavailable",
            rate_limit_checked=True,
        )
    # The request is saved. The note is read last, outside the ``try`` above,
    # so it can never turn a stored request into a "denied" answer.
    return result_awaiting_approval(
        op_id,
        request.id,
        duration_ms,
        reused=reused,
        # The ``approval.reuse`` audit row is written by a call that got the
        # waiting request of the same call (APPROVAL_SAME_CALL_REUSE) and by a
        # retry with the same key (APPROVAL_RETRY_OWN_AUDIT_ROW).
        audit_id=getattr(request, "_reuse_audit_id", None) or request.request_audit_id,
        note=with_policy_wait_reason(await rights_change_note(request)),
        already_approved=reused and request.status == ApprovalRequestStatus.APPROVED,
        reveal=bool(request.reveal_secret),
    )
