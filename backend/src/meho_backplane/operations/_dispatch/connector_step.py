# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 4 of a dispatch: pick the connector that serves the target.

The policy step, the approval card and the previews use the same functions, so
a call and its preview reach the same answer for the same target.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.connectors import (
    OperationResult,
    ResolutionLabel,
    resolve_connector_or_label,
    resolve_target_version,
)
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.resolver import stale_openbao_probe_hint
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._audit import policy_decision_var
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_denied_and_return,
    _audit_error_and_return,
    _elapsed_ms,
)
from meho_backplane.operations._dispatch.find_operation import FoundCall, _handler_requires_target
from meho_backplane.operations._errors import (
    result_ambiguous_connector,
    result_denied,
    result_no_connector,
    result_target_required,
)
from meho_backplane.operations._handler_resolve import (
    forget_target_if_changed,
    get_or_create_connector_instance,
)
from meho_backplane.operations._ingested_owner import (
    INGESTED_REFUSALS,
    ingested_class_refusal,
    result_ingested_refusal,
)
from meho_backplane.operations._session_expired_hook import drop_login_before_approved_change
from meho_backplane.operations._target_freshness import (
    TARGET_CHANGED_CODE,
    TARGET_CHANGED_MESSAGE,
    check_target_unchanged_before_handler,
)
from meho_backplane.operations.target_param import declared_target_param, gone_answer

_log = structlog.get_logger(__name__)


async def _restore_saved_ingest_profiles(target: Any) -> None:
    """Build missing ingested connector classes for the target's product.

    #5016: another replica may have taken an ingest after this one
    started, so its class exists only there. Reading the saved login types
    of the target's product before the resolver runs lets this replica
    build the class first. This also covers a replica that already holds
    another connector for the same product: without the read the resolver
    would pick that one, even when the target prefers the new connector.
    A row whose key already has a class is skipped, so the read is cheap
    on the usual path. A database error is logged and the resolver runs
    on the classes this replica already has. A target without a product
    slug is left to the resolver, which reports the miss. Only the built-in
    rows and the rows of the target's tenant are read: the resolver sees no
    other tenant's login setup.
    """
    from meho_backplane.operations.ingest.ingest_auth_store import (
        restore_ingested_profiled_connectors,
    )

    product = getattr(target, "product", None)
    if not isinstance(product, str) or not product:
        return
    tenant_id = getattr(target, "tenant_id", None)
    try:
        await restore_ingested_profiled_connectors(
            product=product, tenant_id=tenant_id if isinstance(tenant_id, uuid.UUID) else None
        )
    except SQLAlchemyError:
        _log.warning("ingested_profile_restore_before_call_failed", exc_info=True)


