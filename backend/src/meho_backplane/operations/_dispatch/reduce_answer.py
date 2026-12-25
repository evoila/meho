# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shorten a cleaned answer, store the full one behind a handle, write the audit row."""

from __future__ import annotations

import uuid
from typing import Any, Literal

import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.broadcast.reflex import build_reflex_advisory
from meho_backplane.broadcast.target_advisory import build_target_activity_advisory
from meho_backplane.checks.advisory import build_checks_alert_advisory
from meho_backplane.connectors import OperationResult, ResultHandle
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor
from meho_backplane.operations._audit import AuditCommitError, audit_safe, reveal_secret_var
from meho_backplane.operations._dispatch.audit_rows import _audit_error_and_return, _elapsed_ms
from meho_backplane.operations._dispatch.descriptor_hints import (
    _pagination_hint_from_descriptor,
    _result_digest_from_descriptor,
    _result_document_from_descriptor,
    _result_handle_from_descriptor,
    _result_objects_from_descriptor,
    _result_ordering_from_descriptor,
    _result_scalars_from_descriptor,
)
from meho_backplane.operations._dispatch.redact_answer import SecretView, _protect_secret_values
from meho_backplane.operations._dispatch.terminal_error import (
    _composite_error_guidance,
    _composite_error_summary,
    _terminal_error_inline_fields,
)
from meho_backplane.operations._errors import (
    result_audit_commit_failed,
    result_composite_terminal_error,
    wrap_ok_result,
)
from meho_backplane.operations._secret_values import fingerprint_value
from meho_backplane.operations.op_class_of import descriptor_op_class, write_note_op_class
from meho_backplane.operations.reducer import (
    SECRET_REVEAL_CONTEXT_KEY,
    Reducer,
    full_result_capture_var,
    handle_owner_sub_var,
)
from meho_backplane.operations.required_fields import REQUIRED_FIELDS_CONTEXT_KEY, required_fields
from meho_backplane.redaction import RedactionMiddlewareResult, manifest_to_audit_payload

_log = structlog.get_logger(__name__)


def default_reducer() -> Reducer:
    """The reducer of the running service, read at each call.

    ``set_default_reducer`` puts it on the dispatcher module, so it is read
    there and never kept here.
    """
    from meho_backplane.operations import dispatcher

    return dispatcher._DEFAULT_REDUCER


async def _reduce_composite_error_envelope(
    full_envelope: dict[str, Any],
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    audit_id: uuid.UUID,
) -> tuple[dict[str, Any] | None, ResultHandle | None, Literal["unavailable"] | None]:
    """Run the reducer over a cleaned terminal-error envelope.

    Returns the inline envelope, the handle and the delivery: the envelope
    itself when it is small, the bounded summary with the failure fields
    copied over it (#3813) when the reducer minted a handle, and ``None`` /
    ``"unavailable"`` when the reducer failed.
    """
    try:
        summary, handle = await default_reducer().reduce(
            full_envelope,
            descriptor.response_schema,
            _build_reducer_context(
                op_id=op_id,
                descriptor=descriptor,
                operator=operator,
                target=target,
                audit_id=audit_id,
            ),
        )
    except Exception as exc:
        _log.warning(
            "result_delivery_unavailable",
            op_id=op_id,
            audit_id=str(audit_id),
            exception_class=type(exc).__name__,
        )
        return None, None, "unavailable"
    if handle is None:
        return full_envelope, None, None
    envelope = dict(summary) if isinstance(summary, dict) else {"value": summary}
    envelope.update(_terminal_error_inline_fields(full_envelope))
    return envelope, handle, None


