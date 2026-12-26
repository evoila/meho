# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The checks of a call right before the policy gate. A preview runs the same ones.

They run in this order: a blocked login or a pod that stops, the params, an
audit row that cannot be stored, the rate limits, and a secret reveal that
does not come from a console value page. Nothing is sent to the target.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, Literal, NamedTuple

import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block_agents import acting_agent_name
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._audit import (
    audit_rejection_safe,
    policy_decision_var,
    with_audit_receipt,
)
from meho_backplane.operations._dispatch.audit_rows import _audit_error_and_return, _elapsed_ms
from meho_backplane.operations._errors import (
    result_audit_row_invalid,
    result_denied,
    result_invalid_op_schema,
    result_invalid_params,
    result_rate_limited,
)
from meho_backplane.operations._pre_policy_audit import audit_pre_policy_refusal
from meho_backplane.operations._principal_block_gate import refuse_if_principal_blocked
from meho_backplane.operations._validate import (
    InvalidOpSchemaError,
    ingested_schema_for_validation,
    params_errors,
    validate_params,
)
from meho_backplane.operations.audit_row_precheck import audit_row_problem
from meho_backplane.operations.composite import COMPOSITE_DEPTH_TOP_LEVEL, composite_depth_var
from meho_backplane.operations.composite_steps import earlier_run_sent_a_request
from meho_backplane.operations.dispatch_limits import (
    acquire_dispatch_slot,
    check_dispatch_rate_limit,
    dispatch_slots_retry_after,
    resolve_dispatch_concurrency_cap,
    resolve_dispatch_rate_limit,
)
from meho_backplane.operations.reveal_console_only import reveal_refusal
from meho_backplane.operations.shutdown_drain import is_draining, shutting_down_result
from meho_backplane.operations.switch_params import schema_for_checks
from meho_backplane.settings import get_settings

_log = structlog.get_logger(__name__)

#: After this time the shared Valkey frees a caller's running-call slot by
#: itself. A finished call frees its slot at once; this is only for a copy
#: of MEHO that crashed. One hour, so a long call does not lose its slot.
SLOT_TTL_SECONDS: Final = 3600


def _params_error(
    descriptor: EndpointDescriptor,
    op_id: str,
    params: dict[str, Any],
    started: float,
) -> OperationResult | None:
    """Validate *params* against the descriptor's schema; ``None`` when they pass.

    #293 (security review S05): for an ingested (generic-connector) op,
    validate against a schema that forbids undeclared params. Freshly
    ingested descriptors already carry ``additionalProperties: false``
    (openapi._build_parameter_schema); this backstop applies the same
    clause to descriptors ingested before that fix, so an undeclared
    param is rejected as ``invalid_params`` here rather than defaulting
    onto the vendor query string in ``_split_ingested_params``.
    """
    schema_to_validate = schema_for_checks(descriptor)
    if descriptor.source_kind == "ingested":
        schema_to_validate = ingested_schema_for_validation(schema_to_validate)
    try:
        validation_errors = validate_params(schema_to_validate, params)
    except InvalidOpSchemaError as exc:
        # #3095: the stored schema itself is broken (dangling $ref) --
        # the descriptor is at fault, not the caller. Structured error
        # instead of letting PointerToNowhere escape as a 500.
        return result_invalid_op_schema(op_id, exc.missing_ref, _elapsed_ms(started))
    # The op's own params check (``register_params_check``): a problem the
    # schema cannot say, refused here, before the policy gate can park the
    # call with its params in the approval queue.
    problems = params_errors(op_id, params, validation_errors)
    if problems:
        return result_invalid_params(op_id, problems, _elapsed_ms(started))
    return None


async def new_call_refusal(
    op_id: str, operator: Operator, *, approved: bool = False
) -> OperationResult | None:
    """The first two checks of a new top-level call: a blocked login, a pod that stops.

    The preview of a call that asks for ``reveal_secret`` runs them too.
    """
    blocked_result = await refuse_if_principal_blocked(
        op_id,
        operator.sub,
        operator.tenant_id,
        # After an approval: what the run that waited had sent.
        earlier_sent=earlier_run_sent_a_request(op_id),
        agent_name=acting_agent_name(operator),
    )
    if blocked_result is not None:
        _log.info("dispatch_refused_principal_blocked", op_id=op_id, operator_sub=operator.sub)
        return blocked_result
    if is_draining() and not approved:
        _log.info("dispatch_refused_shutting_down", op_id=op_id, operator_sub=operator.sub)
        return shutting_down_result(op_id)
    return None


