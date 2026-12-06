# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console's "Export setup file" button and its download route.

The route is ``GET /ui/connectors/registry/{connector_id}/setup-file``. It
calls the REST read
(:func:`~meho_backplane.api.v1.connectors_ingest.get_setup_file_endpoint`)
in-process and sends its file as a download. The role is the one of the
REST read: Operator or Admin of the tenant. The review drawer shows the
button only for a connector with an imported operation
(:func:`has_imported_operations`). When the id names both an import of the
tenant and a built-in connector, the drawer lists the two copies and offers
one export link per copy (:func:`copy_export_links`); the link carries the
choice as ``?prefer=tenant`` or ``?prefer=builtin``. See
``docs/codebase/connector-setup-file.md``.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select

from meho_backplane.api.v1.connectors_ingest import get_setup_file_endpoint
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.routes.connectors.review_drawer import CONNECTOR_ID_MAX
from meho_backplane.ui.routes.corpus.routes import _resolve_operator

__all__ = ["build_setup_file_router", "copy_export_links", "has_imported_operations"]

_require_session_dep = Depends(require_ui_session)
_PREFER_QUERY = Query(
    default=None,
    description="The copy to export when the id names both: tenant or builtin.",
)


def copy_export_links(connector_id: str, candidates: list[Any]) -> list[dict[str, str]]:
    """One export link per copy of an id that names two copies.

    *candidates* are the copies of the ``409 connector_scope_ambiguous``
    answer (the list the drawer panel shows). Each link names its copy as
    the panel does: ``built-in`` or ``tenant_id=<id>``.
    """
    links = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        tenant_id = candidate.get("tenant_id")
        prefer = "builtin" if tenant_id is None else "tenant"
        label = "built-in" if tenant_id is None else f"tenant_id={tenant_id}"
        href = f"/ui/connectors/registry/{quote(connector_id, safe='')}/setup-file?prefer={prefer}"
        links.append({"label": label, "prefer": prefer, "href": href})
    return sorted(links, key=lambda link: link["prefer"])


async def has_imported_operations(
    *, product: str, version: str, impl_id: str, tenant_id: UUID | None
) -> bool:
    """True when the connector scope holds at least one imported operation."""
    tenant = (
        EndpointDescriptor.tenant_id.is_(None)
        if tenant_id is None
        else EndpointDescriptor.tenant_id == tenant_id
    )
    stmt = (
        select(EndpointDescriptor.id)
        .where(
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
            EndpointDescriptor.source_kind == "ingested",
            tenant,
        )
        .limit(1)
    )
    async with get_sessionmaker()() as session:
        return (await session.execute(stmt)).first() is not None


async def _setup_file_handler(
    connector_id: str,
    session_ctx: UISessionContext = _require_session_dep,
    prefer: Literal["tenant", "builtin"] | None = _PREFER_QUERY,
) -> Response:
    """Send the setup file of *connector_id* as a download, of the copy *prefer* names."""
    if not 0 < len(connector_id) <= CONNECTOR_ID_MAX:
        raise HTTPException(status_code=404, detail=f"connector {connector_id!r} not found")
    operator = await _resolve_operator(session_ctx)
    if operator.tenant_role not in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN):
        raise HTTPException(status_code=403, detail="operator_required")
    return await get_setup_file_endpoint(
        connector_id=connector_id, operator=operator, prefer=prefer
    )


def build_setup_file_router() -> APIRouter:
    """Construct the router of the export button."""
    router = APIRouter(tags=["ui-connectors"])
    router.add_api_route(
        "/ui/connectors/registry/{connector_id}/setup-file",
        _setup_file_handler,
        methods=["GET"],
        name="ui_connectors_registry_setup_file",
        response_class=Response,
    )
    return router
