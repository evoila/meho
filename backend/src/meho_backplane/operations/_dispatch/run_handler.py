# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Start the handler of an operation: ingested, typed or multi-step.

The login secrets of the call are removed from the raw answer here, before any
other code reads it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import raise_if_send_refused
from meho_backplane.auth.principal_block_run import mark_request_sent, raise_if_step_was_refused
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors.base import Connector
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._branches import (
    dispatch_composite,
    dispatch_ingested,
    dispatch_typed,
)
from meho_backplane.operations._composite_steps import recording_steps
from meho_backplane.operations._dispatch.terminal_error import _composite_terminal_error_code
from meho_backplane.operations._handler_resolve import import_handler, is_unbound_method
from meho_backplane.operations.composite import get_dispatch_child
from meho_backplane.redaction import normalize_for_audit
from meho_backplane.redaction.target_secrets import scrub_login_secrets


def _maybe_bind_method(
    handler: Callable[..., Awaitable[Any]],
    connector_instance: Connector | None,
) -> Callable[..., Awaitable[Any]]:
    """Bind *handler* against *connector_instance* when it's an unbound method.

    :func:`import_handler` walks the dotted path via :func:`getattr`,
    which returns the **unbound** function for class-attribute lookups.
    Bound-method handlers need to be rebound against the connector
    instance the resolver chose so the dispatched call hits the right
    transport. Module-level handlers are returned unchanged.
    """
    if connector_instance is None:
        return handler
    if not is_unbound_method(handler, type(connector_instance)):
        return handler
    bound: Callable[..., Awaitable[Any]] = handler.__get__(
        connector_instance, type(connector_instance)
    )
    return bound


@dataclass(frozen=True, slots=True)
class _ScrubbedBranchPayload:
    """Scrubbed handler payload paired with any composite error code detected before scrubbing."""

    payload: Any
    terminal_error_code: str | None = None


def _scrub_branch_output(descriptor: EndpointDescriptor, raw: Any) -> Any:
    """Detect composite terminal errors before scrubbing target login secrets."""
    if isinstance(raw, OperationResult):
        return scrub_login_secrets(raw)
    normalized = normalize_for_audit(raw)
    terminal_error_code = _composite_terminal_error_code(descriptor, normalized)
    scrubbed = scrub_login_secrets(normalized)
    if terminal_error_code is None:
        return scrubbed
    scrubbed_code = scrub_login_secrets(terminal_error_code)
    if scrubbed_code != terminal_error_code:
        terminal_error_code = (
            "composite_error"
            if scrub_login_secrets("composite_error") == "composite_error"
            else scrubbed_code
        )
    return _ScrubbedBranchPayload(
        payload=scrubbed,
        terminal_error_code=terminal_error_code,
    )


async def _run_source_kind_branch(
    *,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    audit_id: uuid.UUID,
) -> Any:
    """Run the operation's branch; a step the block list refused stops it.

    Raises that refusal (:exc:`PrincipalBlockedStepError`) also when the
    handler caught the error of the step and went on or failed another way.
    The login secrets of the call are removed from the answer
    (:func:`~meho_backplane.redaction.target_secrets.scrub_login_secrets`).
    """
    try:
        raw = await _run_source_kind_handler(
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            audit_id=audit_id,
        )
    except Exception:
        raise_if_step_was_refused()
        raise
    raise_if_step_was_refused()
    # In a worker thread: a large answer takes time to read.
    return await asyncio.to_thread(_scrub_branch_output, descriptor, raw)


#: The handlers of the Vault connector note each request they send: every
#: Vault request passes the block check and is noted on its own
#: (:mod:`meho_backplane.auth.send_check`). So the dispatcher does not count
#: such an operation as sent from its start.
_HANDLERS_THAT_NOTE_EACH_SEND: Final[str] = "meho_backplane.connectors.vault."


