# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``dispatch()`` -- the single entry point every operation flows through.

G0.6-T5 (#396) of Initiative #388. Every ``call_operation`` meta-tool,
every CLI alias verb, and every composite-handler-internal sub-call
routes through :func:`dispatch`. The function orchestrates the eight
phases the parent Initiative names:

1. Parse ``connector_id`` -> ``(product, version, impl_id)``
   (:func:`~meho_backplane.operations._lookup.parse_connector_id`).
2. Look up :class:`EndpointDescriptor` by the natural key
   (:func:`~meho_backplane.operations._lookup.lookup_descriptor`).
   Unknown -> structured ``unknown_op`` (or ``unknown_connector``) error.
3. For an ingested op whose catalog opts into a target check, the
   catalog must accept the target, or a sibling catalog of the same
   implementation that does must have the same op enabled; the dispatch
   then runs on that sibling
   (:mod:`meho_backplane.operations._catalog_guard`, #3600). Otherwise ->
   structured ``unqualified_target_version`` error. A composite op gets
   the same error when its connector states a target version range for
   composites and the target is outside it
   (:mod:`meho_backplane.operations._composite_version_guard`). Then validate
   ``params`` against the chosen ``descriptor.parameter_schema`` via
   :class:`Draft202012Validator` (JSON Schema 2020-12, OpenAPI 3.1
   compatible) -- :func:`~meho_backplane.operations._validate.validate_params`.
   Invalid -> structured ``invalid_params`` error. So for a guarded op a
   target the catalogs cannot serve is reported before bad params.
   Then check that the audit row of the call can be stored
   (:func:`~meho_backplane.operations.audit_row_precheck.audit_row_problem`,
   values only, no database statement). A row that can never be stored ->
   structured ``audit_row_invalid`` error naming the field; nothing is sent
   to the target and no approval request is made.
4. Policy gate (G11.2-T3 + T4;
   :func:`~meho_backplane.operations._validate.policy_gate`). **Agent**
   principals resolve a three-state
   :class:`~meho_backplane.db.models.PermissionVerdict` via the
   per-(principal, op, target) permission model. A **person** follows the
   rule for how the call arrived (#3980): in the web interface ``safe``
   and ``caution`` run at once; with a token only ``safe`` does. A
   **service** principal keeps its standing-grant rule. Branches:
   ``auto-execute`` proceeds; ``needs-approval`` ->
   :func:`~meho_backplane.operations.approval_queue.create_pending_request`
   writes a durable :class:`~meho_backplane.db.models.ApprovalRequest`
   row and returns an ``awaiting_approval`` result (G11.2-T4 #817);
   ``deny`` -> ``denied`` result. Any other verdict fails closed.
5. Resolve the connector class via
   :func:`~meho_backplane.connectors.resolver.resolve_connector` and
   instantiate it (cached at module level). Resolver miss ->
   structured ``no_connector`` error.
6. Branch on ``descriptor.source_kind`` -- ``ingested`` / ``typed`` /
   ``composite``. See :mod:`meho_backplane.operations._branches`.
7. **Connector-boundary redaction** (G11.4-T2 #1071) -- the raw
   response is captured, the
   :func:`~meho_backplane.redaction.middleware.apply_connector_boundary_redaction`
   helper resolves a per-(connector_id, tenant, op)
   :class:`~meho_backplane.redaction.policy.RedactionPolicy` (falling
   through to the conservative default-safe policy when no override
   is registered) and runs the
   :mod:`~meho_backplane.redaction.engine`. The caller / LLM only ever
   sees the redacted view; the raw payload + the engine's manifest
   land on the audit row (migration ``0030``).
8. JSONFlux-wrap the **redacted** response via the :class:`Reducer`
   (production default is
   :class:`~meho_backplane.operations.jsonflux_reducer.JsonFluxReducer`,
   installed at startup; the import-time default is the
   :class:`~meho_backplane.operations.reducer.PassThroughReducer` shim).
9. Write the audit row synchronously (no Broadcast event, #3758)
   (:func:`~meho_backplane.operations._audit.audit_safe`).
   The audit row carries the raw payload, the redaction manifest, and
   the resolved policy id.
10. Return the :class:`OperationResult`.

The dispatch function is async; safe to call from FastAPI routes, MCP
tool handlers, and from composite handlers (recursive).

Error contract
==============

The dispatcher never raises; it always returns an :class:`OperationResult`.
:mod:`meho_backplane.operations._dispatch` lists every error code and the
fields it carries.

Why "always return, never raise"
================================

Two distinct dispatch surfaces consume this function:

* HTTP routes via FastAPI -- a raised exception turns into a 500 via
  the chassis exception handler. Useful for genuine programming bugs
  (the dispatcher tries to import a handler from a deleted module),
  not for user-input errors (bad params, unknown op-id).
* MCP tool handlers, CLI verbs, and recursive composite calls -- the
  caller wants a structured result it can render to the operator; a
  raised exception across the MCP JSON-RPC boundary turns into a
  generic 500 with no diagnostic surface.

Returning a structured :class:`OperationResult` for every operator-
visible failure mode keeps the contract uniform across the three call
sites; genuine programming bugs (DB connection drops, audit insert
failures) are caught + logged via
:func:`~meho_backplane.operations._audit.audit_safe`'s
exception swallow, never crashing the dispatcher.

References
==========

* Parent Initiative -- #388 G0.6 (work item 5, "the heart of the substrate").
* Prerequisites -- #392 (tables + ORM), #393 (resolver), #394 (ABC
  metadata), #395 (typed-op registration helper).
* Audit row schema -- :class:`~meho_backplane.db.models.AuditLog`
  (extended in #351 with ``target_id``).
* Broadcast event schema -- :class:`~meho_backplane.broadcast.events.BroadcastEvent`.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from meho_backplane.auth.caller_record import apply_caller_block, caller_columns
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockUnavailableError
from meho_backplane.auth.secret_read_as import track_secret_read_as
from meho_backplane.connectors import OperationResult
from meho_backplane.operations._audit import (
    parent_audit_id_var,
    policy_decision_var,
    policy_rule_var,
    restore_audit_extras,
    reveal_secret_var,
    snapshot_audit_extras,
)
from meho_backplane.operations._dispatch.approval_card import _build_proposed_effect  # noqa: F401
from meho_backplane.operations._dispatch.audit_rows import (
    _refuse_reveal,
)
from meho_backplane.operations._dispatch.call_checks import (
    _audited_stop,
    new_call_refusal,
    stop_before_gate,
)
from meho_backplane.operations._dispatch.connector_step import (
    refuse_changed_target,
    resolve_connector,
)
from meho_backplane.operations._dispatch.descriptor_hints import (  # noqa: F401
    _pagination_hint_from_descriptor,
    _result_digest_from_descriptor,
    _result_document_from_descriptor,
    _result_handle_from_descriptor,
    _result_objects_from_descriptor,
    _result_ordering_from_descriptor,
    _result_scalars_from_descriptor,
)
from meho_backplane.operations._dispatch.find_operation import (
    descriptor_requires_target,
    find_operation,
)
from meho_backplane.operations._dispatch.park_call import (
    HANDOFF_KEY_MISSING_REASON,
)
from meho_backplane.operations._dispatch.policy_step import block_list_unreadable, decide_call
from meho_backplane.operations._dispatch.redact_answer import _secret_view
from meho_backplane.operations._dispatch.run_operation import _execute_and_audit
from meho_backplane.operations._dispatch.terminal_error import (  # noqa: F401
    _composite_error_guidance,
    _composite_error_summary,
    _composite_terminal_error_code,
    _terminal_error_inline_fields,
)
from meho_backplane.operations._handler_resolve import (
    import_handler,
    reset_connector_instance_cache,
    reset_handler_cache,
)
from meho_backplane.operations._pre_policy_audit import (
    audit_pre_policy_refusal,
)
from meho_backplane.operations._principal_block_gate import (
    refuse_step_if_blocked,
)
from meho_backplane.operations._secret_values import (
    hides_secret_values,
    split_reveal_secret,
)
from meho_backplane.operations._validate import (
    compute_audit_params_hash,
    compute_params_hash,
)
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    CompositeRecursionLimitExceeded,
    DispatchChild,
    approved_run_var,
    composite_depth_var,
)
from meho_backplane.operations.dispatch_limits import release_dispatch_slot
from meho_backplane.operations.op_class_of import (
    is_audit_query_op,
)
from meho_backplane.operations.reducer import PassThroughReducer, Reducer
from meho_backplane.operations.reveal_console_only import may_return_secret_values
from meho_backplane.operations.shutdown_drain import track_operation
from meho_backplane.targets.caller_view import binds_caller_view

_log = structlog.get_logger(__name__)

__all__ = [
    "HANDOFF_KEY_MISSING_REASON",
    "CompositeRecursionLimitExceeded",
    "DispatchChild",
    "Dispatcher",
    "compute_params_hash",
    "descriptor_requires_target",
    "dispatch",
    "import_handler",
    "parent_audit_id_var",
    "reset_dispatcher_caches",
    "set_default_reducer",
]

# Module-level default reducer instance. T6 (#397) will swap in the
# real reducer via :func:`set_default_reducer` (or replace the module
# outright); T5 wires a pass-through so the dispatcher's reducer
# invocation point is exercised end-to-end today.
_DEFAULT_REDUCER: Reducer = PassThroughReducer()


def set_default_reducer(reducer: Reducer) -> None:
    """Replace the module-level default reducer.

    T6 ships the per-op reducer selection logic; this hook lets the
    integration test in T6 install a real reducer without monkeypatching
    the dispatcher import. Production callers leave the default alone.
    """
    global _DEFAULT_REDUCER
    _DEFAULT_REDUCER = reducer


def reset_dispatcher_caches() -> None:
    """Empty the handler-ref + connector-instance caches.

    Test-only -- production code relies on the lifetime caching to
    amortise the importlib walk and the connector instantiation cost.
    Tests that re-register handlers or swap connector classes between
    test functions call this to start each test from a clean slate.
    """
    reset_handler_cache()
    reset_connector_instance_cache()


#: Type alias for the dispatcher callable a composite handler receives.
#: Composite handlers take ``(operator, target, params, dispatch)``; the
#: ``dispatch`` argument is annotated with this alias so static type
#: checkers see the same signature as :func:`dispatch` itself without
#: forcing handlers to import the function for typing alone.
type Dispatcher = Callable[..., Awaitable[OperationResult]]


@binds_caller_view
# code-quality-allow: 8-phase orchestrator -- phases stay linear so the
# 8-numbered-steps contract in the module docstring stays grep-visible;
# splitting would scatter structured-error returns + obscure never-raises.
async def dispatch(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    _approved: bool = False,
    preview_hash: str | None = None,
    idempotency_key: str | None = None,
    console_value_page: bool = False,
) -> OperationResult:
    """Single entry point for every MEHO operation.

    See the module docstring for the full algorithm + error contract.
    The function never raises; every operator-visible failure mode
    returns a structured :class:`OperationResult`.

    ``preview_hash`` is the caller-presented preview-result-hash binding
    for the ``destructive`` tier (#3197): the hash a prior
    ``preview_operation`` of the identical ``(connector_id, op_id, target,
    params)`` returned. It is consulted **only** when the op is
    ``safety_level='destructive'`` and the policy gate routes the call to
    ``needs-approval`` — the park is refused fail-closed unless it matches
    the server-recomputed preview hash (see :func:`_destructive_binding_refusal`).
    ``None`` (the default) for every non-destructive dispatch and on the
    ``_approved`` resume path (the binding was verified at park + approve).

    ``idempotency_key`` is an optional client-chosen retry key (#3486). It
    is consulted **only** when the call parks for approval: a retry of the
    identical call by the same principal returns the existing live
    approval request instead of a second one (see
    :func:`_handle_needs_approval`). Ignored on every other path.

    ``_approved`` is an **internal** flag set only by the approval-queue
    resume path (:mod:`meho_backplane.api.v1.approvals`) after a human
    operator has explicitly approved a parked ``needs-approval`` request.
    The policy gate (Step 4) does not ask for the approval again — running
    the full gate would re-queue the call (a
    human/service principal now routes ``requires_approval`` to
    ``needs-approval`` per G11.7-T1 #1401; an agent re-hits the same
    floor), so the approved op would loop back into the queue and never
    execute. The run still checks again what can change while the call
    waits (:mod:`.approved_run_rights`). It is not part of the public
    agent/MCP/CLI surface; the gate is the only authorization path for an
    ordinary dispatch.

    While the pod stops (#5024, :mod:`.shutdown_drain`), a new top-level
    call is refused with ``meho_shutting_down`` before anything is sent.
    A step of a running multi-step operation and an approved run whose
    claim was already taken are not new work and go on. Every top-level
    call is kept in the list of running calls, so the stopping pod can wait
    for it and record it when it does not finish.

    A call of a person an admin blocked is refused before anything is sent
    (:mod:`._principal_block_gate`). Each step of a multi-step operation
    checks the block list again, so a block made while the operation runs
    stops its next step.

    ``console_value_page`` is ``True`` only when one of the three value
    pages of the web console sends the call
    (:mod:`.reveal_console_only`). A step of a multi-step operation never
    carries it.
    """
    # #6044: no policy rule until this call's own policy gate runs. A step
    # of a multi-step operation that is refused before its gate (wrong
    # target, bad params, rate limit) must not write the parent's rule on
    # its audit row. The reset puts the parent's rule back.
    rule_token = policy_rule_var.set(None)
    try:
        # Each call notes only the secret reads it made itself, from its first
        # check on, so a refusal row of a step never takes the parent's value.
        with track_secret_read_as():
            if composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
                # A step of a multi-step operation: the person may be blocked
                # since the operation started, so each step checks again, with
                # the person who asked when an approver runs it.
                blocked_step = await refuse_step_if_blocked(op_id, operator)
                if blocked_step is not None:
                    _log.info(
                        "dispatch_step_refused_principal_blocked",
                        op_id=op_id,
                        operator_sub=operator.sub,
                    )
                    return await audit_pre_policy_refusal(
                        blocked_step,
                        operator=operator,
                        connector_id=connector_id,
                        op_id=op_id,
                        target=target,
                        approved=_approved,
                    )
                return await _dispatch_now(
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    params=params,
                    _approved=_approved,
                    preview_hash=preview_hash,
                    idempotency_key=idempotency_key,
                )
            not_started = await new_call_refusal(op_id, operator, approved=_approved)
            if not_started is not None:
                return await audit_pre_policy_refusal(
                    not_started,
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    approved=_approved,
                )
            caller_payload: dict[str, Any] = {}
            audit_query = is_audit_query_op(op_id)
            apply_caller_block(caller_payload, operator, audit_query=audit_query)
            async with track_operation(
                op_id=op_id,
                connector_id=connector_id,
                operator_sub=operator.sub,
                tenant_id=operator.tenant_id,
                approved_run=_approved,
                caller=caller_columns(operator),
                caller_payload=caller_payload,
                audit_query=audit_query,
            ):
                return await _dispatch_now(
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    params=params,
                    _approved=_approved,
                    preview_hash=preview_hash,
                    idempotency_key=idempotency_key,
                    console_value_page=console_value_page,
                )
    finally:
        policy_rule_var.reset(rule_token)


async def _dispatch_now(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    _approved: bool = False,
    preview_hash: str | None = None,
    idempotency_key: str | None = None,
    console_value_page: bool = False,
) -> OperationResult:
    """Run one operation call through its phases: the body of :func:`dispatch`.

    Each phase returns the answer of a call it stops, already audited, or
    lets the call go on.
    """
    started = time.monotonic()
    # ``reveal_secret`` is a MEHO dispatch control, not a connector op param.
    # Strip it before hashing / schema validation / handler forwarding: every
    # answer hides its secret-named fields by default, and a secret read (a
    # ``credential_read`` op, or an op of ``_secret_values._VALUE_HIDING_OPS``)
    # hides every value. Getting the values back needs this explicit opt-in
    # from a console value page (stamped on the audit row; every other such
    # call is refused: an agent's with ``agent_reveal_refused``, the rest with
    # ``reveal_console_only``). Stripping keeps the flag off the op's
    # ``additionalProperties: false`` schema, out of the handler's params,
    # and out of ``params_hash`` -- so a hidden answer and its reveal share
    # one hash (the reveal choice is recorded separately on the audit row,
    # and a call that waits for approval keeps it on the approval request).
    params, reveal_secret = split_reveal_secret(params, op_id)

    # --- Phase 1: the operation, its target, its params and the limits -----
    call = await find_operation(
        operator=operator,
        connector_id=connector_id,
        op_id=op_id,
        target=target,
        params=params,
        # The hash every audit row of this dispatch carries: keyed, with
        # secret-named values left out. A parked approval stores the full
        # approval hash instead (``_handle_needs_approval``).
        params_hash=compute_audit_params_hash(params),
        approved=_approved,
        started=started,
    )
    if isinstance(call, OperationResult):
        return call
    # One function, shared with the preview of a ``reveal_secret`` call. The
    # refusal of a reveal gets its row below, with the reveal choice bound.
    stop, slot_key = await stop_before_gate(
        operator=operator,
        descriptor=call.descriptor,
        op_id=op_id,
        params=params,
        params_hash=call.params_hash,
        started=started,
        reveal_refused=reveal_secret
        and not may_return_secret_values(operator, console_value_page=console_value_page),
        approved=_approved,
    )
    if stop is not None and stop.kind != "reveal":
        return await _audited_stop(
            stop,
            operator=operator,
            descriptor=call.descriptor,
            target=call.target,
            params=params,
            params_hash=call.params_hash,
            approved=_approved,
        )

    # #130: scope the policy-gate verdict to this dispatch so both audit
    # writers (the dispatch-row writer and the approval-queue writer) can
    # stamp ``audit_log.policy_decision`` off ``policy_decision_var`` without
    # threading it through every write call site. The phases below bind it to
    # the decided verdict. The token reset in the ``finally`` restores a
    # composite parent dispatch's verdict after a child ``dispatch`` rebinds
    # the var, and clears it for the next dispatch reusing this task.
    verdict_token = policy_decision_var.set(None)
    # Stamp the reveal choice on the audit row: on every secret read
    # (True/False = values / names only), and on any other operation only
    # when the caller asked for the values (True). Every other dispatch binds
    # ``None`` so the key stays absent. Same token/finally reset discipline
    # as ``policy_decision_var`` so a composite parent's value is restored
    # after a child dispatch rebinds it.
    secret_read = call.op_class == "credential_read" or hides_secret_values(op_id)
    reveal_token = reveal_secret_var.set(reveal_secret if (secret_read or reveal_secret) else None)
    # #3980: a person approved this run, so the internal steps of a
    # multi-step operation go ahead under that approval
    # (``composite.enforce_subop_policy``). A child dispatch inherits it and
    # reads it after its policy gate.
    approved_run_token = approved_run_var.set(True) if _approved else None
    # #5211: ``audit_*`` keys the handler binds belong to this dispatch's
    # row only; the ``finally`` puts the caller's keys back.
    audit_extras = snapshot_audit_extras()
    try:
        if stop is not None:
            return await _refuse_reveal(
                stop.result,
                operator=operator,
                descriptor=call.descriptor,
                target=call.target,
                params_hash=call.params_hash,
            )
        # --- Phases 2 and 3: the policy, and the wait for a person ---------
        answered = await decide_call(
            call,
            reveal_secret=reveal_secret,
            preview_hash=preview_hash,
            idempotency_key=idempotency_key,
        )
        if answered is not None:
            return answered
        # --- Phase 4: the connector, and a last look at the target ---------
        connector = await resolve_connector(call)
        if isinstance(connector, OperationResult):
            return connector
        changed = await refuse_changed_target(call, connector)
        if changed is not None:
            return changed
        # --- Phase 5: run, redact, reduce and audit ------------------------
        return await _execute_and_audit(
            op_id=op_id,
            connector_id=call.connector_id,
            descriptor=call.descriptor,
            connector_instance=connector,
            operator=operator,
            target=call.target,
            params=params,
            params_hash=call.params_hash,
            started=started,
            # The audit row stores fingerprints in place of the hidden values
            # either way.
            secret_view=_secret_view(
                operator,
                reveal_secret=reveal_secret,
                console_value_page=console_value_page,
                op_class=call.op_class,
            ),
        )
    except PrincipalBlockUnavailableError as unreadable:
        return await block_list_unreadable(call, unreadable)
    finally:
        policy_decision_var.reset(verdict_token)
        reveal_secret_var.reset(reveal_token)
        if approved_run_token is not None:
            approved_run_var.reset(approved_run_token)
        restore_audit_extras(audit_extras)
        # #3500: release the concurrency slot (no-op when none was taken --
        # the disabled / non-top-level / approved paths). Best-effort: a
        # release hiccup must not turn a decided result into an exception,
        # and the slot's safety TTL is the backstop if the DECR never lands.
        try:
            await release_dispatch_slot(slot_key)
        except Exception:
            _log.exception(
                "dispatch_slot_release_failed",
                op_id=op_id,
                operator_sub=operator.sub,
            )
