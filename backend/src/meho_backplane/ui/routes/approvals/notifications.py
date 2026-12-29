# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/approvals/notifications`` -- the chat channels of the tenant and their test.

* ``GET /ui/approvals/notifications`` -- the label and the provider of each
  saved channel, 100 on a page. The page gets nothing else of a channel, so
  it cannot show the webhook address or a part of it.
* ``POST /ui/approvals/notifications/{channel_id}/test`` -- send the fixed
  test message to one saved channel. The form has no field for an address or
  a text.

Both call the REST functions of
:mod:`meho_backplane.api.v1.approval_chatops_channels`. So the tenant
filter, the address check, the audit rows and the limit of tests per person
are the same as over REST and in the command line. The console middleware
checks the CSRF token of the POST.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.approval_chatops_channels import (
    list_chatops_channels,
    send_chatops_channel_test,
)
from meho_backplane.auth.operator import Operator
from meho_backplane.chatops.webhooks import WebhookProvider
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.approvals.access import require_ui_channel_admin
from meho_backplane.ui.routes.approvals.step_limit import StepRefusal, mark_refused
from meho_backplane.ui.templating import get_templates

__all__ = ["build_notifications_router"]

_PAGE_SIZE: Final[int] = 100

_PROVIDER_NAMES: Final[dict[WebhookProvider, str]] = {
    WebhookProvider.SLACK: "Slack",
    WebhookProvider.TEAMS_WORKFLOWS: "Microsoft Teams (Workflows)",
    WebhookProvider.MATTERMOST: "Mattermost",
}

_session_dep = Depends(require_ui_session)
_admin_dep = Depends(require_ui_channel_admin)


async def _page(
    request: Request,
    # A label is the cursor. PostgreSQL refuses a text with a NUL character.
    cursor: str = Query(default="", max_length=100, pattern=r"^[^\x00]*$"),
    operator: Operator = _admin_dep,
    session: UISessionContext = _session_dep,
) -> HTMLResponse:
    """One page of the chat channels of the tenant, by label."""
    listed = await list_chatops_channels(operator, limit=_PAGE_SIZE, cursor=cursor or None)
    csrf_token = mint_csrf_token(str(session.session_id))
    response = get_templates().TemplateResponse(
        request,
        "approvals/notifications.html",
        {
            "active_surface": "approval-channels",
            "csrf_token": csrf_token,
            "channels": [
                {"id": item.id, "label": item.label, "provider": _PROVIDER_NAMES[item.provider]}
                for item in listed.items
            ],
            "cursor": cursor,
            "next_cursor": listed.next_cursor,
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


def _result(request: Request, error: str | None) -> HTMLResponse:
    return get_templates().TemplateResponse(
        request, "approvals/_channel_test_result.html", {"error": error}
    )


def _text_of(detail: Any) -> str:
    return str(detail["message"]) if isinstance(detail, dict) else str(detail)


async def _test(
    request: Request, channel_id: uuid.UUID, operator: Operator = _admin_dep
) -> HTMLResponse:
    """Send the test message and answer with one sentence for the row of the channel.

    The browser shows no error answer except a refused step (429 and 503,
    :func:`~meho_backplane.ui.routes.approvals.step_limit.mark_refused`). So
    a message that the check or the chat service refused answers 200 with
    the reason. Its audit row has the real status.
    """
    try:
        await send_chatops_channel_test(channel_id, request, operator)
    except HTTPException as exc:
        if exc.status_code in (429, 503):
            retry_after = (exc.headers or {}).get("Retry-After")
            refusal = StepRefusal(
                status_code=exc.status_code,
                text=_text_of(exc.detail),
                retry_after_seconds=int(retry_after) if retry_after else None,
            )
            return mark_refused(_result(request, refusal.text), refusal)
        if exc.status_code in (422, 502):
            return _result(request, _text_of(exc.detail))
        raise
    return _result(request, None)


def build_notifications_router() -> APIRouter:
    """Construct the chat channel routes (a factory, like its siblings)."""
    router = APIRouter(tags=["ui-approvals"])
    routes: list[tuple[str, Any, str]] = [
        ("/ui/approvals/notifications", _page, "GET"),
        ("/ui/approvals/notifications/{channel_id}/test", _test, "POST"),
    ]
    for path, endpoint, method in routes:
        router.add_api_route(
            path,
            endpoint,
            methods=[method],
            response_class=HTMLResponse,
            # HTML for the browser; it stays out of the API file and the Go client.
            include_in_schema=False,
        )
    return router
