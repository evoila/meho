# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The rows of the list "Operations in no group" in the review drawer.

The list (:func:`render_ungrouped_list`) and one row of it after a switch
(:func:`render_ungrouped_row`) come from a read of the copy the drawer
loaded. Each row shows whether the operation is switched on and, for a
person who may write, its switch
(:mod:`~meho_backplane.ui.routes.connectors.review_switches`). On an
install-wide import, an Admin of the tenant also sees the tenant's own
setting of the operation and its three switches.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.ingest import AmbiguousConnectorScopeError
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.connector_copies import CopyName
from meho_backplane.operations.ingest.exceptions import (
    ConnectorNotFoundError,
    LegacyTenantConnectorCopyError,
)
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.ingest.ungrouped_confirm import (
    UngroupedOperation,
    WaitingUngrouped,
    waiting_ungrouped,
)
from meho_backplane.operations.tenant_operation_settings import load_tenant_settings
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.csrf import mint_csrf_token
from meho_backplane.ui.routes.connectors.review_copy import copy_query, picked_copy
from meho_backplane.ui.routes.connectors.review_drawer import (
    _render_error_panel,
    _set_csrf_cookie,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["READ_REFUSALS", "render_ungrouped_list", "render_ungrouped_row"]

#: The refusals of the read that resolves the picked copy.
READ_REFUSALS = (
    AmbiguousConnectorScopeError,
    ConnectorNotFoundError,
    LegacyTenantConnectorCopyError,
)


def _row_rights(
    operator: Operator, scope: ConnectorScope, loaded: CopyName | None
) -> tuple[bool, bool]:
    """Who may use which switch of a row in no group: ``(install switch, tenant setting)``.

    Both need the Admin role of the tenant, and neither shows for a copy
    under a former product name. The install switch of an install-wide
    import also needs a platform admin, because the edit of an install-wide
    operation does. The tenant setting is for an install-wide import only.
    """
    if operator.tenant_role is not TenantRole.TENANT_ADMIN or loaded == "legacy":
        return False, False
    install_wide = scope.tenant_id is None
    return operator.platform_admin or not install_wide, install_wide


async def _row_state(
    operator: Operator, scope: ConnectorScope, *, with_line: bool
) -> tuple[dict[str, bool], WaitingUngrouped | None]:
    """The tenant's own settings of an install-wide import, and the waiting line when asked."""
    async with get_sessionmaker()() as session:
        settings: dict[str, bool] = {}
        if scope.tenant_id is None:
            settings = await load_tenant_settings(
                session,
                tenant_id=operator.tenant_id,
                product=scope.product,
                version=scope.version,
                impl_id=scope.impl_id,
            )
        line = await waiting_ungrouped(session, scope) if with_line else None
    return settings, line


def _row_context(
    connector_id: str,
    scope: ConnectorScope,
    operator: Operator,
    prefer: CopyName | None,
    settings: dict[str, bool],
    csrf_token: str,
) -> dict[str, Any]:
    """The template context the rows in no group share."""
    loaded = picked_copy(prefer, connector_id, scope.tenant_id, scope.product)
    can_switch, tenant_settable = _row_rights(operator, scope, loaded)
    return {
        "connector_id": connector_id,
        "copy_query": copy_query(loaded),
        "can_switch": can_switch,
        "tenant_settable": tenant_settable,
        "tenant_settings": settings,
        "csrf_token": csrf_token,
    }


async def render_ungrouped_list(
    request: Request,
    *,
    connector_id: str,
    scope: ConnectorScope,
    operations: list[UngroupedOperation],
    operator: Operator,
    prefer: CopyName | None,
) -> HTMLResponse:
    """Render the list "Operations in no group", with the switches a writer may use.

    *scope* and *operations* come from the read of the picked copy. The
    CSRF token of the switches is minted for the console session the
    middleware bound to the request; without one no switch renders.
    """
    session_ctx = getattr(request.state, "ui_session", None)
    if not isinstance(session_ctx, UISessionContext):
        session_ctx = None
    csrf_token = mint_csrf_token(str(session_ctx.session_id)) if session_ctx else ""
    settings, _line = await _row_state(operator, scope, with_line=False)
    context = _row_context(connector_id, scope, operator, prefer, settings, csrf_token)
    if session_ctx is None:
        context.update(can_switch=False, tenant_settable=False)
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_ungrouped_ops.html",
        {**context, "operations": operations},
    )
    if session_ctx is not None:
        _set_csrf_cookie(response, csrf_token)
    return response


async def render_ungrouped_row(
    request: Request,
    *,
    connector_id: str,
    op_id: str,
    operator: Operator,
    session_ctx: UISessionContext,
    prefer: CopyName | None,
    warnings: list[dict[str, Any]],
    ticked: bool | None,
) -> HTMLResponse:
    """Render the row of one operation in no group again, from a new read of the picked copy.

    *ticked* ``None`` leaves the line "Operations in no group" alone.
    Otherwise the answer also carries its number "Switched on" and its tick
    box with the new check value, ticked when *ticked*.
    """
    try:
        scope, operations = await ReviewService(operator).ungrouped_operations(
            connector_id, operator.tenant_id, prefer=prefer
        )
    except READ_REFUSALS:
        operations = []
    row = next((op for op in operations if op.op_id == op_id), None)
    if row is None:
        return _render_error_panel(
            request,
            title="Operation not found",
            message=(
                f"{op_id!r} was switched but is no longer in no group of "
                f"{connector_id!r}. Open the drawer again."
            ),
            status_code=404,
        )
    settings, line = await _row_state(operator, scope, with_line=ticked is not None)
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context = _row_context(connector_id, scope, operator, prefer, settings, csrf_token)
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_ungrouped_switch.html",
        {**context, "op": row, "warnings": warnings, "line": line, "ticked": bool(ticked)},
    )
    _set_csrf_cookie(response, csrf_token)
    return response