async def _resolve_connector_instance(
    descriptor: EndpointDescriptor,
    target: Any,
) -> tuple[Connector | None, ResolutionLabel | None, str | None]:
    """Resolve a connector instance for *target* per ``descriptor.source_kind``.

    Returns ``(instance, error_reason, exception_message)``:

    * ``(instance, None, None)`` -- resolver picked a class; instance is
      the cached singleton.
    * ``(None, None, None)`` -- no connector needed (typed/composite
      with ``target is None`` -- a module-level handler that doesn't
      consume a target).
    * ``(None, "no_connector", msg)`` -- resolver miss; the caller
      surfaces this as the ``no_connector`` error and lands ``msg``
      (the :exc:`~meho_backplane.connectors.NoMatchingConnector`
      exception text) under ``extras["exception_message"]`` on the
      :class:`OperationResult`.
    * ``(None, "ambiguous_connector", msg)`` -- resolver matched two
      or more candidates and the tie-break ladder couldn't pick; the
      caller surfaces this as the ``ambiguous_connector`` error and
      lands ``msg`` (the
      :exc:`~meho_backplane.connectors.AmbiguousConnectorResolution`
      text — already naming the candidates + the remediation step)
      under ``extras["exception_message"]``.
    * ``(None, "target_required", None)`` -- typed/composite op invoked
      with ``target is None`` whose handler is a connector-bound method
      (self-first). The instance the method binds to is reached *through*
      the target, so a ``None`` target is an omitted-argument usage
      error; the caller surfaces it as the ``target_required`` error
      (G0.20-T6 #1506) instead of letting the handler proceed unbound
      and trip the self-guard :exc:`RuntimeError` in
      :func:`~meho_backplane.operations._branches.dispatch_typed`. A
      module-level handler (no ``self``) returns ``(None, None, None)``
      below and dispatches with ``connector_instance=None`` unchanged.

    G0.14-T1 (#1142) restructured this helper to:

    1. Mirror the ``ingested`` branch's explicit resolver-miss label on
       the ``typed``/``composite`` branch. Pre-#1142 the typed branch
       silently returned ``(None, None)`` on
       :exc:`NoMatchingConnector`, which let unbound-method handlers
       proceed to :func:`_maybe_bind_method` (which then left them
       unbound) and re-surface as the misleading "typed handler
       reached dispatch still unbound" :exc:`RuntimeError` from
       :func:`~meho_backplane.operations._branches.dispatch_typed`.
       The clean ``no_connector`` is the upstream diagnosis.
    2. Catch :exc:`AmbiguousConnectorResolution` on both branches.
       Pre-#1142 the exception propagated past the dispatcher into
       FastAPI, surfacing as a bare HTTP 500 with no JSON body — and
       the message itself is the most diagnostic single string in the
       MEHO surface (it names the target's ``(product, version)``,
       the conflicting candidates, and the remediation step). The
       label routes through
       :func:`~meho_backplane.operations._errors.result_ambiguous_connector`
       so operators see the resolver's diagnostic verbatim.

    Both branches share the
    :func:`~meho_backplane.connectors.resolve_connector_or_label`
    helper so the dispatcher and the ``/api/v1/targets/{name}/probe``
    route reach the same yes/no/ambiguous answer for the same target
    (consumer feedback signal 19).
    """
    if descriptor.source_kind == "ingested":
        await _restore_saved_ingest_profiles(target)
        cls, label, exc_message = resolve_connector_or_label(target)
        if label is not None:
            return None, label, exc_message
        # cls is guaranteed non-None here (label is None ⇔ cls is set).
        assert cls is not None
        # An ingested op runs none of the checks of a hand-written class,
        # so it runs only on a class that accepts ingested operations, and
        # only under one of that class's own names.
        refusal = _ingested_refusal_of(cls, descriptor, target)
        if refusal is not None:
            return None, *refusal
        return get_or_create_connector_instance(cls), None, None
    if declared_target_param(descriptor.op_id) is not None:
        # The op changes the target in MEHO's registry; no connector runs it.
        return None, None, None
    if descriptor.source_kind in ("typed", "composite") and target is not None:
        cls, label, exc_message = resolve_connector_or_label(target)
        if label is not None:
            return None, label, exc_message
        assert cls is not None
        return get_or_create_connector_instance(cls), None, None
    # No target → no resolution attempt. A module-level handler (no
    # ``self``) doesn't bind to a connector instance and dispatches with
    # ``connector_instance=None`` unchanged. A connector-bound (self-first)
    # handler, by contrast, reaches its instance *through* the target — so
    # ``target is None`` is an omitted-argument usage error (G0.20-T6
    # #1506). Catch it here as ``target_required`` rather than letting the
    # handler proceed unbound and trip the loud self-guard RuntimeError in
    # ``dispatch_typed`` (which stays a genuine instance-cache-fault signal).
    if descriptor.source_kind in ("typed", "composite") and _handler_requires_target(
        descriptor.handler_ref or ""
    ):
        return None, "target_required", None
    return None, None, None


def _ingested_refusal_of(
    cls: type[Connector], descriptor: EndpointDescriptor, target: Any
) -> tuple[str, str] | None:
    """The refusal code and reason of an ingested *descriptor* on *cls*, or ``None``.

    The class's own names are read in the view of the target's tenant, the
    view the resolver picks the class from.
    """
    tenant_id = getattr(target, "tenant_id", None)
    return ingested_class_refusal(
        cls,
        product=descriptor.product,
        version=descriptor.version,
        impl_id=descriptor.impl_id,
        rules_version=descriptor.rules_version,
        tenant_id=tenant_id if isinstance(tenant_id, uuid.UUID) else None,
    )


async def _ingested_ops_refusal(
    descriptor: EndpointDescriptor,
    target: Any,
    op_id: str,
    duration_ms: float,
) -> OperationResult | None:
    """The result of a refusal in ``INGESTED_REFUSALS``, or ``None``.

    Refuses an ingested op whose target resolves to a class that does not
    accept ingested operations, or that does not run an operation imported
    under this name, and a row that may lack the catalog rules of its label
    (:mod:`~meho_backplane.operations._ingested_owner`).
    Runs before a call waits for approval, so no approval is spent on a call
    that cannot run. Any other resolution outcome is left to Step 5.
    """
    if descriptor.source_kind != "ingested" or target is None:
        return None
    _instance, label, message = await _resolve_connector_instance(descriptor, target)
    if label not in INGESTED_REFUSALS:
        return None
    return result_ingested_refusal(label, op_id, message or "", duration_ms)


