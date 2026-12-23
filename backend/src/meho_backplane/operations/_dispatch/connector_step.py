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

from meho_backplane.connectors import OperationResult, ResolutionLabel, resolve_connector_or_label
from meho_backplane.connectors.base import Connector
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._dispatch.find_operation import _handler_requires_target
from meho_backplane.operations._handler_resolve import get_or_create_connector_instance
from meho_backplane.operations._ingested_owner import (
    INGESTED_REFUSALS,
    ingested_class_refusal,
    result_ingested_refusal,
)
from meho_backplane.operations.target_param import declared_target_param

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
