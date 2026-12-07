# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The on and off switches of the review drawer next to the per-op edit (#7931).

With these routes a person does every switch step for a connector's
operations in the web console:

* **A tenant's own setting for one operation** of an install-wide
  connector: on for this tenant, off for this tenant, or back to the
  install default. The write is
  :func:`~meho_backplane.operations.tenant_operation_settings.set_operation_setting`;
  the row of the operation renders again.
* **The same for a group**:
  :func:`~meho_backplane.operations.tenant_operation_settings.set_group_setting`;
  the group body renders again.
* **One imported operation in no group**, switched on or off with the
  existing edit of an operation
  (:func:`~meho_backplane.api.v1.connectors_ingest.apply_op_edit`); its
  switch in the list "Operations in no group" renders again.

Route inventory::

    PUT   /ui/connectors/registry/{connector_id}/review/tenant-setting/operations/{op_id:path}
    PUT   /ui/connectors/registry/{connector_id}/review/tenant-setting/groups/{group_key}
    PATCH /ui/connectors/registry/{connector_id}/review/ungrouped/{op_id:path}

Each route asks for what the "enabled / disabled" button of an operation
row asks for: a console session, the CSRF token, and the Admin role of the
tenant (:func:`~meho_backplane.ui.routes.connectors.operator.resolve_operator_or_403`).
The write it calls checks the rest and writes its own audit row: a tenant
setting only for an install-wide connector, and an edit of an install-wide
operation only by a platform admin. The console builds no second write.