async def _reduce_and_audit_composite_error(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    redaction: RedactionMiddlewareResult,
    started: float,
    error_code: str,
    secret_view: SecretView = "hidden",
) -> OperationResult:
    """Reduce a composite terminal-error envelope, audit it as ``error``, return it.

    #4223: the error arm used to hand the redacted envelope to the caller
    verbatim, so only success payloads went through the result reducer. A
    refusal that lists many candidates (``folder.create``'s
    ``ambiguous_parent`` on a vCenter with hundreds of same-named folders)
    then shipped the whole list inline with no handle — the postulate-6 limit
    on inline lists applies to failures too. The envelope now takes the same
    reducer path as a success payload: a small envelope passes through
    unchanged, an oversized one comes back as the bounded summary with the
    full envelope behind a result handle (a document record, #3633).

    When the reducer hands out a handle, the failure fields are copied over its
    summary (#3813): ``status`` and ``summary`` verbatim, and a bounded view of
    ``issues``
    (:func:`~meho_backplane.operations._dispatch.terminal_error._bounded_issues`)
    with ``issues_total``. So the caller always sees why the call failed
    without a drill-in, and the inline result
    stays small however many issues the handler returned. The full list is in
    the stored result (as the handle's rows when ``issues`` is the envelope's
    one list, or as the whole document otherwise) and in the audit row's raw
    payload.

    The ``error_code`` and the ``"<sentinel>: <message>"`` line are read from
    the **full** envelope before the reduce, so they never depend on what the
    summary kept. A reducer failure keeps the operation an error and drops the
    inline envelope (``delivery="unavailable"``) instead of leaking it; the
    audit row still records the raw payload and the redaction manifest.

    #5031: the full error cleanup (the secret-field walk, then the pinned
    Tier-1 default policy) runs over the envelope **before** the reduce, the
    same cleanup every error result gets in :func:`_audit_error_and_return`.
    ``redaction.redacted`` went through the operator's policy only, and a
    shadow-mode policy leaves a ``Bearer`` token in place; the reducer would
    then store that token behind the handle, where the later cleanup of the
    inline result cannot reach it. The cleanup runs inside
    :func:`_protect_secret_values`, so the stored ``raw_payload`` holds a
    fingerprint for every value the cleanup hides as well. If the cleanup
    fails, the envelope is withheld like a reducer failure, the ``error`` line
    is the code alone, and the stored copy is one fingerprint of the whole
    envelope.
    """
    serialised_manifest = manifest_to_audit_payload(redaction.manifest)
    envelope: dict[str, Any] | None
    handle: ResultHandle | None = None
    delivery: Literal["complete", "partial", "unavailable"] | None = None
    try:
        redaction = await _protect_secret_values(
            redaction, op_id=op_id, secret_view=secret_view, error_cleanup=True
        )
    except Exception as exc:
        _log.warning(
            "result_delivery_unavailable",
            op_id=op_id,
            audit_id=str(audit_id),
            exception_class=type(exc).__name__,
            reason="error_redaction_failed",
        )
        error_summary = error_code
        remediation = None
        envelope, delivery = None, "unavailable"
        redaction = redaction.model_copy(update={"raw": fingerprint_value(redaction.raw)})
    else:
        full_envelope: dict[str, Any] = redaction.redacted
        error_summary = _composite_error_summary(error_code, full_envelope)
        remediation = _composite_error_guidance(descriptor, full_envelope)
        envelope, handle, delivery = await _reduce_composite_error_envelope(
            full_envelope,
            op_id=op_id,
            descriptor=descriptor,
            operator=operator,
            target=target,
            audit_id=audit_id,
        )
    duration_ms = _elapsed_ms(started)
    return await _audit_error_and_return(
        result_composite_terminal_error(
            op_id,
            error_code=error_code,
            envelope=envelope,
            error_summary=error_summary,
            duration_ms=duration_ms,
            handle=handle,
            delivery=delivery,
            remediation=remediation,
        ),
        audit_id=audit_id,
        operator=operator,
        descriptor=descriptor,
        target=target,
        params=params,
        params_hash=params_hash,
        duration_ms=duration_ms,
        raw_payload=redaction.raw,
        redaction_manifest=serialised_manifest,
        redaction_policy_id=redaction.policy_id,
        handle_metadata=_handle_metadata_for_audit(handle),
    )


