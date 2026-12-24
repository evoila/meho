# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The audit row and the answer of a call that did not end with a plain success.

Every phase of :func:`meho_backplane.operations.dispatcher.dispatch` ends a
refused or failed call here: one function writes the row, cleans the answer
and returns it. No phase module is imported here, so each of them can use it.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from meho_backplane.auth.agent_admission import is_agent_caller
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.auth.principal_block_run import mark_step_refused
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor
from meho_backplane.operations._audit import AuditCommitError, audit_safe, with_audit_receipt
from meho_backplane.operations._composite_steps import mark_when_a_step_is_unknown
from meho_backplane.operations._errors import MESSAGE_SOURCE_KEY, result_audit_commit_failed
from meho_backplane.operations._principal_block_gate import refusal_for_blocked_step
from meho_backplane.operations._vendor_text import redact_error_result, withhold_vendor_text
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.secondary_target_policy import (
    approved_agent_requester,
    target_viewer,
)
from meho_backplane.operations.uncertain_outcome import UNCERTAIN_OUTCOME


def _hide_secret_ref(operator: Operator) -> bool:
    """True when target secret_ref paths must be hidden from caller or approved requester."""
    if is_agent_caller(operator):
        return True
    if approved_agent_requester() is not None:
        return True
    viewer = target_viewer(operator)
    return viewer is None or is_agent_caller(viewer)


def _elapsed_ms(started: float) -> float:
    """Wall-clock-since-*started* in milliseconds."""
    return (time.monotonic() - started) * 1000


async def _refuse_reveal(
    result: OperationResult,
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params_hash: str,
) -> OperationResult:
    """Refuse a ``reveal_secret: true`` call that does not come from a console value page.

    Nothing runs and no approval request is made. The answer is
    ``status: "denied"`` with the reason code and text of
    :func:`~meho_backplane.operations.reveal_console_only.reveal_refusal`:
    an agent, and a hosted agent run, get the agent refusal of release
    v0.49.0, word for word; a person's token and a service login get
    ``reveal_console_only`` and one fixed sentence with the console address.
    The answer names no target. The audit row is committed before the
    answer leaves, for every kind of caller: when it cannot be saved, the
    caller gets the audit failure error with ``execution_outcome:
    "not_started"`` (:func:`result_audit_commit_failed`) instead.
    """
    op_id, duration_ms = result.op_id, result.duration_ms
    try:
        receipt = await audit_safe(
            audit_id=uuid.uuid4(),
            event_class=AuditEventClass.POLICY_DECISION,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status="denied",
            duration_ms=duration_ms,
            error_extras=_error_extras_for_audit(result),
            require_audit=True,
        )
    except AuditCommitError:
        return result_audit_commit_failed(op_id, duration_ms, not_started=True)
    return with_audit_receipt(result, receipt)


def _error_extras_for_audit(result: OperationResult) -> dict[str, Any] | None:
    """The structured error envelope to persist on the DISPATCH audit row (#2680).

    A plain-dict copy of the built error result's ``extras`` -- the same
    envelope the caller receives (``error_code``, plus ``http_status`` +
    ``upstream_message`` on an upstream HTTP error, and every per-builder
    diagnostic field). ``operations/_errors/`` already Tier-1-redacts +
    caps every free-text leaf, so the copy is durable-ledger-safe as is.
    ``None`` when the result carries no extras (nothing to persist), which
    keeps ``payload["error"]`` absent rather than writing an empty dict.
    """
    extras = result.extras
    return dict(extras) if extras else None


def _without_message_source(result: OperationResult) -> OperationResult:
    """Drop the own-message mark from an error result a handler returned.

    Only :func:`~meho_backplane.operations._errors.result_connector_error`
    sets the mark, from the type of the raised error. A handler that returns
    its own result cannot set it, so the vendor text of an operation that
    sends a secret stays hidden.
    """
    if MESSAGE_SOURCE_KEY not in result.extras:
        return result
    extras = {key: value for key, value in result.extras.items() if key != MESSAGE_SOURCE_KEY}
    return result.model_copy(update={"extras": extras})