A tenant setting form sends ``enabled`` as ``on``, ``off`` or ``default``;
the switch in no group sends ``is_enabled`` as ``true`` or ``false``. Any
other value is a hand-made request and gets ``422``.
"""

from __future__ import annotations

from typing import Final

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.connectors_ingest import apply_op_edit
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.operations.ingest.api_schemas import EditOpBody
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.ingest.ungrouped_confirm import UngroupedOperation
from meho_backplane.operations.tenant_operation_settings import (
    TenantOperationSettingNotFoundError,
    TenantOwnsConnectorError,
    set_group_setting,
    set_operation_setting,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token
from meho_backplane.ui.routes.connectors.operator import resolve_operator_or_403
from meho_backplane.ui.routes.connectors.review_attributes import confirm_panel
from meho_backplane.ui.routes.connectors.review_drawer import (
    _render_edit_rejected,
    _render_edited_row,
    _render_error_panel,
    _set_csrf_cookie,
    _validate_connector_id,
    _validate_group_key,
    _validate_op_id,
    render_group_body,
)
from meho_backplane.ui.templating import get_templates

__all__ = [
    "build_review_switch_router",
    "can_switch_ungrouped",
    "render_ungrouped_list",
]

_log = structlog.get_logger(__name__)

#: The ``enabled`` value of a tenant setting form, and what it writes.
_TENANT_SETTING_VALUES: Final[dict[str, bool | None]] = {
    "on": True,
    "off": False,
    "default": None,
}

#: Where the panel of a group setting that stored nothing goes.
_GROUP_RESULT_SLOT: Final[str] = "next [data-group-tenant-setting-result]"

#: Where the panel of a switch in no group that stored nothing goes.
_UNGROUPED_RESULT_SLOT: Final[str] = "next [data-ungrouped-op-result]"

_require_operator_dep = Depends(require_ui_operator)
_require_admin_dep = Depends(resolve_operator_or_403)


def _parse_tenant_setting(value: str | None) -> bool | None:
    """Turn the submitted ``enabled`` text into the value to write; refuse any other text."""
    if value not in _TENANT_SETTING_VALUES:
        raise HTTPException(
            status_code=422,
            detail=f"enabled must be 'on', 'off' or 'default', got {value or ''!r}",
        )
    return _TENANT_SETTING_VALUES[value]


def _parse_is_enabled(value: str | None) -> bool:
    """Turn the submitted ``is_enabled`` text into a flag; refuse any other text."""
    if value == "true":
        return True
    if value == "false":
        return False
    raise HTTPException(
        status_code=422,
        detail=f"is_enabled must be 'true' or 'false', got {value or ''!r}",
    )


def can_switch_ungrouped(operator: Operator, *, install_wide: bool) -> bool:
    """Show the switch of an operation in no group only to a person who may write.

    The route needs the Admin role of the tenant. An install-wide import
    also needs a platform admin, because the edit of an install-wide
    operation does.
    """
    if operator.tenant_role is not TenantRole.TENANT_ADMIN:
        return False
    return operator.platform_admin or not install_wide


def render_ungrouped_list(
    request: Request,
    *,
    connector_id: str,
    operations: list[UngroupedOperation],
    can_switch: bool,
) -> HTMLResponse:
    """Render the list "Operations in no group", with a switch per row for a writer.

    The CSRF token of the switches is minted for the console session the
    middleware bound to the request; without one no switch renders.
    """
    session_ctx = getattr(request.state, "ui_session", None)
    if not isinstance(session_ctx, UISessionContext):
        session_ctx = None
    can_switch = can_switch and session_ctx is not None
    csrf_token = mint_csrf_token(str(session_ctx.session_id)) if session_ctx else ""
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_ungrouped_ops.html",
        {
            "connector_id": connector_id,
            "operations": operations,
            "can_switch": can_switch,
            "csrf_token": csrf_token,
        },
    )
    if can_switch:
        _set_csrf_cookie(response, csrf_token)
    return response


async def submit_op_tenant_setting(
    request: Request,
    *,
    connector_id: str,
    op_id: str,
    enabled: bool | None,
    session_ctx: UISessionContext,
    operator: Operator,
) -> HTMLResponse:
    """Write the tenant's own setting for one operation, then render its row again.

    ``enabled=None`` removes the setting, so the tenant uses the install
    default. A tenant with its own copy of the connector, or an unknown
    operation, gets the "Edit rejected" panel in the row, and nothing is
    stored.
    """
    _validate_connector_id(connector_id)
    _validate_op_id(op_id)
    try:
        await set_operation_setting(
            operator,
            tenant_id=operator.tenant_id,
            connector_id=connector_id,
            op_id=op_id,
            enabled=enabled,
        )
    except (TenantOwnsConnectorError, TenantOperationSettingNotFoundError) as exc:
        return _render_edit_rejected(request, message=exc.message, status_code=400)
    _log.info(
        "ui_connector_review_tenant_setting_set",
        connector_id=connector_id,
        op_id=op_id,
        tenant_enabled=enabled,
        tenant_id=str(operator.tenant_id),
        operator_sub=operator.sub,
    )
    return await _render_edited_row(
        request,
        connector_id=connector_id,
        op_id=op_id,
        warnings=[],
        session_ctx=session_ctx,
        operator=operator,
        prefer=None,
    )


async def submit_group_tenant_setting(
    request: Request,
    *,
    connector_id: str,
    group_key: str,
    enabled: bool | None,
    session_ctx: UISessionContext,
    operator: Operator,
) -> HTMLResponse:
    """Write the tenant's own setting for every operation of a group, then render the body again.

    A refusal is a panel next to the group's switches, and nothing is stored.
    """
    _validate_connector_id(connector_id)
    _validate_group_key(group_key)
    try:
        await set_group_setting(
            operator,
            tenant_id=operator.tenant_id,
            connector_id=connector_id,
            group_key=group_key,
            enabled=enabled,
        )
    except (TenantOwnsConnectorError, TenantOperationSettingNotFoundError) as exc:
        return confirm_panel(
            request, title="Not switched", message=exc.message, target=_GROUP_RESULT_SLOT
        )
    _log.info(
        "ui_connector_review_group_tenant_setting_set",
        connector_id=connector_id,
        group_key=group_key,
        tenant_enabled=enabled,
        tenant_id=str(operator.tenant_id),
        operator_sub=operator.sub,
    )
    return await render_group_body(
        request,
        connector_id=connector_id,
        group_key=group_key,
        session_ctx=session_ctx,
        operator=operator,
        is_tenant_admin=True,
    )


async def submit_ungrouped_switch(
    request: Request,
    *,
    connector_id: str,
    op_id: str,
    is_enabled: bool,
    session_ctx: UISessionContext,
    operator: Operator,
) -> HTMLResponse:
    """Switch one imported operation in no group on or off, then render its switch again.

    The write is the edit of an operation (:func:`apply_op_edit`), with its
    checks and its audit row. The switch renders again from a new read of
    the operations in no group, so it shows the stored state. A refusal
    other than a missing role is a panel next to the switch, and nothing is
    stored; a missing role (an install-wide import without a platform
    admin) answers ``403``.
    """
    _validate_connector_id(connector_id)
    _validate_op_id(op_id)
    try:
        await apply_op_edit(
            connector_id,
            op_id,
            EditOpBody(is_enabled=is_enabled),
            operator,
            person_present=True,
        )
    except HTTPException as exc:
        if exc.status_code == 403:
            raise
        return confirm_panel(
            request,
            title="Not switched",
            message=_refusal_text(exc),
            target=_UNGROUPED_RESULT_SLOT,
        )
    _log.info(
        "ui_connector_review_ungrouped_switched",
        connector_id=connector_id,
        op_id=op_id,
        is_enabled=is_enabled,
        tenant_id=str(operator.tenant_id),
        operator_sub=operator.sub,
    )
    scope, operations = await ReviewService(operator).ungrouped_operations(
        connector_id, operator.tenant_id
    )
    switched = next((op for op in operations if op.op_id == op_id), None)
    if switched is None:
        return _render_error_panel(
            request,
            title="Operation not found",
            message=(
                f"{op_id!r} was switched but is no longer in no group of "
                f"{connector_id!r}. Open the drawer again."
            ),
            status_code=404,
        )
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_ungrouped_switch.html",
        {
            "connector_id": connector_id,
            "op": switched,
            "can_switch": can_switch_ungrouped(operator, install_wide=scope.tenant_id is None),
            "csrf_token": csrf_token,
        },
    )
    _set_csrf_cookie(response, csrf_token)
    return response


def _refusal_text(exc: HTTPException) -> str:
    """The text of a refused edit: the message of a structured refusal, or the plain text."""
    detail = exc.detail
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str):
            return message
    return f"{detail}. Nothing was stored."


async def _op_tenant_setting_handler(
    request: Request,
    connector_id: str,
    op_id: str,
    enabled: str | None = Form(default=None),
    session_ctx: UISessionContext = _require_operator_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``PUT .../review/tenant-setting/operations/{op_id:path}`` -- one operation."""
    return await submit_op_tenant_setting(
        request,
        connector_id=connector_id,
        op_id=op_id,
        enabled=_parse_tenant_setting(enabled),
        session_ctx=session_ctx,
        operator=operator,
    )


