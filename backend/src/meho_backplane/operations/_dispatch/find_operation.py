# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 1 of a dispatch: find the operation, the target and the catalog of a call."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors.base import Connector
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._available_targets import with_available_targets
from meho_backplane.operations._catalog_guard import select_catalog_for_target
from meho_backplane.operations._dispatch.audit_rows import _elapsed_ms
from meho_backplane.operations._errors import (
    result_license_read_off,
    result_target_required,
    result_unknown_connector,
    result_unknown_op,
)
from meho_backplane.operations._handler_resolve import import_handler
from meho_backplane.operations._license_refusal import (
    LICENSE_READ_OFF,
    audit_license_read_off,
    license_read_stand_in,
)
from meho_backplane.operations._lookup import lookup_descriptor, parse_connector_id
from meho_backplane.operations._op_miss import op_miss_result
from meho_backplane.operations._pre_policy_audit import (
    audit_pre_policy_refusal,
    bound_refusal_text,
    is_db_safe_identifier,
)
from meho_backplane.operations._target_connector_limit import refuse_target_connector_not_allowed
from meho_backplane.operations._target_connector_match import refuse_target_connector_mismatch
from meho_backplane.operations._target_version_range import refuse_version_outside_range
from meho_backplane.operations.composite_steps import note_child_op_class
from meho_backplane.operations.license_reads import is_license_read
from meho_backplane.operations.op_class_of import descriptor_op_class, note_ran_op_class
from meho_backplane.operations.target_param import declared_target, declared_target_param


def _handler_requires_target(handler_ref: str) -> bool:
    """True when *handler_ref* names a handler that reaches its connector via the target.

    Keys the no-target guard on **handler shape**, not just
    ``source_kind``. Two shapes reach their connector instance *through*
    the resolved target, so dispatching them with ``target=None`` is a
    usage error rather than a legitimate module-level no-target call:

    * **Self-first (bound method)** -- a typed/composite handler whose
      first parameter is ``self`` is a connector method that only binds
      to its instance through a resolved target (G0.20-T6 #1506).
    * **``connector``-declaring composite (direct-session, #2251)** -- a
      composite handler that declares a ``connector`` parameter receives
      the resolved connector instance the dispatcher built from the
      target (see
      :func:`~meho_backplane.operations._branches.dispatch_composite`).
      With ``target=None`` the resolver produces ``connector_instance=None``,
      which the handler would then dereference on its first
      ``connector._get_json`` call and raise an
      :exc:`AttributeError` deep in the handler body. Catching it here as
      ``target_required`` gives the operator the same clear
      omitted-argument diagnosis the self-first shape gets.

    A module-level handler that declares neither (no ``self``, no
    ``connector``) genuinely needs no target and keeps dispatching with
    ``connector_instance=None``.

    Mirrors the first-parameter check :func:`dispatch_typed` uses for its
    self-guard so the two stay in agreement on what "unbound" means.
    Resolution failures here are swallowed to ``False`` on purpose: an
    unimportable / non-callable ``handler_ref`` is the
    ``handler_unreachable`` path's concern, reached when the branch
    re-imports the handler for real — this probe must not pre-empt that
    diagnosis with a misleading ``target_required``.
    """
    try:
        handler = import_handler(handler_ref)
    except (ImportError, TypeError):
        return False
    param_names = list(inspect.signature(handler).parameters.keys())
    if param_names and param_names[0] == "self":
        return True
    return "connector" in param_names


def descriptor_requires_target(descriptor: EndpointDescriptor) -> bool:
    """True when dispatching *descriptor* needs a ``target``.

    An ``ingested`` op always reaches its vendor API through the target's
    connector, so it always needs one. A ``typed`` / ``composite`` op
    needs one only when its handler binds to a connector instance (see
    :func:`_handler_requires_target`). Mirrors the checks in
    :func:`_resolve_connector_instance`; the exact-op contract of
    ``search_operations`` uses it to tell the caller up front.
    """
    if descriptor.source_kind == "ingested":
        return True
    if descriptor.source_kind in ("typed", "composite"):
        return _handler_requires_target(descriptor.handler_ref or "")
    return False