async def _audit_returned_result(
    raw: Any,
    *,
    audit_id: uuid.UUID,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    started: float,
) -> Any:
    """Write the operation's own audit row when a handler *returns* a result.

    A typed or composite handler can return an :class:`OperationResult`
    instead of raising: an error result (#4274, for example a composite's
    ``composite_resume_unsupported``), or the result of a step that stopped
    the operation part-way on the ``enforce_subop_policy`` seam (#4275): the
    step waits for approval (``awaiting_approval``) or is denied (``denied``).
    Without this row nothing carries this dispatch's ``audit_id``, yet the
    rows of the steps that ran point at it as ``parent_audit_id``, the waiting
    step's ``approval.request`` row does too, and the flight-recorder trace is
    stored under it. Any other status passes through unchanged, and anything
    that is not an :class:`OperationResult` is the raw payload and passes
    through too.

    The row is an ``operation_execution`` row: the operation's code ran, even
    if only partly. The step's own decision stays on the step's decision row
    (#3733). ``result_status`` is the status the caller got, and
    ``payload["error"]`` holds the result's extras (the ``approval_request_id``
    of a wait, the ``reason`` of a deny). The row records the real elapsed
    time, because a handler-built result may carry ``duration_ms=0``. The
    caller gets the handler's result as it was, plus the row's ``audit_id``.

    An error row is written fail-open, like every error row: when it does not
    commit the caller still gets the error, only without an ``audit_id``. A
    wait or deny row is written fail-closed (``require_audit=True``), like the
    ``ok`` row: the caller must never hear "waits for approval" or "denied"
    for a run that left no record (postulate 7). When that row does not
    commit the caller gets ``audit_commit_failed``; for a wait the result
    keeps the ``approval_request_id``, because the request is saved and still
    waits. The row is written last, after the handler returned, so it never
    shares the approval request's transaction and is never changed later
    (``docs/decisions/composite-audit-when-a-step-waits.md``).
    """
    if not isinstance(raw, OperationResult):
        return raw
    duration_ms = _elapsed_ms(started)
    if raw.status == "error":
        return await _audit_error_and_return(
            _without_message_source(raw),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    if raw.status not in ("awaiting_approval", "denied"):
        return raw
    try:
        receipt = await audit_safe(
            audit_id=audit_id,
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status=raw.status,
            duration_ms=duration_ms,
            error_extras=_error_extras_for_audit(raw),
            require_audit=True,
        )
    except AuditCommitError:
        approval_request_id = raw.extras.get("approval_request_id")
        return result_audit_commit_failed(
            descriptor.op_id,
            duration_ms,
            approval_request_id=str(approval_request_id) if approval_request_id else None,
        )
    return raw.model_copy(update={"audit_id": receipt})


async def _audit_blocked_step_and_return(
    blocked_exc: PrincipalBlockedStepError,
    *,
    op_id: str,
    audit_id: uuid.UUID,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    started: float,
) -> OperationResult:
    """Write the audit row of an operation the block list stopped, and return its answer.

    The row has the status the caller gets: ``denied`` (403) with the code
    ``principal_blocked`` for a blocked login, ``error`` when the list cannot
    be read. The refusal is noted for the running operation, so a multi-step
    operation above this one stops with it too. A refusal of the send check
    is noted where it was refused; a check that raised
    :class:`~meho_backplane.auth.principal_block.PrincipalBlockUnavailableError`
    is noted here.
    """
    mark_step_refused(blocked_exc)
    refusal = refusal_for_blocked_step(op_id, blocked_exc)
    audited: OperationResult = await _audit_returned_result(
        refusal.model_copy(update={"duration_ms": _elapsed_ms(started)}),
        audit_id=audit_id,
        operator=operator,
        descriptor=descriptor,
        target=target,
        params=params,
        params_hash=params_hash,
        started=started,
    )
    return audited


async def _audit_error_and_return(
    result: OperationResult,
    *,
    audit_id: uuid.UUID,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    duration_ms: float,
    raw_payload: Any | None = None,
    redaction_manifest: list[dict[str, Any]] | None = None,
    redaction_policy_id: str | None = None,
    handle_metadata: dict[str, Any] | None = None,
    change_may_have_run: bool = False,
) -> OperationResult:
    """Write the ``result_status='error'`` audit row for a built result, then return it.

    #2680: inverts the legacy audit-then-build ordering. Every error arm now
    builds its structured :class:`OperationResult` **first** so the envelope
    is in scope for the audit write; this helper threads that envelope
    (:func:`_error_extras_for_audit`) into ``audit_safe`` ->
    ``write_audit_row`` -> ``_build_audit_payload`` so the durable DISPATCH
    row records the same ``error_code`` / ``http_status`` / ``upstream_message``
    detail the caller received, not merely ``result_status='error'``. The
    audited duration equals the returned result's duration because the arm
    passes the one ``duration_ms`` it built the result with. The broadcast
    frame is untouched (params-only) -- the envelope rides the audit row alone.

    *raw_payload* / *redaction_manifest* / *redaction_policy_id* are available
    to error arms that already hold connector-boundary redaction artefacts;
    pre-response error arms pass ``None``. Fail-open on the audit write is
    preserved: ``audit_safe`` swallows its own internal failures,
    so the never-raises contract holds and the built ``result`` is always
    returned.

    *handle_metadata* (#4223) is set by the composite terminal-error arm when
    the reducer put an oversized error envelope behind a result handle, so the
    audit row carries the ``handle_id`` the way a reduced success row does.

    #3864: when the row commits, the returned result carries its ``audit_id``,
    the same receipt the success path returns. So an approver, and the stored
    result of an approved run, can point at the row that records the failure.

    #4854: for an operation that sends a secret, the vendor's text is replaced
    first (:func:`~meho_backplane.operations._vendor_text.withhold_vendor_text`).
    Every error result passes here, so the caller's answer, the audit row and
    the stored approval result all hold the same text.

    #5031: then, for every operation, secrets are removed from the whole
    result (:func:`~meho_backplane.operations._vendor_text.redact_error_result`):
    secret-named fields and Tier-1 shapes in every string of ``error``,
    ``extras`` and ``result``.
    """
    result = mark_when_a_step_is_unknown(result, audit_id)
    result = withhold_vendor_text(
        result,
        op_id=descriptor.op_id,
        tags=descriptor.tags,
        op_class=descriptor_op_class(descriptor),
    )
    result = redact_error_result(result)
    if result.handle is None:
        handle_metadata = None
    error_extras = _error_extras_for_audit(result)
    if change_may_have_run:
        # The target may have run the change: the audit row says so, with the
        # switch ``redirect_on_change_result`` off and on.
        error_extras = {**(error_extras or {}), "execution_outcome": UNCERTAIN_OUTCOME}
    receipt = await audit_safe(
        audit_id=audit_id,
        event_class=AuditEventClass.OPERATION_EXECUTION,
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        result_status="error",
        duration_ms=duration_ms,
        raw_payload=raw_payload,
        redaction_manifest=redaction_manifest,
        redaction_policy_id=redaction_policy_id,
        handle_metadata=handle_metadata,
        error_extras=error_extras,
    )
    return with_audit_receipt(result, receipt)


async def _audit_denied_and_return(
    result: OperationResult,
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    duration_ms: float,
    result_status: str = "denied",
    require_audit: bool = False,
) -> OperationResult:
    """Write the ``denied`` audit row for a refused park, then return the result.

    *result_status* is the status of the row. A refusal because MEHO cannot
    read the block list passes ``error``, like a call that runs. With
    *require_audit* the row must commit: when it does not, the answer is
    ``audit_commit_failed``.

    The one audit path for every refusal that stops a park before an approval
    row exists: the destructive-tier binding checks (#3197, #4647), a
    ``write_capability_denied`` preflight, an idempotency-key conflict, and
    a missing or malformed key of the encrypted one-time store. Shared by the dispatcher park
    (:func:`_handle_needs_approval`) and the composite sub-op gate
    (``composite.enforce_subop_policy``). The row lands
    on the refused op's own path with the refusal details under
    ``payload["error"]``, like an ordinary policy denial. For a sub-op the
    row carries the parent operation's audit id through
    :data:`~meho_backplane.operations._audit.parent_audit_id_var`, which the
    composite branch binds for the whole handler body. The parent operation
    gets its own ``denied`` execution row from :func:`_audit_returned_result`
    when the handler returns the refusal (#4275); this row records the step's
    decision, so the step keeps its own record (#3733).

    The op's own check before the wait for approval
    (:func:`~meho_backplane.operations._park_check.park_check_refusal`)
    uses this path too.

    #4669: when the row commits, the returned result carries its ``audit_id``,
    like an error result does. The parent operation's own row replaces it on
    the caller's answer for a sub-op (:func:`_audit_returned_result`).
    """
    try:
        receipt = await audit_safe(
            audit_id=uuid.uuid4(),
            event_class=AuditEventClass.POLICY_DECISION,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status=result_status,
            duration_ms=duration_ms,
            error_extras=_error_extras_for_audit(result),
            require_audit=require_audit,
        )
    except AuditCommitError:
        return result_audit_commit_failed(descriptor.op_id, duration_ms)
    return with_audit_receipt(result, receipt)
