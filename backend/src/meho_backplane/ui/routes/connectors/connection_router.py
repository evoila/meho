# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``POST /ui/connectors/{name}/test-connection``: the "Test connection" button.

Runs the three steps of :mod:`~meho_backplane.ui.routes.connectors.connection_check`
and returns the ``_test_connection.html`` card. The route is for a tenant
admin who is a person, like the target edit page: step 1 is a target update.
A non-admin POST gets 403 before anything runs.

The route opens its own transaction for steps 1 and 2 and commits it before
step 3, so the read runs against the stored product and version. It locks the
target row first, so step 1 sends the secret path that is stored now.
"""

from __future__ import annotations

from functools import partial

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.targets.probe import probe_refusal_now
from meho_backplane.db.engine import get_raw_session
from meho_backplane.targets.high_risk import is_keycloak
from meho_backplane.targets.keycloak_same_login import (
    TARGET_CHANGED,
    login_keys_checked,
    probe_login_keys,
)
from meho_backplane.targets.resolver import resolve_target, resolve_target_by_id
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.routes.connectors.connection_check import (
    MAX_OP_ID_LENGTH,
    CheckResult,
    check_credential_and_product,
    run_test_read,
)
from meho_backplane.ui.routes.connectors.operator import resolve_human_admin_or_403
from meho_backplane.ui.templating import get_templates

__all__ = ["build_connection_router"]

_MAX_NAME_LENGTH = 200

_require_ui_session_dep = Depends(require_ui_session)
_get_raw_session_dep = Depends(get_raw_session)
_require_admin_person_dep = Depends(resolve_human_admin_or_403)


def build_connection_router() -> APIRouter:
    """Construct the router with the single test-connection route."""
    router = APIRouter(tags=["ui-connectors"])

    async def _handler(
        request: Request,
        name: str,
        op_id: str = Form(default="", max_length=MAX_OP_ID_LENGTH),
        session_ctx: UISessionContext = _require_ui_session_dep,
        db_session: AsyncSession = _get_raw_session_dep,
        operator: Operator = _require_admin_person_dep,
    ) -> HTMLResponse:
        """``POST /ui/connectors/{name}/test-connection``."""
        if not name or len(name) > _MAX_NAME_LENGTH:
            raise HTTPException(status_code=404, detail=f"target {name!r} not found")
        async with db_session.begin():
            found = await resolve_target(db_session, session_ctx.tenant_id, name)
            # The login key check commits on its own, so it runs before this
            # route's row lock; the shared probe function then sees it ran.
            await probe_login_keys(found, partial(probe_refusal_now, operator, policy=False))
            # Lock the row and read it again before step 1 reads its secret path,
            # so a change saved meanwhile is not written back with the old path.
            target = await resolve_target_by_id(
                db_session, session_ctx.tenant_id, found.id, for_update=True
            )
            if target is None:
                raise HTTPException(status_code=404, detail=f"target {name!r} not found")
            if is_keycloak(target) and not login_keys_checked(target):
                # It became a Keycloak target after the key check: probe again.
                structlog.contextvars.bind_contextvars(audit_login_keys="not_checked")
                raise HTTPException(status_code=409, detail=TARGET_CHANGED)
            steps = await check_credential_and_product(db_session, operator, target)
        result = CheckResult(target_name=target.name, steps=steps)
        if len(steps) == 2:
            steps.append(await run_test_read(operator, target, op_id, result))
        return get_templates().TemplateResponse(
            request,
            "connectors/_test_connection.html",
            {
                "check": result,
                "target_name": target.name,
                # The shared result fragment of the Operations page reads these.
                "envelope": result.envelope,
                "error_message": None,
                "chain": None,
            },
        )

    router.add_api_route(
        "/ui/connectors/{name}/test-connection",
        _handler,
        methods=["POST"],
        name="ui_connectors_test_connection",
        response_class=HTMLResponse,
        responses={
            403: {
                "description": "The caller is not a tenant admin who is a person.",
                "content": {"text/html": {}},
            },
            404: {
                "description": "Target name does not resolve in the caller's tenant.",
                "content": {"text/html": {}},
            },
        },
    )
    return router