async def _reduce_and_audit_success(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    redaction: RedactionMiddlewareResult,
    started: float,
) -> OperationResult:
    """Run the reducer on the redacted payload, write the success-path
    audit row, and wrap the reduced summary into the final
    :class:`OperationResult`. Extracted from :func:`_execute_and_audit`
    so the orchestrator stays under the code-quality function-size cap
    and the redaction/reduce/audit ordering stays the only thing this
    helper expresses. Secret values are already hidden by
    :func:`_protect_secret_values`."""
    serialised_manifest = manifest_to_audit_payload(redaction.manifest)
    reduced = await _reduce_or_error(
        op_id=op_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        params=params,
        params_hash=params_hash,
        audit_id=audit_id,
        raw=redaction.redacted,
        started=started,
        raw_payload_for_audit=redaction.raw,
        redaction_manifest_for_audit=serialised_manifest,
        redaction_policy_id=redaction.policy_id,
    )
    if isinstance(reduced, OperationResult):
        return reduced
    summary, handle = reduced
    duration_ms = _elapsed_ms(started)
    try:
        receipt = await audit_safe(
            audit_id=audit_id,
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status="ok",
            duration_ms=duration_ms,
            raw_payload=redaction.raw,
            redaction_manifest=serialised_manifest,
            redaction_policy_id=redaction.policy_id,
            handle_metadata=_handle_metadata_for_audit(handle),
            require_audit=True,
        )
    except AuditCommitError:
        # The handler already ran, but the durable DISPATCH row -- the only
        # record carrying raw_payload, redaction_manifest, target_id and
        # agent_session_id -- did not commit. That row is a precondition of
        # a successful return for every op, read or write (postulate 7 /
        # v0.1-spec §6). The outcome is uncertain and must not be retried.
        return result_audit_commit_failed(op_id, duration_ms)
    # The two write checks below use the class the audit row above stores,
    # except for a stored ``credential_read`` on an op that also changes
    # something: it keeps the write notes (``write_note_op_class``).
    op_class = write_note_op_class(descriptor)
    activity_advisory = await build_target_activity_advisory(
        operator,
        op_class=op_class,
        target_name=getattr(target, "name", None),
    )
    # Second extras fragment beside #2550: the checks-alert advisory
    # (#2718) applies to ALL op classes (its builder documents why) and
    # is deduped per (caller, dashboard, state); distinct keys, so a
    # plain merge can never clobber either fragment.
    checks_advisory = await build_checks_alert_advisory(operator)
    # Third extras fragment (#3133): the reflex advisory nudges an agent
    # session toward read-before-act / announce-before-mutate discipline,
    # deduped per (session, heuristic). Distinct key again -- the merge
    # stays a clobber-free union of the three fragments.
    reflex_advisory = await build_reflex_advisory(
        operator,
        op_class=op_class,
        target_name=getattr(target, "name", None),
    )
    return wrap_ok_result(
        op_id,
        summary,
        duration_ms,
        handle,
        extras={**activity_advisory, **checks_advisory, **reflex_advisory},
        audit_id=receipt,
    )


def _handle_metadata_for_audit(handle: ResultHandle | None) -> dict[str, Any] | None:
    """Build the audit-payload hoist dict for a reducer's ``ResultHandle``.

    G0.15-T8 (#1219). Returns the ``handle_id`` (canonical UUID string),
    ``total_rows`` (int), and ``sample_rows_returned`` (int) the audit
    writer hoists into ``audit_log.payload``. ``None`` when the reducer
    did not materialize -- a pass-through reduce leaves the audit row's
    handle keys absent, which is the right signal for downstream
    consumers (audit-replay G8.2, the audit-query API) that "the
    operator/agent saw the full payload inline; no handle was minted".

    Pulled into a dispatcher helper rather than the reducer so the
    reducer stays decoupled from the audit-write contract (the
    :class:`~meho_backplane.operations.reducer.Reducer` Protocol does
    not surface audit metadata, and the dispatcher already owns the
    redact-reduce-audit ordering).
    """
    if handle is None:
        return None
    sample_count = len(handle.sample_rows) if handle.sample_rows is not None else 0
    return {
        "handle_id": str(handle.handle_id),
        "total_rows": handle.total_rows,
        "sample_rows_returned": sample_count,
    }