async def _run_source_kind_handler(
    *,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    audit_id: uuid.UUID,
) -> Any:
    """Execute the descriptor's source_kind branch and return the raw response.

    Composite branches additionally bind the
    :data:`~meho_backplane.operations._audit.parent_audit_id_var`
    contextvar to the composite's own ``audit_id`` for the whole handler
    body (in :func:`~meho_backplane.operations._branches.dispatch_composite`),
    so both the recursive ``dispatch_child`` seam and the direct
    ``enforce_subop_policy`` seam attach audit-tree linkage -- a parked
    child on either path records the composite as its ``parent_audit_id``
    (#398 promoted the linkage to a real ``audit_log`` column; #3348
    extended the bind to the direct seam so its parked children are no
    longer orphaned).
    """
    # The check right before the handler starts, for every kind of handler:
    # a login blocked while the call waited for its policy gate or its
    # credentials gets no handler run (``auth.principal_block``).
    await raise_if_send_refused()
    if (
        descriptor.source_kind != "composite"
        and not hasattr(connector_instance, "_request_json")
        and not (descriptor.handler_ref or "").startswith(_HANDLERS_THAT_NOTE_EACH_SEND)
    ):
        # The HTTP connector base and the Vault operations note each request
        # they send. Any other client (SSH, another vendor library) counts as
        # sent from its start.
        mark_request_sent()
    if descriptor.source_kind == "ingested":
        assert connector_instance is not None  # resolver miss handled by caller
        return await dispatch_ingested(
            connector=connector_instance,
            descriptor=descriptor,
            operator=operator,
            target=target,
            params=params,
        )
    if descriptor.source_kind == "typed":
        handler = import_handler(descriptor.handler_ref or "")
        handler = _maybe_bind_method(handler, connector_instance)
        return await dispatch_typed(
            handler=handler,
            operator=operator,
            target=target,
            params=params,
        )
    if descriptor.source_kind == "composite":
        handler = import_handler(descriptor.handler_ref or "")
        handler = _maybe_bind_method(handler, connector_instance)
        # Build the ``dispatch_child`` callable bound to this
        # composite's context. The callable owns the parent_audit_id
        # contextvar binding + the composite-depth guard internally so
        # the dispatcher itself stays unaware of recursion semantics
        # -- composite handlers see a plain callable, the audit-tree
        # column gets written automatically, and over-depth attempts
        # raise :class:`CompositeRecursionLimitExceeded` *before* a
        # rogue recursive dispatch fires (handled by the surrounding
        # exception branch in :func:`_execute_and_audit`).
        # Call-time import: the dispatcher imports this module.
        from meho_backplane.operations.dispatcher import dispatch

        dispatch_child = recording_steps(
            get_dispatch_child(
                dispatch=dispatch,
                parent_operator=operator,
                parent_target=target,
                parent_audit_id=audit_id,
                parent_op_id=descriptor.op_id,
            ),
            audit_id,
        )
        return await dispatch_composite(
            handler=handler,
            operator=operator,
            # The composite's own op_id -- bound on ``composite_dispatch_var``
            # for the handler body so a sub-op parking on the direct seam
            # records this composite as its approval-resume parent (#3351).
            op_id=descriptor.op_id,
            target=target,
            params=params,
            dispatch_child=dispatch_child,
            # The composite's own audit-row id -- bound as the audit
            # parent for the whole handler body so a child that parks on
            # the direct ``enforce_subop_policy`` seam links back to this
            # composite (#3348), not just the recursive ``dispatch_child``
            # seam (which binds it again internally).
            audit_id=audit_id,
            # Forward the instance the resolver already built for this
            # composite's target (#2251). ``dispatch_composite`` hands it
            # to the handler only when the handler declares a ``connector``
            # parameter, so ``dispatch_child``-only handlers are untouched.
            connector_instance=connector_instance,
        )
    # The DB CHECK constraint on source_kind prevents this in practice;
    # the explicit raise keeps the dispatcher's error contract honest
    # if a future migration adds a kind without updating this branch.
    raise RuntimeError(f"unknown source_kind: {descriptor.source_kind!r}")
