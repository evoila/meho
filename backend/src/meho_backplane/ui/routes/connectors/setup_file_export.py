# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console's "Export setup file" button and its download route.

The route is ``GET /ui/connectors/registry/{connector_id}/setup-file``. It
calls the REST read
(:func:`~meho_backplane.api.v1.connectors_ingest.get_setup_file_endpoint`)
in-process and sends its file as a download. The role is the one of the
REST read: Operator or Admin of the tenant. The review drawer shows the
button only for a connector with an imported operation
(:func:`has_imported_operations`). See ``docs/codebase/connector-setup-file.md``.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from meho_backplane.api.v1.connectors_ingest import get_setup_file_endpoint
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.routes.connectors.review_drawer import CONNECTOR_ID_MAX
from meho_backplane.ui.routes.corpus.routes import _resolve_operator

__all__ = ["build_setup_file_router", "has_imported_operations"]

_require_session_dep = Depends(require_ui_session)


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
) -> Response:
    """Send the setup file of *connector_id* as a download."""
    if not 0 < len(connector_id) <= CONNECTOR_ID_MAX:
        raise HTTPException(status_code=404, detail=f"connector {connector_id!r} not found")
    operator = await _resolve_operator(session_ctx)
    if operator.tenant_role not in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN):
        raise HTTPException(status_code=403, detail="operator_required")
    return await get_setup_file_endpoint(connector_id=connector_id, operator=operator, prefer=None)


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