async def _unavailable_delivery_result(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    duration_ms: float,
    raw_payload: Any | None,
    redaction_manifest: list[dict[str, Any]] | None,
    redaction_policy_id: str | None,
) -> OperationResult:
    """Record a completed handler whose response could not be shaped.

    The handler already returned successfully. A reducer failure must not invite a
    retry, particularly for a mutation, so the result says ``retry=False``. The
    audit row must commit; when it does not, the caller gets
    :func:`result_audit_commit_failed` instead of ``status="ok"``.
    """
    try:
        receipt = await audit_safe(
            audit_id=audit_id,
            event_class=AuditEventClass.OPERATION_EXECUTION,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status="ok",
            duration_ms=duration_ms,
            raw_payload=raw_payload,
            redaction_manifest=redaction_manifest,
            redaction_policy_id=redaction_policy_id,
            require_audit=True,
        )
    except AuditCommitError:
        return result_audit_commit_failed(op_id, duration_ms)
    return OperationResult(
        status="ok",
        op_id=op_id,
        duration_ms=duration_ms,
        audit_id=receipt,
        delivery="unavailable",
        extras={
            "retry": False,
            "remediation": (
                "Operation already executed; inspect its audit record when an audit_id is present, "
                "or inspect operation status. Do not re-invoke it."
            ),
        },
    )


async def _reduce_or_error(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    raw: Any,
    started: float,
    raw_payload_for_audit: Any | None = None,
    redaction_manifest_for_audit: list[dict[str, Any]] | None = None,
    redaction_policy_id: str | None = None,
) -> tuple[Any, ResultHandle | None] | OperationResult:
    """Run the reducer; return ``(summary, handle)`` or completed-delivery state.

    The dispatcher's module docstring contracts "never raises". The
    :class:`~meho_backplane.operations.reducer.PassThroughReducer` shim can't
    raise, but the production
    :class:`~meho_backplane.operations.jsonflux_reducer.JsonFluxReducer`
    (and other swappable reducers — DuckDB materialization, future MinIO/S3
    I/O, schema validation) can. Any reducer exception is
    converted into an ``ok`` result with unavailable delivery because the handler
    already completed. The audit row keeps the governed diagnostics while the caller
    receives only stable remediation, never exception text.

    *raw_payload_for_audit* / *redaction_manifest_for_audit* /
    *redaction_policy_id* carry the connector-boundary redaction
    artefacts through to the error-path audit row (G11.4-T2 #1071):
    even when the reducer fails, the audit trail still records the
    raw payload + manifest from the (successful) redaction step so
    a debugger has the same pre-redaction evidence available as on
    the success path.
    """
    reducer_context = _build_reducer_context(
        op_id=op_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        audit_id=audit_id,
    )
    # #4117: the sensor runner asks for the full redacted payload beside the
    # shortened result. Filled before the reduce so a reducer failure still
    # leaves the capture usable; every other caller leaves the var unset.
    capture = full_result_capture_var.get()
    if capture is not None:
        capture.payload = raw
        capture.captured = True
    try:
        return await default_reducer().reduce(
            raw,
            descriptor.response_schema,
            reducer_context,
        )
    except Exception as exc:
        _log.warning(
            "result_delivery_unavailable",
            op_id=op_id,
            audit_id=str(audit_id),
            exception_class=type(exc).__name__,
        )
        return await _unavailable_delivery_result(
            op_id=op_id,
            descriptor=descriptor,
            operator=operator,
            target=target,
            params=params,
            params_hash=params_hash,
            audit_id=audit_id,
            duration_ms=_elapsed_ms(started),
            raw_payload=raw_payload_for_audit,
            redaction_manifest=redaction_manifest_for_audit,
            redaction_policy_id=redaction_policy_id,
        )


