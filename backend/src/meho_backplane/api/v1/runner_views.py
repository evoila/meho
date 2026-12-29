# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/api/v1/runner-principals/{name}/checks`` and ``.../results``.

What an operator reads about one runner: the checks it runs, and the last
results it sent. Both need the ``operator`` role and answer for the caller's
own tenant only. A runner name of another tenant is a 404
``runner_principal_not_found``, the same as a name nobody has. A runner login
cannot reach these paths; it posts results through ``/api/v1/checks/``.
"""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi import status as http_status

from meho_backplane.api.v1._errors import http_for, register_error
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.rbac import require_role
from meho_backplane.auth.runner_principals import NAME_MAX_LENGTH, RunnerPrincipalService
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.gateway.runner_views import (
    RunnerCheckListResponse,
    RunnerResultListResponse,
    RunnerViewCursorError,
    list_runner_checks,
    list_runner_results,
)

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/runner-principals", tags=["runner-principals"])

_require_operator = Depends(require_role(TenantRole.OPERATOR))

_CURSOR_MAX_LENGTH = 2048

register_error(
    RunnerViewCursorError,
    status=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
    type_tag=RunnerViewCursorError.error_code,
    loc=("query", "cursor"),
)


async def _require_runner_of_tenant(operator: Operator, name: str) -> None:
    """404 unless the caller's tenant has a runner *name*; a revoked one counts."""
    # PostgreSQL refuses a query with a NUL, and no stored name has one.
    if "\x00" in name or await RunnerPrincipalService().get(operator.tenant_id, name) is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="runner_principal_not_found",
        )


@router.get("/{name}/checks", response_model=RunnerCheckListResponse)
async def list_checks_of_runner(
    name: Annotated[str, Path(max_length=NAME_MAX_LENGTH)],
    operator: Annotated[Operator, _require_operator],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: Annotated[str | None, Query(max_length=_CURSOR_MAX_LENGTH)] = None,
) -> RunnerCheckListResponse:
    """List the checks of one runner: its hand-written list, then its sensors by name.

    Paused sensors are listed too. Send ``next_cursor`` back as ``cursor`` for
    the next page. A cursor MEHO did not give out is 422
    ``runner_view_invalid_cursor``.
    """
    structlog.contextvars.bind_contextvars(
        audit_op_id="runner_principal.checks",
        audit_op_class="read",
        row_is_audit_query=False,
    )
    await _require_runner_of_tenant(operator, name)
    async with get_sessionmaker()() as session:
        try:
            page = await list_runner_checks(
                session,
                tenant_id=operator.tenant_id,
                runner_name=name,
                limit=limit,
                cursor=cursor,
            )
        except RunnerViewCursorError as exc:
            raise http_for(exc) from exc
    structlog.contextvars.bind_contextvars(audit_row_count=len(page.items))
    return page


@router.get("/{name}/results", response_model=RunnerResultListResponse)
async def list_results_of_runner(
    name: Annotated[str, Path(max_length=NAME_MAX_LENGTH)],
    operator: Annotated[Operator, _require_operator],
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    check_ref: Annotated[str | None, Query(min_length=1)] = None,
    cursor: Annotated[str | None, Query(max_length=_CURSOR_MAX_LENGTH)] = None,
) -> RunnerResultListResponse:
    """List the stored results of one runner, newest first.

    ``check_ref`` keeps only the results of one check. An item says which
    check ran, whether the call worked and the class of the error. It does not
    hold the answer of the target. Send ``next_cursor`` back as ``cursor`` for
    older results. A cursor MEHO did not give out is 422
    ``runner_view_invalid_cursor``.
    """
    structlog.contextvars.bind_contextvars(
        audit_op_id="runner_principal.results",
        audit_op_class="read",
        row_is_audit_query=False,
    )
    await _require_runner_of_tenant(operator, name)
    async with get_sessionmaker()() as session:
        try:
            page = await list_runner_results(
                session,
                tenant_id=operator.tenant_id,
                runner_name=name,
                limit=limit,
                check_ref=check_ref,
                cursor=cursor,
            )
        except RunnerViewCursorError as exc:
            raise http_for(exc) from exc
    structlog.contextvars.bind_contextvars(audit_row_count=len(page.items))
    return page