@dataclass(frozen=True, slots=True, repr=False)
class FoundCall:
    """A call whose operation, target and catalog are known; every later phase reads it.

    ``connector_id``, ``descriptor`` and ``target`` are the ones that really
    run: a sibling catalog may have replaced the first two, and an operation
    that names its target in a param has that target here. No ``repr``,
    because ``params`` may hold a secret.
    """

    operator: Operator
    connector_id: str
    op_id: str
    descriptor: EndpointDescriptor
    #: The product and version the ``connector_id`` names.
    product: str
    version: str
    target: Any
    params: dict[str, Any]
    params_hash: str
    #: A person approved this call; it is the run after the wait.
    approved: bool
    #: ``time.monotonic()`` at the start of the call.
    started: float
    op_class: str | None
    #: The class the catalog check picked, or ``None`` when it did not apply.
    connector_class: type[Connector] | None


async def find_operation(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    approved: bool,
    started: float,
) -> FoundCall | OperationResult:
    """Find the operation, the target and the catalog of a call, or refuse it.

    A refusal has its audit row already. Reads only operations the caller's
    tenant can see. Nothing is sent to the target.
    """
    # Reject NUL-containing or non-UTF-8 identifiers before querying PostgreSQL
    # so malformed caller text never crashes descriptor lookup before refusal auditing.
    if not is_db_safe_identifier(connector_id) or not is_db_safe_identifier(op_id):
        return await _unsafe_name_refusal(
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            target=target,
            params_hash=params_hash,
            approved=approved,
            started=started,
        )
    product, version, impl_id = parse_connector_id(connector_id)
    descriptor = await _stored_operation(
        operator=operator,
        connector_id=connector_id,
        triple=(product, version, impl_id),
        op_id=op_id,
        target=target,
        params_hash=params_hash,
        approved=approved,
        started=started,
    )
    if isinstance(descriptor, OperationResult):
        return descriptor
    # #8039: an op that names its target in a param finds it below, before
    # the policy gate. The target checks of a connector-bound op here do not
    # apply to it; a target the call carries is only compared with that one.
    carried_target = target
    if declared_target_param(op_id) is not None:
        target = None
    unfit = await _target_refusal(
        operator=operator,
        connector_id=connector_id,
        descriptor=descriptor,
        op_id=op_id,
        target=target,
        params_hash=params_hash,
        approved=approved,
        started=started,
    )
    if unfit is not None:
        return unfit

    # A connector may opt an ingested catalog into a target-compatibility
    # guard. When the named catalog cannot serve the target but a sibling
    # catalog of the same implementation can and has the same op enabled,
    # the dispatch moves to that sibling (#3600): its descriptor, its
    # connector_id (so policy, approval and audit name what really runs),
    # and its parameter schema. The params are checked once, after this
    # choice, against the descriptor that will run -- so for a guarded
    # ingested op, ``unqualified_target_version`` comes before
    # ``invalid_params``. An approval resume (*approved*) never
    # switches: the approver saw and the gate checked the stored catalog,
    # and this path skips both. If the target's detected version moved
    # while the request waited, the resume is refused and the caller
    # must make a new request. A composite op is checked here against the
    # target version range its connector states for composites (one check
    # for the whole composite; its steps are not checked again).
    selection = await select_catalog_for_target(
        operator=operator,
        descriptor=descriptor,
        connector_id=connector_id,
        target=target,
        params_hash=params_hash,
        started=started,
        allow_sibling=not approved,
    )
    if isinstance(selection, OperationResult):
        return selection
    if selection.descriptor is not descriptor:
        descriptor = selection.descriptor
        connector_id = selection.connector_id
        product, version = descriptor.product, descriptor.version
    # The class comes from the row that runs, after any switch to a sibling
    # catalog, so the audit row, the policy and these flags all use the same
    # row. A stored class of an ingested op (a connector's safety floor set it
    # at ingest) counts like any other.
    op_class = descriptor_op_class(descriptor)
    # The outer MCP row of ``call_operation`` hides the detail by this class.
    note_ran_op_class(op_class)
    # A step of a multi-step operation keeps the class of this row on its
    # journal entry: it decides whether the entry may keep the result.
    note_child_op_class(op_id, op_class)
    if declared_target_param(op_id) is not None:
        target, no_target = await declared_target(operator, op_id, carried_target, params)
        if no_target is not None:
            return await audit_pre_policy_refusal(
                no_target.model_copy(update={"duration_ms": _elapsed_ms(started)}),
                operator=operator,
                connector_id=connector_id,
                op_id=op_id,
                descriptor=descriptor,
                target_raw=carried_target,
                params_hash=params_hash,
                approved=approved,
            )
    return FoundCall(
        operator=operator,
        connector_id=connector_id,
        op_id=op_id,
        descriptor=descriptor,
        product=product,
        version=version,
        target=target,
        params=params,
        params_hash=params_hash,
        approved=approved,
        started=started,
        op_class=op_class,
        connector_class=selection.connector_class,
    )