def _build_reducer_context(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    audit_id: uuid.UUID,
) -> dict[str, Any]:
    """The per-dispatch context dict handed to the result reducer.

    Shared by the success path (:func:`_reduce_or_error`) and the composite
    terminal-error arm (:func:`_reduce_and_audit_composite_error`, #4223) so
    both reduce under the same owner, tenant and author hints.
    """
    reducer_context: dict[str, Any] = {
        "op_id": op_id,
        # #3548: an approval resume runs under the approver but binds the
        # parking principal as the handle owner, so the parker can read it.
        "operator_sub": handle_owner_sub_var.get() or operator.sub,
        "audit_id": str(audit_id),
        "source_kind": descriptor.source_kind,
        # The class of the row that runs. The reducer reads it to decide whether
        # the answer may hold a secret (``jsonflux_reducer._is_credential_class``).
        "op_class": descriptor_op_class(descriptor),
    }
    # A reveal's answer holds secret values: the reducer keeps no copy of it. So
    # does the answer of an ingested operation whose row stores
    # ``credential_mint`` (a connector floor set it): it holds a new credential.
    if (
        reveal_secret_var.get() is True
        or getattr(descriptor, "op_class", None) == "credential_mint"
    ):
        reducer_context[SECRET_REVEAL_CONTEXT_KEY] = True
    # G0.20-T7 (#1507): carry the operator's tenant id so the reducer can
    # spill the full materialized set into the tenant-scoped
    # :class:`~meho_backplane.connectors.result_handle_store.ResultHandleStore`
    # keyed by ``(tenant_id, handle_id)``. ``None`` only on operators
    # without a tenant (never on a real dispatch); the reducer then skips
    # the spill and the handle's drill-in surface stays unavailable.
    if operator.tenant_id is not None:
        reducer_context["tenant_id"] = str(operator.tenant_id)
    target_id = getattr(target, "id", None)
    if target_id is not None:
        reducer_context["target_id"] = str(target_id)
    # G0.15-T8 (#1219): forward the op's pagination hint (when the
    # connector author registered one via ``llm_instructions``) into
    # the reducer context so :class:`JsonFluxReducer` can emit the
    # ``fetch_more.native_pagination`` envelope verbatim. ``None`` on
    # ops without a hint -- the reducer falls back to
    # ``available=False`` with a curated rationale. Pulled here (vs.
    # in the reducer) so the reducer stays decoupled from
    # :class:`EndpointDescriptor`'s shape.
    pagination_hint = _pagination_hint_from_descriptor(descriptor)
    if pagination_hint is not None:
        reducer_context["pagination_hint"] = pagination_hint
    # G0.19-T1 (#1479): forward the op's result-ordering hint (when the
    # connector author registered one via ``llm_instructions``) so the
    # reducer samples the *most-recent* rows of a chronologically-ordered
    # collection (``k8s.logs``) instead of the oldest. ``None`` on ops
    # without a hint -- the reducer keeps the head-first default. Pulled
    # here (vs. in the reducer) for the same decoupling reason as the
    # pagination hint: the reducer stays free of :class:`EndpointDescriptor`.
    result_ordering = _result_ordering_from_descriptor(descriptor)
    if result_ordering is not None:
        reducer_context["result_ordering"] = result_ordering
    # #3084: forward the op's preserved-scalar hint (when the connector
    # author registered one via ``llm_instructions``) so the reducer copies
    # the listed scalar siblings (a validation/task id, execution status)
    # into the inline summary instead of swallowing them with the rest of
    # the dict envelope. ``None`` on ops without a hint -- the reducer then
    # applies its bounded default scalar rule (#3633), except for
    # credential-class ops, which keep only the bookkeeping. Pulled here (vs. in the reducer)
    # for the same decoupling reason as the two hints above.
    result_scalars = _result_scalars_from_descriptor(descriptor)
    if result_scalars is not None:
        reducer_context["result_scalars"] = result_scalars
    result_objects = _result_objects_from_descriptor(descriptor)
    if result_objects is not None:
        reducer_context["result_objects"] = result_objects
    # #3122: forward the op's row-digest hint (when the connector author
    # registered one via ``llm_instructions``) so the reducer reduces the
    # named collection even in the presence of a sibling array and writes the
    # per-state counts / in-progress names / failed-rows digest inline.
    # ``None`` on ops without a hint -- the reducer detects the collection
    # heuristically and writes no digest. Pulled here (vs. in the reducer) for
    # the same decoupling reason as the three hints above.
    result_digest = _result_digest_from_descriptor(descriptor)
    if result_digest is not None:
        reducer_context["result_digest"] = result_digest
    result_document = _result_document_from_descriptor(descriptor)
    if result_document is not None:
        reducer_context["result_document"] = result_document
    result_handle = _result_handle_from_descriptor(descriptor)
    if result_handle is not None:
        reducer_context["result_handle"] = result_handle
    # The fields a connector keeps in every shortened answer. They do not come
    # from ``llm_instructions``: an admin can edit those, and the operation
    # detail shows them.
    kept = required_fields(descriptor.product)
    if kept:
        reducer_context[REQUIRED_FIELDS_CONTEXT_KEY] = kept
    return reducer_context
