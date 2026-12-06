# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "not confirmed" table of the connector review drawer.

The drawer loads this table after it opens. It lists the groups of the
connector that still wait
(:func:`~meho_backplane.operations.ingest.bulk_confirm.waiting_groups`): per
group the number of imported operations, how many are switched on, and what
"as suggested" stores, in counts. An Admin ticks groups and confirms them in
one step.

The click needs a fresh sign-in, the same check as the single "Confirm as
suggested" button
(:func:`~meho_backplane.ui.routes.approvals.sign_in.console_run_auth`).
The write is
:meth:`~meho_backplane.operations.ingest.service.ReviewService.confirm_groups_as_suggested`:
one transaction, and a refusal of one group stores nothing. This step has no
REST route, no CLI command and no MCP tool.

Each tick box sends ``<check value>:<group key>``. The check value is what
the page showed; the service refuses a group that changed since.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.connectors_ingest import get_review_endpoint
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.bulk_confirm import waiting_groups
from meho_backplane.operations.ingest.exceptions import (
    BuiltinConnectorWriteForbiddenError,
    ConnectorNotFoundError,
    LegacyTenantConnectorCopyError,
)
from meho_backplane.operations.ingest.group_attributes import (
    AttributesNotConfirmableError,
    ConfirmNeedsPersonError,
    ConfirmNeedsTenantAdminError,
)
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.csrf import mint_csrf_token
from meho_backplane.ui.routes.approvals.sign_in import (
    console_run_auth,
    sign_in_url,
    web_sign_in_level,
)
from meho_backplane.ui.routes.connectors.review_attributes import confirm_panel
from meho_backplane.ui.routes.connectors.review_drawer import (
    _panel_from_http_exception,
    _require_operator_role,
    _require_review_role,
    _set_csrf_cookie,
    _validate_connector_id,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["render_waiting_groups", "submit_bulk_confirm"]

#: Where a person goes back to after signing in again.
_RETURN_TO = "/ui/connectors/registry"

#: Where a panel of a bulk confirmation that stored nothing goes.
_RESULT_SLOT = "find [data-bulk-confirm-result]"

#: What a refusal of the service says; each is shown in the panel as it is.
_REFUSALS = (
    AttributesNotConfirmableError,
    ConfirmNeedsPersonError,
    ConfirmNeedsTenantAdminError,
    BuiltinConnectorWriteForbiddenError,
    LegacyTenantConnectorCopyError,
    ConnectorNotFoundError,
)


async def render_waiting_groups(
    request: Request,
    *,
    connector_id: str,
    session_ctx: UISessionContext,
    operator: Operator,
    can_confirm: bool,
    confirmed: dict[str, int] | None = None,
) -> HTMLResponse:
    """Render the table of the groups of *connector_id* that still wait.

    *confirmed* (group key to operations) is the result of a bulk
    confirmation that just stored; the table then says what it stored.
    """
    _validate_connector_id(connector_id)
    _require_review_role(operator, None)
    try:
        payload = await get_review_endpoint(
            connector_id=connector_id, operator=operator, prefer=None
        )
    except HTTPException as exc:
        _require_operator_role(operator)
        return _panel_from_http_exception(request, exc, connector_id=connector_id)
    _require_review_role(operator, payload)
    scope = ConnectorScope(
        product=payload.product,
        version=payload.version,
        impl_id=payload.impl_id,
        tenant_id=payload.tenant_id,
    )
    async with get_sessionmaker()() as session:
        waiting = await waiting_groups(session, tenant_id=operator.tenant_id, scope=scope)
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context: dict[str, Any] = {
        "connector_id": payload.connector_id,
        "waiting": waiting,
        "can_confirm": can_confirm,
        "confirmed_groups": len(confirmed or {}),
        "confirmed_ops": sum((confirmed or {}).values()),
        "csrf_token": csrf_token,
    }
    response = get_templates().TemplateResponse(
        request, "connectors/_review_bulk_confirm.html", context
    )
    _set_csrf_cookie(response, csrf_token)
    return response


def _parse_ticked(values: list[str]) -> dict[str, str] | None:
    """Turn the ticked ``<check value>:<group key>`` values into ``{group key: check value}``.

    ``None`` when a value has no check value or no group key, or a group
    is ticked twice with two check values: a hand-made request.
    """
    checks: dict[str, str] = {}
    for value in values:
        check, sep, group_key = value.partition(":")
        if not sep or not check or not group_key or checks.get(group_key, check) != check:
            return None
        checks[group_key] = check
    return checks


async def submit_bulk_confirm(
    request: Request,
    *,
    connector_id: str,
    ticked: list[str],
    session_ctx: UISessionContext,
    operator: Operator,
    can_confirm: bool,
) -> HTMLResponse:
    """Confirm the ticked groups as suggested, then render the table again.

    Without a fresh sign-in, or when MEHO refuses the step, a panel says
    why, and nothing is stored for any group.
    """
    _validate_connector_id(connector_id)
    if await console_run_auth(operator) is None:
        return confirm_panel(
            request,
            title="Sign in again",
            message=(
                "Confirming groups needs a recent sign-in. Sign in again, then "
                "confirm the groups. Nothing was stored."
            ),
            link=sign_in_url(_RETURN_TO, await web_sign_in_level()),
            target=_RESULT_SLOT,
        )
    checks = _parse_ticked(ticked)
    if checks is None:
        return confirm_panel(
            request,
            title="Not confirmed",
            message="The list of ticked groups is not valid. Open the drawer again.",
            target=_RESULT_SLOT,
        )
    try:
        confirmed = await ReviewService(operator).confirm_groups_as_suggested(
            connector_id, checks, tenant_id=operator.tenant_id
        )
    except _REFUSALS as exc:
        return confirm_panel(request, title="Not confirmed", message=str(exc), target=_RESULT_SLOT)
    return await render_waiting_groups(
        request,
        connector_id=connector_id,
        session_ctx=session_ctx,
        operator=operator,
        can_confirm=can_confirm,
        confirmed=confirmed,
    )