async def _unsafe_name_refusal(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params_hash: str,
    approved: bool,
    started: float,
) -> OperationResult:
    """Refuse a connector or operation name that PostgreSQL cannot take."""
    safe_conn = bound_refusal_text(connector_id) or "unknown"
    safe_op = bound_refusal_text(op_id) or "unknown"
    if not is_db_safe_identifier(connector_id):
        miss = result_unknown_connector(safe_conn, safe_op, _elapsed_ms(started))
        code = "unknown_connector"
    else:
        miss = result_unknown_op(
            safe_op,
            0,
            _elapsed_ms(started),
            connector_id=safe_conn,
        )
        code = "unknown_op"
    return await audit_pre_policy_refusal(
        miss,
        operator=operator,
        connector_id=connector_id,
        op_id=op_id,
        target=target,
        params_hash=params_hash,
        approved=approved,
        refusal_code=code,
    )


async def _stored_operation(
    *,
    operator: Operator,
    connector_id: str,
    triple: tuple[str, str, str],
    op_id: str,
    target: Any,
    params_hash: str,
    approved: bool,
    started: float,
) -> EndpointDescriptor | OperationResult:
    """The stored row of the operation, or the refusal when there is none to run."""
    product, version, impl_id = triple
    descriptor = await lookup_descriptor(
        tenant_id=operator.tenant_id,
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
    )
    if descriptor is None:
        miss = await op_miss_result(
            tenant_id=operator.tenant_id,
            connector_id=connector_id,
            op_id=op_id,
            triple=triple,
            started=started,
            target=target,
        )
        if miss.extras.get("error_code") != LICENSE_READ_OFF:
            return await audit_pre_policy_refusal(
                miss,
                operator=operator,
                connector_id=connector_id,
                op_id=op_id,
                target=target,
                params_hash=params_hash,
                approved=approved,
            )
        # #5791: the refused licence read gets its own audit row.
        return await audit_license_read_off(
            miss,
            operator=operator,
            descriptor=license_read_stand_in(
                product=product, version=version, impl_id=impl_id, op_id=op_id
            ),
            target=target,
            params_hash=params_hash,
        )
    # An ingested read of licence keys never runs: the ingest would give it
    # the safe level of its HTTP method, and its answer carries the keys in
    # full. Refused before the target check, the catalog guard, the policy
    # gate and any vendor call, whatever the row's enable flag says. The
    # refusal gets its own audit row (#5791).
    if descriptor.source_kind == "ingested" and is_license_read(descriptor.method, descriptor.path):
        return await audit_license_read_off(
            result_license_read_off(op_id, _elapsed_ms(started)),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
        )
    return descriptor


async def _target_refusal(
    *,
    operator: Operator,
    connector_id: str,
    descriptor: EndpointDescriptor,
    op_id: str,
    target: Any,
    params_hash: str,
    approved: bool,
    started: float,
) -> OperationResult | None:
    """Why the operation cannot run on this target, or ``None``."""
    # #4139: an op that needs a target (every ingested op, or a typed op
    # bound to a connector) and got none fails here with one clear line,
    # before the catalog guard, the policy gate or a wait for approval.
    if target is None and descriptor_requires_target(descriptor):
        missing = await with_available_targets(
            result_target_required(op_id, _elapsed_ms(started)),
            operator=operator,
            product=descriptor.product,
            descriptor=descriptor,
        )
        return await audit_pre_policy_refusal(
            missing,
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            descriptor=descriptor,
            params_hash=params_hash,
            approved=approved,
        )
    # A hosted agent with a connector list may use only targets whose
    # connector is in the list. Refused here, before the policy gate. This
    # check comes first, so its answer (which names only the listed
    # connectors) is the one a caller with a list gets.
    not_allowed = await refuse_target_connector_not_allowed(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
    if not_allowed is not None:
        return not_allowed
    # A connector-bound op whose handler the target's connector does not
    # have (a linux op on an rke2 target) cannot run. Refused here too,
    # before the policy gate and any wait for approval, with its own audit row.
    mismatch = await refuse_target_connector_mismatch(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
    if mismatch is not None:
        return mismatch
    # A target whose known version is outside the range of the connector
    # picked for it (through the fallback entry) is refused the same way.
    return await refuse_version_outside_range(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
