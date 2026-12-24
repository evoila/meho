# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval card of ``proxmox.api.get_secret``: what MEHO will read.

The operation declares a credential read, so the card gets no generic
params echo. Without this builder the approver would not see which path
the call reads. The card shows the ``path`` and the ``query`` with
Proxmox ticket query keys (``ticket``, ``vncticket``) replaced and the
whole payload run through :func:`_redact_echoed_params` (secret-named
keys, value-shape patterns, and the tenant's redaction policy); MEHO
also hides secret-named fields inside text values on every card after
this (:func:`~meho_backplane.operations._preview.build_proposed_effect`).
No request is sent to Proxmox.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from meho_backplane.connectors.proxmox.op_classes import PROXMOX_SECRET_QUERY_KEYS
from meho_backplane.operations._preview import (
    _PARAM_REDACTED,
    PreviewContext,
    _redact_echoed_params,
    register_preview_builder,
)

__all__ = ["build_get_secret_preview"]


def _scrub_proxmox_query_keys(value: Any) -> Any:
    """Replace ``ticket`` and ``vncticket`` values (any case) with :data:`_PARAM_REDACTED`."""
    if isinstance(value, Mapping):
        scrubbed: dict[Any, Any] = {}
        for key, item in value.items():
            if (
                isinstance(key, str)
                and key.lower() in PROXMOX_SECRET_QUERY_KEYS
                and item is not None
            ):
                scrubbed[key] = _PARAM_REDACTED
            else:
                scrubbed[key] = _scrub_proxmox_query_keys(item)
        return scrubbed
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_scrub_proxmox_query_keys(item) for item in value]
    return value


async def build_get_secret_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """Card of ``proxmox.api.get_secret``: the method, the path and the redacted query."""
    path = ctx.params.get("path")
    if not isinstance(path, str):
        return None
    query = ctx.params.get("query")
    to_redact: dict[str, Any] = {"path": path}
    has_query = isinstance(query, dict)
    if has_query:
        to_redact["query"] = _scrub_proxmox_query_keys(query)
    tenant = str(ctx.operator.tenant_id) if ctx.operator.tenant_id is not None else None
    redacted = _redact_echoed_params(
        to_redact,
        connector_id=ctx.connector_id,
        tenant=tenant,
        op_id=ctx.descriptor.op_id,
    )
    return {
        "method": "GET",
        "path": redacted.get("path", path),
        "query": redacted.get("query") if has_query else None,
    }


register_preview_builder("proxmox.api.get_secret", build_get_secret_preview)
