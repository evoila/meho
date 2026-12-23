# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 1 of a dispatch: find the operation, the target and the catalog of a call."""

from __future__ import annotations

import inspect

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._handler_resolve import import_handler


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