class GateStop(NamedTuple):
    """The check that stops a call before the policy gate, and its answer."""

    kind: Literal["params", "audit_row", "rate", "concurrency", "reveal"]
    result: OperationResult


async def stop_before_gate(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    op_id: str,
    params: dict[str, Any],
    params_hash: str,
    started: float,
    reveal_refused: bool,
    approved: bool = False,
    preview: bool = False,
) -> tuple[GateStop | None, str | None]:
    """The checks of a call between the catalog choice and the policy gate.

    One function for the call and for the preview of a call that asks for
    ``reveal_secret``, so both give the same answer in the same order: wrong
    params, an audit row that cannot be stored, the per-minute limit, the
    limit on calls at the same time (#3500), and a reveal that does not come
    from a console value page (*reveal_refused*). Returns the first check
    that stops the call, and the key of the slot the call now holds (the
    caller releases it). Writes no audit row.

    The limits count top-level client requests only, not a step of a
    multi-step operation and not a run after an approval (*approved*), which
    was counted when it started to wait. A limit of 0 is off. A *preview*
    is counted as one request by the per-minute limit, as the call is. It
    takes no slot: it only reads the count of calls at the same time.
    """
    params_error = _params_error(descriptor, op_id, params, started)
    if params_error is not None:
        return GateStop("params", params_error), None
    # Every path (direct, a step, a run after approval, runbook, scheduler,
    # agent) comes through here: nothing is sent when the row cannot be stored.
    problem = audit_row_problem(operator=operator, descriptor=descriptor, params_hash=params_hash)
    if problem is not None:
        _log.warning("dispatch_refused_audit_row_invalid", op_id=op_id, field=problem.field)
        refused = result_audit_row_invalid(
            op_id, problem.field, problem.reason, _elapsed_ms(started)
        )
        return GateStop("audit_row", refused), None
    slot_key: str | None = None
    if composite_depth_var.get() == COMPOSITE_DEPTH_TOP_LEVEL and not approved:
        tenant_id, sub, settings = operator.tenant_id, operator.sub, get_settings()
        limit = resolve_dispatch_rate_limit(settings, tenant_id)
        retry = await check_dispatch_rate_limit(tenant_id, sub, limit)
        kind: Literal["rate", "concurrency"] = "rate"
        if retry is None:
            kind, limit = "concurrency", resolve_dispatch_concurrency_cap(settings, tenant_id)
            if preview:
                retry = await dispatch_slots_retry_after(tenant_id, sub, limit)
            else:
                retry, slot_key = await acquire_dispatch_slot(
                    tenant_id, sub, limit, SLOT_TTL_SECONDS
                )
        if retry is not None:
            limited = result_rate_limited(
                op_id,
                kind=kind,
                limit=limit,
                retry_after_seconds=retry,
                duration_ms=_elapsed_ms(started),
            )
            return GateStop(kind, limited), None
    if reveal_refused:
        code, text = reveal_refusal(operator)
        denied = result_denied(op_id, text, _elapsed_ms(started), reason_code=code)
        return GateStop("reveal", denied), slot_key
    return None, slot_key


async def _audited_stop(
    stop: GateStop,
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    approved: bool,
) -> OperationResult:
    """The answer of a call that :func:`stop_before_gate` stopped, with its audit row.

    A call over a limit gets a ``rate_limited`` row. Wrong params get a row
    only on a run that a person approved, with the approval as its decision.
    """
    result = stop.result
    if stop.kind in ("rate", "concurrency"):
        receipt = await audit_rejection_safe(
            audit_id=uuid.uuid4(),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
            result_status="rate_limited",
            duration_ms=result.duration_ms,
        )
        return with_audit_receipt(result, receipt)
    if stop.kind == "audit_row" or (stop.kind == "params" and not approved):
        conn_id = (
            f"{descriptor.impl_id}-{descriptor.version}"
            if descriptor.version
            else descriptor.impl_id
        )
        return await audit_pre_policy_refusal(
            result,
            operator=operator,
            connector_id=conn_id,
            op_id=descriptor.op_id,
            target=target,
            descriptor=descriptor,
            params_hash=params_hash,
            approved=approved,
        )
    if stop.kind != "params":
        return result
    decision_token = policy_decision_var.set(PermissionVerdict.NEEDS_APPROVAL.value)
    try:
        return await _audit_error_and_return(
            result,
            audit_id=uuid.uuid4(),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=result.duration_ms,
        )
    finally:
        policy_decision_var.reset(decision_token)