async def resolve_connector(call: FoundCall) -> Connector | OperationResult | None:
    """The connector that runs *call*, or the refusal when no single one fits.

    ``None`` means the operation needs no connector.
    """
    descriptor, target, op_id = call.descriptor, call.target, call.op_id
    connector: Connector | None
    label: ResolutionLabel | None
    message: str | None
    if call.connector_class is None:
        connector, label, message = await _resolve_connector_instance(descriptor, target)
    elif descriptor.source_kind == "ingested" and (
        refusal := _ingested_refusal_of(call.connector_class, descriptor, target)
    ):
        connector = None
        label, message = refusal
    else:
        connector, label, message = (
            get_or_create_connector_instance(call.connector_class),
            None,
            None,
        )
    if label == "target_required":
        # G0.20-T6 (#1506): a connector-bound (self-first) typed/composite
        # handler invoked with ``target=None``. Clean usage error before
        # the handler proceeds unbound and trips ``dispatch_typed``'s loud
        # self-guard RuntimeError (preserved for genuine instance-cache
        # faults, which only arise when a target *was* supplied).
        return result_target_required(op_id, _elapsed_ms(call.started))
    if label in INGESTED_REFUSALS:
        # Also an approved call: nothing reaches the vendor.
        duration_ms = _elapsed_ms(call.started)
        return await _audit_denied_and_return(
            result_ingested_refusal(label, op_id, message or "", duration_ms),
            operator=call.operator,
            descriptor=descriptor,
            target=target,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=duration_ms,
        )
    if label == "no_connector":
        # #2701: the resolver miss is on the TARGET's product/version,
        # not the ``connector_id`` the caller passed. That connector_id
        # already resolved a valid descriptor (else
        # ``result_unknown_op`` fired), so echoing its parsed
        # ``(product, version)`` here names the wrong input and reads as
        # "your connector_id is wrong" -- the exact misattribution that
        # sent the reporter chasing connector ids. Name the target's
        # registered product and the version the resolver actually read
        # (which may be ``None``). Fall back to the connector_id pair
        # only when there is no target product to name (e.g. an ingested
        # op dispatched with ``target=None``).
        target_product = getattr(target, "product", None)
        if isinstance(target_product, str) and target_product:
            miss_product = target_product
            miss_version: str | None = resolve_target_version(target)
        else:
            miss_product = call.product
            miss_version = call.version
        return result_no_connector(
            op_id,
            miss_product,
            miss_version,
            _elapsed_ms(call.started),
            exception_message=message,
            hint=stale_openbao_probe_hint(target),
        )
    if label == "ambiguous_connector":
        # The exception's message is the single most diagnostic string
        # the resolver computes (candidate list + remediation step);
        # surface it verbatim under ``extras["exception_message"]``.
        # ``message`` is guaranteed non-None for this label
        # by ``resolve_connector_or_label``'s contract — the empty
        # string fallback is a defensive type-check guard, never hit.
        return result_ambiguous_connector(
            op_id,
            call.product,
            call.version,
            message or "",
            _elapsed_ms(call.started),
        )
    return connector


async def refuse_changed_target(
    call: FoundCall, connector: Connector | None
) -> OperationResult | None:
    """Drop logins that are too old, then refuse a target that changed since the decision.

    ``None`` when the handler may start. A check that fails refuses the call.
    """
    descriptor, target, op_id = call.descriptor, call.target, call.op_id
    if target is None:
        return None
    # #3879: a target changed on another server (or by this one, before
    # this process saw it) must not be served with the login kept for its
    # old values. One dict lookup per dispatch; a drop only on a change,
    # and also the first time this process sees the target.
    await forget_target_if_changed(target)

    # An approved change waited for a person, so its kept login may have
    # ended. It starts with a fresh login, for every connector kind. A
    # child step of an approved multi-step operation is not dispatched
    # as approved, so the login is dropped once for the whole run.
    if call.approved:
        await drop_login_before_approved_change(descriptor, connector, target)

    # Re-verify the live target row right before handing off to the handler
    # so an edit or deletion between the policy decision and the run cannot
    # run the handler against a target the caller may no longer use.
    gone: OperationResult | None = None
    try:
        freshness = await check_target_unchanged_before_handler(call.operator, target)
        if freshness == "gone" and declared_target_param(op_id) is not None:
            gone = await gone_answer(call.operator, op_id, call.params)
    except Exception:
        _log.exception(
            "target_freshness_check_failed",
            op_id=op_id,
            target_id=str(getattr(target, "id", "")),
        )
        duration_ms = _elapsed_ms(call.started)
        check_failed = OperationResult(
            status="error",
            op_id=op_id,
            error="Could not verify the target before running the call. Run it again.",
            duration_ms=duration_ms,
            extras={"error_code": "target_freshness_check_failed"},
        )
        return await _audit_error_and_return(
            check_failed,
            audit_id=uuid.uuid4(),
            operator=call.operator,
            descriptor=descriptor,
            target=target,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=duration_ms,
        )
    if freshness is None:
        return None
    duration_ms = _elapsed_ms(call.started)
    if gone is not None:
        return await _audit_error_and_return(
            gone.model_copy(update={"duration_ms": duration_ms}),
            audit_id=uuid.uuid4(),
            operator=call.operator,
            descriptor=descriptor,
            target=None,
            params=call.params,
            params_hash=call.params_hash,
            duration_ms=duration_ms,
        )
    policy_decision_var.set(PermissionVerdict.DENY.value)
    return await _audit_denied_and_return(
        result_denied(
            op_id,
            TARGET_CHANGED_MESSAGE,
            duration_ms,
            reason_code=TARGET_CHANGED_CODE,
        ),
        operator=call.operator,
        descriptor=descriptor,
        target=target,
        params=call.params,
        params_hash=call.params_hash,
        duration_ms=duration_ms,
    )