async def _group_tenant_setting_handler(
    request: Request,
    connector_id: str,
    group_key: str,
    enabled: str | None = Form(default=None),
    session_ctx: UISessionContext = _require_operator_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``PUT .../review/tenant-setting/groups/{group_key}`` -- every operation of a group."""
    return await submit_group_tenant_setting(
        request,
        connector_id=connector_id,
        group_key=group_key,
        enabled=_parse_tenant_setting(enabled),
        session_ctx=session_ctx,
        operator=operator,
    )


async def _ungrouped_switch_handler(
    request: Request,
    connector_id: str,
    op_id: str,
    is_enabled: str | None = Form(default=None),
    session_ctx: UISessionContext = _require_operator_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``PATCH .../review/ungrouped/{op_id:path}`` -- one operation in no group."""
    return await submit_ungrouped_switch(
        request,
        connector_id=connector_id,
        op_id=op_id,
        is_enabled=_parse_is_enabled(is_enabled),
        session_ctx=session_ctx,
        operator=operator,
    )


def build_review_switch_router() -> APIRouter:
    """Construct the router of the drawer's switches.

    The umbrella router includes it before the ``GET /ui/connectors/{name}``
    detail route. Its paths start with ``.../{connector_id}/review/``, so
    they never meet the per-op edit ``.../{connector_id}/operations/{op_id:path}``.
    """
    router = APIRouter(tags=["ui-connectors"])
    router.add_api_route(
        "/ui/connectors/registry/{connector_id}/review/tenant-setting/operations/{op_id:path}",
        _op_tenant_setting_handler,
        methods=["PUT"],
        name="ui_connectors_registry_review_op_tenant_setting",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/registry/{connector_id}/review/tenant-setting/groups/{group_key}",
        _group_tenant_setting_handler,
        methods=["PUT"],
        name="ui_connectors_registry_review_group_tenant_setting",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/registry/{connector_id}/review/ungrouped/{op_id:path}",
        _ungrouped_switch_handler,
        methods=["PATCH"],
        name="ui_connectors_registry_review_ungrouped_switch",
        response_class=HTMLResponse,
    )
    return router
